"""Per-symbol scoring coverage: a late listing scores from its own first bar.

The global window, universe, contract and funding evidence stay frozen. Only the
per-symbol scoring start moves to ``max(score_start, first real bar)``; any gap
after that point is still rejected and nothing is synthesized or back-filled.
"""

import argparse
import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import strategy_validation as validation
from strategy import DEFAULT_CONFIG, ProjectSignalEngine
from validation_account import COVERAGE_SEMANTICS

STEP = 900_000
START = pd.Timestamp("2025-01-01", tz="UTC")
T0 = int(START.timestamp() * 1000)
DESIGN_SHA256 = "7dd18d248ae9d1e727f7c901196ba9959d509151685446fa8425d43324374c22"


class FixtureDetector:
    """Deterministic signal stand-in without any warmup gate."""

    def __init__(self, config):
        pass

    def detect(self, bars, clean=False):
        return bars[-1].get("fixture_signal", {"signal": "wait"})


class WarmupGateDetector(ProjectSignalEngine):
    """Real engine warmup gate; a fixture signal only after that gate passes."""

    def detect(self, ready_bars, clean=False):
        probe = super().detect(ready_bars, clean=False)
        if probe.get("signal_name") == "K线不足":
            return probe
        return ready_bars[-1].get("fixture_signal", probe)


def bar(index, *, signal=True):
    open_time = T0 + index * STEP
    row = dict(
        time=START + pd.Timedelta(minutes=15 * index),
        open_time=open_time,
        close_time=open_time + STEP - 1,
        open=100,
        low=99,
        high=106 if index % 2 else 101,
        close=105 if index % 2 else 100,
        volume=10,
        atr=1,
        macd=1,
    )
    if signal and index % 2 == 0:
        row["fixture_signal"] = dict(signal="long", stop_loss=95, divergence_time=open_time)
    return row


def write_funding(directory, symbol, *, start, end, record_times, complete=True, gaps=(), exchange="binance"):
    records = [dict(time=time, rate=0.0, mark_price=100.0) for time in sorted(record_times)]
    payload = dict(
        symbol=symbol,
        exchange=exchange,
        market="linear_perpetual",
        synthetic=True,
        source=("Binance /fapi/v1/fundingRate" if exchange == "binance"
                else "OKX /api/v5/market/history-funding-rate"),
        start=start,
        end=end,
        complete=complete,
        gaps=list(gaps),
        records=records,
        raw_records=[
            dict(fundingTime=record["time"], fundingRate=str(record["rate"]),
                 markPrice=str(int(record["mark_price"])))
            for record in records
        ],
    )
    path = Path(directory) / f"{symbol}.json"
    path.write_text(json.dumps(payload))
    return path, payload


def write_contract(directory, funding_paths, okx_funding_paths=None):
    funding = {
        symbol: dict(path=str(path), sha256=hashlib.sha256(Path(path).read_bytes()).hexdigest())
        for symbol, path in funding_paths.items()
    }
    okx_funding = {
        symbol: dict(path=str(path), sha256=hashlib.sha256(Path(path).read_bytes()).hexdigest())
        for symbol, path in (okx_funding_paths or {}).items()
    }
    contract = dict(
        schema_version=1,
        research_only=True,
        mark_frequency="bar_close",
        execution=dict(
            initial_equity=10000,
            risk_fraction=0.001,
            max_positions=4,
            max_risk_fraction=0.01,
            direction_risk_fraction={"long": 0.01, "short": 0.01},
            fee_rate=0.001,
            slippage_bps=2,
            max_hold_bars=1,
            reward_risk=2,
            stop_mode="structure_atr",
            return_model="linear_usdm_v1",
        ),
        funding_evidence={"binance": funding, "okx": okx_funding},
    )
    path = Path(directory) / "contract.json"
    path.write_text(json.dumps(contract))
    return path


def rebind_funding(directory, contract_path, symbol, **kwargs):
    path, payload = write_funding(directory, symbol, **kwargs)
    contract = json.loads(Path(contract_path).read_text())
    contract["funding_evidence"]["binance"][symbol] = dict(
        path=str(path), sha256=hashlib.sha256(path.read_bytes()).hexdigest()
    )
    Path(contract_path).write_text(json.dumps(contract))
    return payload


