"""Characterize the monitor helpers without credentials or network calls."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import app
import discord_diagnose
from monitor_support import alert_text, diagnostics
from monitor_support.legacy_ledger import read_okx_demo_ledger


class AlertTextTests(unittest.TestCase):
    def test_market_summary_keeps_rate_units_and_empty_field_markers(self):
        line = alert_text.format_market_summary_line(
            "BTCUSDT", {"lastPrice": "12345.00", "priceChangePercent": 2.5}, {"lastFundingRate": 0.0001}
        )
        self.assertEqual(line, "- BTCUSDT: 最新价 12,345，24h -- (+2.50%)，资金费率 0.0100%，下次资金费 --")

    def test_alert_fallback_uses_configured_interval_but_explicit_interval_wins(self):
        signal = {"type": "chanlun", "symbol": "ETHUSDT", "signal_name": "测试信号", "price": 1500}
        with patch.object(app, "DEFAULT_SIGNAL_INTERVAL", "4h"):
            title, body = app.format_alert_text(signal)
            self.assertEqual(title, "ETHUSDT 缠论信号提醒")
            self.assertIn("ETHUSDT 4h 出现测试信号", body)
            self.assertIn("ETHUSDT 5m", app.format_alert_text({**signal, "interval": "5m"})[1])


class LegacyLedgerTests(unittest.TestCase):
    def test_missing_and_corrupt_primary_do_not_write_or_silently_use_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary, legacy = Path(tmp) / "primary.json", Path(tmp) / "old.json"
            missing = read_okx_demo_ledger([primary, legacy])
            self.assertFalse(missing["source_exists"])
            self.assertFalse(list(Path(tmp).iterdir()))
            legacy.write_text(json.dumps({"positions": [{"status": "open"}]}), encoding="utf-8")
            self.assertEqual(read_okx_demo_ledger([primary, legacy])["stats"]["open_trades"], 1)
            primary.write_text("{broken", encoding="utf-8")
            broken = read_okx_demo_ledger([primary, legacy])
            self.assertTrue(broken["source_exists"])
            self.assertIn("error", broken)
            self.assertEqual(broken["trades"], [])
            self.assertEqual(primary.read_text(encoding="utf-8"), "{broken")


class DeploymentDiagnosticsTests(unittest.TestCase):
    def test_cli_and_health_hash_the_same_files_including_extracted_code(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(app, "ROOT", root), patch.object(discord_diagnose, "ROOT", root):
                before = app.code_fingerprint()
                self.assertEqual(before, discord_diagnose.code_fingerprint())
                helper = root / "monitor_support" / "alert_text.py"
                helper.parent.mkdir()
                helper.write_text("# changed\n", encoding="utf-8")
                after = app.code_fingerprint()
                self.assertNotEqual(before, after)
                self.assertEqual(after, discord_diagnose.code_fingerprint())

    def test_env_key_check_accepts_export_but_not_comments_or_prefixes(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            self.assertFalse(diagnostics.env_file_has_key(path, "WEBHOOK"))
            path.write_text("# WEBHOOK=ignored\nWEBHOOK_AUX=unused\n", encoding="utf-8")
            self.assertFalse(diagnostics.env_file_has_key(path, "WEBHOOK"))
            path.write_text("export WEBHOOK=local-example\n", encoding="utf-8")
            self.assertTrue(diagnostics.env_file_has_key(path, "WEBHOOK"))
