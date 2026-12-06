"""Release-repair regression for notification idempotency.

PR #3 changed two notification paths that the 2026-11-18 VPS release depends on:

* ``restore_observation_checkpoint`` now drops pending rounds whose
  ``observation_batch`` already reached the durable journal, and
* ``commit_observation_rounds`` now returns the recovered alerts so the startup
  path can dispatch them.

Both changes are only safe if a crash between the journal append and the
checkpoint write cannot produce a second notification, and if the outbox
deduplication key space stays exactly where it is. These tests pin both
properties against the candidate's real code, with isolated state and no
outbound delivery.
"""

import asyncio
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import app
from automatic_notifications import Outbox


class ReleaseNotificationIdempotencyTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.log = self.root / "events.jsonl"
        self.outbox_path = self.root / "outbox.json"
        for replacement in (
            patch.object(app, "state", app.MonitorState()),
            patch.object(app, "ROOT", self.root),
            patch.object(app, "EVENT_LOG_FILE", self.log),
            patch.object(app, "STRATEGY_TRADES_FILE", self.root / "trades.json"),
            patch.object(app, "STATE_FILE", self.root / "watchlist.json"),
            patch.object(app, "PUBLIC_DIR", self.root / "public"),
            patch.object(app, "REPORTS_DIR", self.root / "reports"),
            patch.object(app, "FAULT_TRACKER", None),
            patch.object(app, "list_report_files", return_value=[]),
            patch.object(app, "site_monitor_snapshot", return_value={"enabled": False}),
            patch.object(app, "send_discord_alert", side_effect=lambda alert: None),
        ):
            replacement.start()
            self.addCleanup(replacement.stop)

    def records(self):
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []

    def support_event(self, round_id="interrupted"):
        return {"type": "support", "symbol": "ETHUSDT", "interval": "1h", "price": 100.2, "support": 100,
                "tolerance_pct": .4, "distance_pct": .2, "kline_close_time": 1000, "created_at": 100,
                "event_key": "support:saved", "observation_round_id": round_id}

    def write_crash_window_state(self):
        """Journal already holds the batch; the checkpoint still lists the round."""
        support = self.support_event()
        pending = {"id": "interrupted", "created_at": 100, "events": [support], "complete": True}
        batch = app.observation_batch(pending)
        self.log.write_text("\n".join(json.dumps(event) for event in (support, batch)) + "\n")
        checkpoint = {"support_states": {}, "indicator_keys": {}, "pending_rounds": [pending]}
        self.log.with_name(self.log.name + ".observations.json").write_text(json.dumps(checkpoint))
        return batch

    def test_crash_between_batch_append_and_checkpoint_does_not_resend_the_recovered_alert(self):
        self.write_crash_window_state()
        sent = []

        async def capture(alert):
            sent.append(alert)

        async def start():
            with patch.dict("os.environ", {"FEISHU_OUTBOX_FILE": str(self.outbox_path)}), \
                 patch.object(app, "initialize_fault_history"), \
                 patch.object(app, "run_monitor_loop", new=AsyncMock()), \
                 patch.object(app, "automatic_notification_loop", new=AsyncMock()), \
                 patch.object(app, "pattern_monitor_loop", new=AsyncMock()), \
                 patch.object(app, "PAPER_UNIVERSE_ENABLED", False), \
                 patch.object(app, "send_alert_notifications_async", new=capture):
                application = app.create_app()
                async with application.router.lifespan_context(application):
                    pass

        asyncio.run(start())
        # The journal is authoritative: nothing may be dispatched a second time.
        self.assertEqual(sent, [])
        self.assertEqual(app.commit_observation_rounds(), [])
        self.assertEqual(app.state.observation_pending_rounds, [])
        self.assertEqual(len([event for event in self.records() if event.get("type") == "observation_batch"]), 1)

    def test_recovered_alert_key_space_and_outbox_deduplication_store_are_unchanged(self):
        support = self.support_event(round_id="round-42")
        pending = {"id": "round-42", "created_at": 100, "events": [support], "complete": True}
        batch = app.observation_batch(pending)

        # Batch identity and per-symbol alert identity are the release key space.
        self.assertEqual(batch["event_key"], "observation-round:round-42")
        self.assertEqual([alert["key"] for alert in batch["alerts"]], ["observation:round-42:ETHUSDT"])

        # Baseline the queue once, exactly as a first start does, then publish the batch.
        box = Outbox(self.outbox_path)
        box.observe([], [], None, [], self.log)
        with self.log.open("ab") as stream:
            stream.write((json.dumps(batch, ensure_ascii=False) + "\n").encode())
        box.observe([], [], None, [], self.log)
        pending_messages = [message for message in box.data["pending"]]
        self.assertEqual([message["key"] for message in pending_messages],
                         ["alert:observation:round-42:ETHUSDT"])
        self.assertEqual(pending_messages[0]["message_id"],
                         hashlib.sha256(b"alert:observation:round-42:ETHUSDT").hexdigest()[:24])
        # The deduplication store is keyed by the unprefixed alert key.
        self.assertEqual(sorted(box.data["alerts"]), ["observation:round-42:ETHUSDT"])

        # A restart over the same queue must not enqueue the same alert again.
        restarted = Outbox(self.outbox_path)
        restarted.observe([], [], None, [], self.log)
        self.assertEqual([message["key"] for message in restarted.data["pending"]],
                         ["alert:observation:round-42:ETHUSDT"])
        self.assertEqual(len(restarted.data["pending"]), 1)


if __name__ == "__main__":
    unittest.main()