def account_args(contract_path):
    return argparse.Namespace(
        account_contract=str(contract_path),
        interval="15m",
        fee_rate=0.001,
        max_hold_bars=1,
        reward_risk=2,
        return_model="linear_usdm_v1",
        holding_limit_convention="entry_bar_is_first",
        bootstrap_iterations=0,
        seed=1,
        evaluation_workers=1,
    )


def full_window_fixture(directory, *, warmup=5, window_bars=102):
    data = {symbol: [bar(index) for index in range(-warmup, window_bars)] for symbol in ("A", "B")}
    funding = {
        symbol: write_funding(
            directory, symbol, start=T0 - 10 * STEP, end=T0 + 110 * STEP,
            record_times=(T0 - 10 * STEP, T0 + 3 * STEP),
        )[0]
        for symbol in data
    }
    contract = write_contract(directory, funding)
    return data, START, START + pd.Timedelta(minutes=15 * window_bars), account_args(contract)


def late_listing_fixture(directory, *, late_index=50, window_bars=202, funding_start=None):
    first_bar = T0 + late_index * STEP
    end_ms = T0 + window_bars * STEP
    data = {
        "A": [bar(index) for index in range(-5, window_bars)],
        "LATE": [bar(index) for index in range(late_index, window_bars)],
    }
    paths = {
        "A": write_funding(
            directory, "A", start=T0 - 10 * STEP, end=end_ms + 10 * STEP,
            record_times=(T0 - 10 * STEP, T0 + 3 * STEP),
        )[0],
        "LATE": write_funding(
            directory, "LATE", start=T0 if funding_start is None else funding_start,
            end=end_ms + 10 * STEP,
            record_times=(first_bar + 10 * STEP, first_bar + 20 * STEP),
        )[0],
    }
    contract = write_contract(directory, paths)
    return data, START, START + pd.Timedelta(minutes=15 * window_bars), account_args(contract), first_bar


class PerSymbolScoringCoverageTest(unittest.TestCase):
    def test_late_listed_symbol_scores_only_from_its_first_bar(self):
        with tempfile.TemporaryDirectory() as directory:
            data, start, end, args, first_bar = late_listing_fixture(directory)
            args._account_output_dir = str(Path(directory) / "out")
            scoring_rows: list[dict] = []
            with patch("validation_account.ProjectSignalEngine", WarmupGateDetector):
                trades, _symbols, metrics = validation.run_account_window(
                    data, DEFAULT_CONFIG, start, end, args, scoring_rows=scoring_rows
                )
            artifact = json.loads(Path(metrics["account_artifact_path"]).read_text())
            late_trades = [trade for trade in trades if trade.symbol == "LATE"]
            self.assertTrue(late_trades, "late listing must still be able to trade after listing")
            self.assertTrue(
                all(int(pd.Timestamp(trade.entry_time).timestamp() * 1000) >= first_bar for trade in late_trades)
            )
            late_signals = [row for row in artifact["signals"] if row["symbol"] == "LATE"]
            self.assertTrue(late_signals)
            # No long/short can exist before the first real bar of that symbol.
            self.assertTrue(all(row["signal_time"] > first_bar for row in late_signals))
            coverage = artifact["bar_coverage"]
            self.assertEqual(coverage["LATE"]["first_open_time"], first_bar)
            self.assertGreater(coverage["LATE"]["missing_prefix_bars"], 0)
            self.assertEqual(coverage["LATE"]["internal_gaps"], 0)
            self.assertEqual(coverage["A"]["first_open_time"], T0 - STEP)
            self.assertEqual(artifact["funding_status"], "COMPLETE")

            end_ms = int(end.timestamp() * 1000)
            rows = {row["symbol"]: row for row in scoring_rows}
            self.assertEqual(sorted(rows), ["A", "LATE"])
            self.assertEqual(rows["A"]["scoring_start"], T0)
            self.assertEqual(rows["LATE"]["scoring_start"], first_bar)
            self.assertEqual(rows["LATE"]["scoring_end"], end_ms)
            self.assertEqual(rows["LATE"]["scoring_expected_bars"], (end_ms - first_bar) // STEP)
            self.assertEqual(rows["LATE"]["scoring_bars"], rows["LATE"]["scoring_expected_bars"])
            self.assertEqual(rows["LATE"]["scoring_missing_bars"], 0)
            self.assertEqual(rows["A"]["scoring_missing_bars"], 0)
            self.assertEqual(rows["LATE"]["exchange"], "binance")
            self.assertEqual(rows["LATE"]["coverage_semantics"], COVERAGE_SEMANTICS)

    def test_window_ending_before_listing_skips_the_symbol(self):
        """A fold that ends before listing writes an explicit skip audit row."""
        with tempfile.TemporaryDirectory() as directory:
            data, start, _end, args, first_bar = late_listing_fixture(directory)
            args._account_output_dir = str(Path(directory) / "out")
            window_end = start + pd.Timedelta(minutes=15 * 40)  # late listing starts at bar 50
            self.assertGreater(first_bar, int(window_end.timestamp() * 1000))
            scoring_rows: list[dict] = []
            with patch("validation_account.ProjectSignalEngine", FixtureDetector):
                trades, _symbols, _metrics = validation.run_account_window(
                    data, DEFAULT_CONFIG, start, window_end, args, scoring_rows=scoring_rows
                )
            self.assertTrue(trades)
            self.assertTrue(all(trade.symbol != "LATE" for trade in trades))
            rows = {row["symbol"]: row for row in scoring_rows}
            self.assertEqual(set(rows), {"A", "LATE"})
            self.assertEqual(rows["LATE"]["skip_reason"], "not_yet_listed")
            self.assertEqual(rows["LATE"]["scoring_missing_bars"], 0)
            self.assertEqual(rows["A"].get("skip_reason", ""), "")

    def test_post_listing_gap_is_still_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            data, start, end, args, first_bar = late_listing_fixture(directory)
            dropped = first_bar + 10 * STEP
            data["LATE"] = [row for row in data["LATE"] if row["open_time"] != dropped]
            with patch("validation_account.ProjectSignalEngine", FixtureDetector), self.assertRaises(ValueError) as caught:
                validation.run_account_window(data, DEFAULT_CONFIG, start, end, args)
            message = str(caught.exception)
            self.assertIn("LATE", message)
            self.assertIn(str(first_bar), message)
            self.assertIn("complete per-symbol scoring coverage required", message)

    def test_full_window_gap_is_still_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            data, start, end, args = full_window_fixture(directory)
            data["A"] = [row for row in data["A"] if row["open_time"] != T0 + 7 * STEP]
            with patch("validation_account.ProjectSignalEngine", FixtureDetector), self.assertRaises(ValueError) as caught:
                validation.run_account_window(data, DEFAULT_CONFIG, start, end, args)
            self.assertIn("A", str(caught.exception))
            self.assertIn(str(T0), str(caught.exception))

    def test_full_window_symbols_reproduce_pre_change_golden_evidence(self):
        """Full-window symbols keep byte-identical data, events, trades and equity."""
        with tempfile.TemporaryDirectory() as directory:
            data, start, end, args = full_window_fixture(directory)
            args._account_output_dir = str(Path(directory) / "out")
            with patch("validation_account.ProjectSignalEngine", FixtureDetector):
                trades, symbols, metrics = validation.run_account_window(data, DEFAULT_CONFIG, start, end, args)
            artifact = json.loads(Path(metrics["account_artifact_path"]).read_text())
            binding = artifact["validation_binding"]
            self.assertEqual(binding["data_sha256"], "d22357075d32464df16ae02531851c4b9ff2c9667d9c95180a4283ba85ea1ccd")
            self.assertEqual(
                binding["signal_inputs_sha256"],
                "3da3aca63b681195beb26cbe3595d520098cb08caf9c6a95fe4539a79286f5d0",
            )
            self.assertEqual(binding["events_sha256"], "b13fcabb7bb919074abcc163f203e3b434c8c5415aeadf26c9d9fc00880573cc")
            self.assertEqual(binding["strategy_sha256"], "dcbdec3371b17ca3791e5fcc8b115ceb4727754c4c776389efbc77879812a7c8")
            self.assertEqual(len(artifact["signals"]), 100)
            self.assertEqual(artifact["rejections"], [])
            self.assertEqual(artifact["funding_status"], "COMPLETE")
            self.assertEqual(len(trades), 100)
            self.assertEqual(len(artifact["equity"]), 102)
            self.assertEqual(artifact["equity"][0]["time"], T0 + STEP)
            self.assertAlmostEqual(artifact["equity"][-1]["equity"], 10958.251865370028)
            first, last = trades[0], trades[-1]
            self.assertEqual((first.symbol, str(first.entry_time), str(first.exit_time)),
                             ("A", "2025-01-01 00:15:00+00:00", "2025-01-01 00:30:00+00:00"))
            self.assertEqual((last.symbol, str(last.entry_time), str(last.exit_time)),
                             ("B", "2025-01-02 00:45:00+00:00", "2025-01-02 01:00:00+00:00"))
            self.assertAlmostEqual(first.entry_price, 100.02)
            self.assertAlmostEqual(first.exit_price, 105.018992)
            self.assertAlmostEqual(first.return_pct, 0.04792994409118178)
            self.assertEqual(metrics["total_trades"], 100.0)
            self.assertEqual(metrics["win_rate"], 1.0)
            self.assertEqual(metrics["max_drawdown"], 0.0)
            self.assertAlmostEqual(metrics["expectancy"], 0.04792994409118178)
            self.assertAlmostEqual(metrics["account_total_return"], 0.09582518653700278)
            self.assertAlmostEqual(metrics["account_max_drawdown"], 0.0)
            self.assertTrue(metrics["account_verified"])
            rows = symbols.to_dict("records")
            # Float summation of per-trade returns is not bit-stable across Python
            # builds/platforms; the frozen artifacts above lock data/events/equity.
            self.assertEqual([(row["symbol"], row["total_trades"]) for row in rows],
                             [("A", 50), ("B", 50)])
            for row in rows:
                self.assertAlmostEqual(row["expectancy"], 0.04792994409118178, places=12)

    def test_engine_never_signals_below_one_hundred_ready_bars(self):
        engine = ProjectSignalEngine(DEFAULT_CONFIG)
        bars = [bar(index, signal=False) for index in range(150)]
        self.assertEqual(engine.detect(bars[:99], clean=False), {"signal": "wait", "signal_name": "K线不足"})
        self.assertNotEqual(engine.detect(bars[:100], clean=False).get("signal_name"), "K线不足")

    def test_account_window_never_signals_below_one_hundred_ready_bars(self):
        with tempfile.TemporaryDirectory() as directory:
            data, start, end, args, first_bar = late_listing_fixture(directory, late_index=150, window_bars=202)
            args._account_output_dir = str(Path(directory) / "out")
            with patch("validation_account.ProjectSignalEngine", WarmupGateDetector):
                trades, _symbols, metrics = validation.run_account_window(data, DEFAULT_CONFIG, start, end, args)
            artifact = json.loads(Path(metrics["account_artifact_path"]).read_text())
            # 52 post-listing bars can never reach the engine's 100 ready bars.
            self.assertEqual([row for row in artifact["signals"] if row["symbol"] == "LATE"], [])
            self.assertEqual([trade for trade in trades if trade.symbol == "LATE"], [])
            # The full-window symbol proves the fixture is not silently silent.
            self.assertTrue([trade for trade in trades if trade.symbol == "A"])
            self.assertEqual(artifact["bar_coverage"]["LATE"]["first_open_time"], first_bar)

    def test_late_listed_funding_metadata_contract_passes(self):
        with tempfile.TemporaryDirectory() as directory:
            data, start, end, args, first_bar = late_listing_fixture(directory)
            payload = json.loads(Path(directory, "LATE.json").read_text())
            bars_end = int(end.timestamp() * 1000)
            self.assertIs(payload["complete"], True)
            self.assertEqual(payload["gaps"], [])
            self.assertLessEqual(payload["start"], first_bar)
            self.assertGreaterEqual(payload["end"], bars_end)
            self.assertGreaterEqual(payload["records"][0]["time"], first_bar)
            with patch("validation_account.ProjectSignalEngine", FixtureDetector):
                _trades, _symbols, metrics = validation.run_account_window(data, DEFAULT_CONFIG, start, end, args)
            self.assertTrue(metrics["funding_complete"])
            self.assertTrue(metrics["account_verified"])

    def test_missing_post_listing_settlement_is_still_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            data, start, end, args, first_bar = late_listing_fixture(directory)
            end_ms = int(end.timestamp() * 1000)
            # Funding coverage starts after the first bar, so settlements inside
            # the post-listing bar window are missing.
            rebind_funding(
                directory, args.account_contract, "LATE",
                start=first_bar + STEP, end=end_ms + 10 * STEP,
                record_times=(first_bar + 10 * STEP, first_bar + 20 * STEP),
            )
            with patch("validation_account.ProjectSignalEngine", FixtureDetector), self.assertRaises(ValueError) as caught:
                validation.run_account_window(data, DEFAULT_CONFIG, start, end, args)
            self.assertIn("complete funding coverage required: LATE", str(caught.exception))

    def test_incomplete_late_listed_funding_evidence_is_still_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            data, start, end, args, first_bar = late_listing_fixture(directory)
            end_ms = int(end.timestamp() * 1000)
            rebind_funding(
                directory, args.account_contract, "LATE",
                start=T0, end=end_ms + 10 * STEP,
                record_times=(first_bar + 10 * STEP,), complete=False,
                gaps=[{"reason": "missing_settlement", "time": first_bar + 5 * STEP}],
            )
            with patch("validation_account.ProjectSignalEngine", FixtureDetector), self.assertRaises(ValueError) as caught:
                validation.run_account_window(data, DEFAULT_CONFIG, start, end, args)
            self.assertIn("LATE", str(caught.exception))

    def test_validation_artifacts_record_per_symbol_scoring_coverage(self):
        with tempfile.TemporaryDirectory() as directory:
            data, start, end, args, first_bar = late_listing_fixture(directory, late_index=60, window_bars=160)
            args.__dict__.update(
                start=str(start),
                end=str(end),
                smoke=True,
                skip_okx=True,
                reports_dir=str(Path(directory) / "reports"),
                cache_dir=str(Path(directory) / "cache"),
                min_quote_volume=1,
                candidate_overrides=None,
                min_group_trades=30,
            )
            snapshot = {"binance": [{"symbol": symbol} for symbol in data], "okx": []}
            coverage_columns = {
                "exchange", "symbol", "bars", "expected_bars", "missing_bars",
                "kline_coverage", "funding_coverage", "oi_coverage", "funding_rows", "oi_rows",
            }

            def frozen_snapshot(_args, output, _minimum):
                validation.write_json(output / "universe_snapshot.json", snapshot)
                return snapshot

            def prepare(venue, *_args):
                rows = [
                    dict(
                        exchange=venue,
                        symbol=symbol,
                        bars=len(bars),
                        expected_bars=len(bars),
                        missing_bars=0,
                        kline_coverage=1.0,
                        funding_coverage=1.0,
                        oi_coverage=1.0,
                        funding_rows=2,
                        oi_rows=0,
                    )
                    for symbol, bars in data.items()
                ]
                return data, rows

            with (
                patch("strategy_validation.load_or_build_snapshot", side_effect=frozen_snapshot),
                patch("strategy_validation.prepare_snapshot_datasets", side_effect=prepare),
                patch(
                    "strategy_validation.load_candidates",
                    return_value=[dict(name="baseline", family="baseline", overrides={})],
                ),
                patch("strategy_validation.default_window", return_value=(start, end)),
                patch("strategy_validation.render_chart", return_value=[]),
                patch("validation_account.ProjectSignalEngine", FixtureDetector),
            ):
                report = validation.run_validation(args)

            self.assertTrue(report.parent.name.startswith("research_smoke_"))
            self.assertFalse((report.parent / "candidate_strategy.yaml").exists())
            scoring = pd.read_csv(report.parent / "scoring_coverage.csv")
            self.assertEqual(list(scoring.columns), validation.SCORING_COVERAGE_COLUMNS)
            self.assertEqual(len(scoring), len(data))
            self.assertEqual(set(scoring["fold"]), {"smoke"})
            self.assertEqual(set(scoring["exchange"]), {"binance"})
            required = scoring[scoring["skip_reason"].fillna("").eq("")]
            self.assertTrue((required["scoring_missing_bars"] == 0).all())
            self.assertTrue((scoring["coverage_semantics"] == "per_symbol_listing_first_bar").all())
            rows = scoring.set_index("symbol")
            end_ms = int(end.timestamp() * 1000)
            self.assertEqual(int(rows.loc["A", "scoring_start"]), T0)
            self.assertEqual(int(rows.loc["LATE", "scoring_start"]), first_bar)
            self.assertEqual(int(rows.loc["LATE", "scoring_end"]), end_ms)
            self.assertEqual(int(rows.loc["LATE", "scoring_expected_bars"]), (end_ms - first_bar) // STEP)
            self.assertEqual(int(rows.loc["LATE", "scoring_bars"]), int(rows.loc["LATE", "scoring_expected_bars"]))

            manifest = json.loads((report.parent / "manifest.json").read_text())
            self.assertTrue(manifest["l0_smoke"])
            self.assertEqual(manifest["output_kind"], "research_smoke")
            self.assertEqual(manifest["coverage_semantics"], "per_symbol_listing_first_bar")
            self.assertIn(DESIGN_SHA256, manifest["coverage_semantics_authority"])
            self.assertIn("e319", manifest["coverage_semantics_authority"])
            self.assertIn("上市后缺口仍拒绝", manifest["coverage_semantics_note"])
            self.assertIn("20260621", manifest["coverage_semantics_note"])
            self.assertIn("skips", manifest)
            self.assertEqual(manifest["skips"]["not_yet_listed"], 0)
            progress = json.loads((report.parent / "run_progress.json").read_text())
            self.assertEqual(progress["phase"], "done")
            self.assertIs(progress["promotion_authority"], False)
            self.assertTrue((report.parent / "preflight_coverage.json").exists())

            text = report.read_text()
            self.assertIn("晚上市品种只在上市后参与评分", text)
            self.assertIn("scoring_coverage.csv", text)
            self.assertIn("含上市前区间", text)
            self.assertIn("不是 20260621 旧报告的语义", text)
            self.assertIn("skips.not_yet_listed", text)
            self.assertIn("promotion_authority", text)

            coverage = pd.read_csv(report.parent / "data_coverage.csv")
            self.assertEqual(set(coverage.columns), coverage_columns)
            self.assertNotIn("scoring_start", coverage.columns)
            self.assertNotIn("coverage_semantics", coverage.columns)

            hashes = json.loads((report.parent / "artifact_hashes.json").read_text())
            self.assertIn("scoring_coverage.csv", hashes)


    def test_final_test_and_okx_windows_record_scoring_coverage(self):
        """The held-out Binance test window and the OKX final replay both appear."""
        with tempfile.TemporaryDirectory() as directory:
            window_bars = 160
            first_bar = T0 + 60 * STEP
            end = START + pd.Timedelta(minutes=15 * window_bars)
            end_ms = int(end.timestamp() * 1000)
            binance = {"A": [bar(index) for index in range(-5, window_bars)]}
            okx = {"OK": [bar(index) for index in range(60, window_bars)]}
            bpath = {
                "A": write_funding(
                    directory, "A", start=T0 - 10 * STEP, end=end_ms + 10 * STEP,
                    record_times=(T0 - 10 * STEP, T0 + 3 * STEP),
                )[0]
            }
            opath = {
                "OK": write_funding(
                    directory, "OK", exchange="okx", start=T0, end=end_ms + 10 * STEP,
                    record_times=(first_bar + 10 * STEP,),
                )[0]
            }
            contract = write_contract(directory, bpath, okx_funding_paths=opath)
            args = account_args(contract)
            args.__dict__.update(
                start=str(START),
                end=str(end),
                smoke=False,
                skip_okx=False,
                reports_dir=str(Path(directory) / "reports"),
                cache_dir=str(Path(directory) / "cache"),
                min_quote_volume=1,
                candidate_overrides=None,
                min_group_trades=30,
                data_workers=1,
                data_executor="thread",
            )
            snapshot = {
                "binance": [{"symbol": "A"}],
                "okx": [{"symbol": "OK", "okx_inst_id": "OK-USDT-SWAP"}],
            }
            comparison = pd.DataFrame([{
                "candidate": "cand", "family": "family", "delta": 0.0,
                "validation_gate": True, "q_value": 0.01,
            }])

            def frozen_snapshot(_args, output, _minimum):
                validation.write_json(output / "universe_snapshot.json", snapshot)
                return snapshot

            def prepare(venue, *_args):
                data = binance if venue == "binance" else okx
                rows = [
                    dict(
                        exchange=venue,
                        symbol=symbol,
                        bars=len(bars),
                        expected_bars=len(bars),
                        missing_bars=0,
                        kline_coverage=1.0,
                        funding_coverage=1.0,
                        oi_coverage=1.0,
                        funding_rows=1,
                        oi_rows=0,
                    )
                    for symbol, bars in data.items()
                ]
                return data, rows

            windows = [{
                "fold": "fold_1",
                "train_start": START,
                "train_end": START,
                "validation_start": START,
                "validation_end": START + pd.Timedelta(minutes=15 * 140),
            }]
            with (
                patch("strategy_validation.load_or_build_snapshot", side_effect=frozen_snapshot),
                patch("strategy_validation.prepare_snapshot_datasets", side_effect=prepare),
                patch(
                    "strategy_validation.load_candidates",
                    return_value=[
                        dict(name="baseline", family="baseline", overrides={}),
                        dict(name="cand", family="family", overrides={}),
                    ],
                ),
                patch("strategy_validation.compare_candidates", return_value=comparison),
                patch("strategy_validation.walk_forward_windows",
                      return_value=(windows, START + pd.Timedelta(minutes=15 * 140))),
                patch("strategy_validation.default_window", return_value=(START, end)),
                patch("strategy_validation.passes_final_candidate_gates", return_value=True),
                patch("strategy_validation.account_evidence_valid", return_value=True),
                patch("strategy_validation.render_chart", return_value=[]),
                patch("validation_account.ProjectSignalEngine", FixtureDetector),
            ):
                report = validation.run_validation(args)

            scoring = pd.read_csv(report.parent / "scoring_coverage.csv")
            self.assertEqual(list(scoring.columns), validation.SCORING_COVERAGE_COLUMNS)
            okx_rows = scoring[scoring["exchange"] == "okx"]
            self.assertEqual(set(okx_rows["fold"]), {"final_test"})
            self.assertTrue(len(okx_rows), "the OKX final replay must be in the scoring audit")
            late = okx_rows.set_index("symbol").loc["OK"]
            test_start_ms = int((START + pd.Timedelta(minutes=15 * 140)).timestamp() * 1000)
            # The held-out window starts after this listing, so scoring starts at
            # the later of the two boundaries.
            self.assertEqual(int(late["scoring_start"]), max(first_bar, test_start_ms))
            self.assertEqual(int(late["scoring_end"]), end_ms)
            self.assertEqual(int(late["scoring_missing_bars"]), 0)
            self.assertEqual(int(late["scoring_bars"]), int(late["scoring_expected_bars"]))
            self.assertEqual(late["coverage_semantics"], COVERAGE_SEMANTICS)

            binance_test = scoring[(scoring["exchange"] == "binance") & (scoring["fold"] == "final_test")]
            self.assertEqual(set(binance_test["symbol"]), {"A"})
            required = scoring[scoring["skip_reason"].fillna("").eq("")]
            self.assertTrue((required["scoring_missing_bars"] == 0).all())

            manifest = json.loads((report.parent / "manifest.json").read_text())
            self.assertEqual(manifest["coverage_semantics"], "per_symbol_listing_first_bar")


if __name__ == "__main__":
    unittest.main()
