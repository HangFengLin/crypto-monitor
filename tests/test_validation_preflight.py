"""Knives 1+2: coverage preflight, shared helpers, incremental non-authoritative progress."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pandas as pd
from test_validation_account import (
    START,
    STEP,
    T0,
    FixtureDetector,
    bar,
    full_window_fixture,
    late_listing_fixture,
    write_contract,
    write_funding,
)

import strategy_validation as validation
import validation_account
import validation_preflight as preflight
from strategy import DEFAULT_CONFIG


def _freeze_snapshot(snapshot):
    def frozen(_args, output, _minimum):
        validation.write_json(output / "universe_snapshot.json", snapshot)
        return snapshot

    return frozen


def _prepare_from(data_by_venue):
    def prepare(venue, *_args):
        data = data_by_venue[venue]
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

    return prepare


class ClassifyAndCoverageHelpersTest(unittest.TestCase):
    def test_classify_fold_symbol_four_classes(self):
        score_start, score_end = 1000, 2000
        self.assertEqual(preflight.classify_fold_symbol(900, score_start, score_end), "full")
        self.assertEqual(preflight.classify_fold_symbol(1000, score_start, score_end), "full")
        self.assertEqual(preflight.classify_fold_symbol(1500, score_start, score_end), "listing_first_bar")
        self.assertEqual(preflight.classify_fold_symbol(2000, score_start, score_end), "skip_not_yet_listed")
        self.assertEqual(preflight.classify_fold_symbol(2500, score_start, score_end), "skip_not_yet_listed")
        self.assertEqual(preflight.classify_fold_symbol(None, score_start, score_end), "would_reject")
        self.assertEqual(preflight.classify_fold_symbol(float("nan"), score_start, score_end), "would_reject")

    def test_shared_helpers_are_same_function_objects(self):
        self.assertIs(validation_account.classify_fold_symbol, preflight.classify_fold_symbol)
        self.assertIs(validation_account.scoring_coverage_ok, preflight.scoring_coverage_ok)
        self.assertIs(validation_account.resolve_first_bar_ms, preflight.resolve_first_bar_ms)

    def test_scoring_coverage_ok_matches_account_predicate(self):
        rows = [bar(index) for index in range(0, 10)]
        start, end = T0, T0 + 10 * STEP
        self.assertTrue(preflight.scoring_coverage_ok(start, end, rows, STEP))
        gapped = [row for row in rows if row["open_time"] != T0 + 3 * STEP]
        self.assertFalse(preflight.scoring_coverage_ok(start, end, gapped, STEP))


class PreflightWouldRejectTest(unittest.TestCase):
    def test_scoring_gap_blocks_evaluate_in_formal_mode(self):
        with tempfile.TemporaryDirectory() as directory:
            data, start, end, args = full_window_fixture(directory, window_bars=120)
            data["A"] = [row for row in data["A"] if row["open_time"] != T0 + 7 * STEP]
            args.__dict__.update(
                start=str(start),
                end=str(end),
                smoke=False,
                skip_okx=True,
                reports_dir=str(Path(directory) / "reports"),
                cache_dir=str(Path(directory) / "cache"),
                min_quote_volume=1,
                candidate_overrides=None,
                min_group_trades=30,
                data_workers=1,
                data_executor="thread",
                evaluation_workers=1,
            )
            # Formal mode forbids skip_okx; force the smoke/formal branch by
            # keeping smoke=False but patching the skip_okx guard via contract path
            # and a tiny single-venue window after the early checks.
            args.skip_okx = False
            snapshot = {
                "binance": [{"symbol": symbol} for symbol in data],
                "okx": [{"symbol": "OK", "okx_inst_id": "OK-USDT-SWAP"}],
            }
            okx = {"OK": [bar(index) for index in range(0, 120)]}
            opath = {
                "OK": write_funding(
                    directory,
                    "OK",
                    exchange="okx",
                    start=T0 - 10 * STEP,
                    end=T0 + 130 * STEP,
                    record_times=(T0 + 3 * STEP,),
                )[0]
            }
            # Rebuild contract with OKX bindings for formal mode.
            bpath = {
                symbol: write_funding(
                    directory,
                    symbol,
                    start=T0 - 10 * STEP,
                    end=T0 + 130 * STEP,
                    record_times=(T0 - 10 * STEP, T0 + 3 * STEP),
                )[0]
                for symbol in data
            }
            contract = write_contract(directory, bpath, okx_funding_paths=opath)
            args.account_contract = str(contract)
            windows = [
                {
                    "fold": "fold_1",
                    "train_start": start,
                    "train_end": start,
                    "validation_start": start,
                    "validation_end": end,
                }
            ]
            with (
                patch("strategy_validation.load_or_build_snapshot", side_effect=_freeze_snapshot(snapshot)),
                patch(
                    "strategy_validation.prepare_snapshot_datasets",
                    side_effect=_prepare_from({"binance": data, "okx": okx}),
                ),
                patch(
                    "strategy_validation.load_candidates",
                    return_value=[dict(name="baseline", family="baseline", overrides={})],
                ),
                patch("strategy_validation.walk_forward_windows", return_value=(windows, end)),
                patch("strategy_validation.default_window", return_value=(start, end)),
                patch("strategy_validation.evaluate_validation_candidates") as evaluate,
                patch("strategy_validation.render_chart", return_value=[]),
            ):
                with self.assertRaises(ValueError) as caught:
                    validation.run_validation(args)
            self.assertIn("would_reject", str(caught.exception))
            evaluate.assert_not_called()
            report_dirs = list(Path(directory, "reports").glob("strategy_validation_*"))
            self.assertEqual(len(report_dirs), 1)
            payload = json.loads((report_dirs[0] / "preflight_coverage.json").read_text())
            self.assertGreater(payload["summary"]["would_reject"], 0)
            gap_rows = [row for row in payload["rows"] if row["class"] == "would_reject"]
            self.assertTrue(any(row["reason"] == "scoring_gap" for row in gap_rows))
            progress = json.loads((report_dirs[0] / "run_progress.json").read_text())
            self.assertEqual(progress["phase"], "failed")
            self.assertIs(progress["promotion_authority"], False)

    def test_smoke_mode_does_not_hard_fail_on_would_reject(self):
        with tempfile.TemporaryDirectory() as directory:
            data, start, end, args = full_window_fixture(directory, window_bars=80)
            data["A"] = [row for row in data["A"] if row["open_time"] != T0 + 7 * STEP]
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
                evaluation_workers=1,
            )
            snapshot = {"binance": [{"symbol": symbol} for symbol in data], "okx": []}
            with (
                patch("strategy_validation.load_or_build_snapshot", side_effect=_freeze_snapshot(snapshot)),
                patch(
                    "strategy_validation.prepare_snapshot_datasets",
                    side_effect=_prepare_from({"binance": data}),
                ),
                patch(
                    "strategy_validation.load_candidates",
                    return_value=[dict(name="baseline", family="baseline", overrides={})],
                ),
                patch("strategy_validation.default_window", return_value=(start, end)),
                patch("strategy_validation.evaluate_validation_candidates") as evaluate,
                patch("strategy_validation.render_chart", return_value=[]),
                patch("validation_account.ProjectSignalEngine", FixtureDetector),
            ):
                evaluate.return_value = (
                    pd.DataFrame(
                        [
                            {
                                "candidate": "baseline",
                                "family": "baseline",
                                "fold": "smoke",
                                "phase": "validation",
                                "total_trades": 0,
                                "expectancy": 0.0,
                                "win_rate": 0.0,
                                "max_drawdown": 0.0,
                            }
                        ]
                    ),
                    {"baseline": []},
                    {"baseline": pd.DataFrame()},
                    [],
                )
                report = validation.run_validation(args)
            evaluate.assert_called_once()
            payload = json.loads((report.parent / "preflight_coverage.json").read_text())
            self.assertGreater(payload["summary"]["would_reject"], 0)

    def test_missing_first_bar_is_would_reject_not_skip(self):
        score_start, score_end = T0, T0 + 40 * STEP
        classification, first_bar, reason = preflight.classify_symbol_for_window(
            [], score_start, score_end, STEP
        )
        self.assertEqual(classification, "would_reject")
        self.assertIsNone(first_bar)
        self.assertEqual(reason, "missing_or_unparseable_first_bar")
        self.assertNotEqual(classification, "skip_not_yet_listed")

        with tempfile.TemporaryDirectory() as directory:
            data, start, end, args = full_window_fixture(directory, window_bars=60)
            data["EMPTY"] = []
            path = write_funding(
                directory,
                "EMPTY",
                start=T0 - 10 * STEP,
                end=T0 + 70 * STEP,
                record_times=(T0 + 3 * STEP,),
            )[0]
            contract = json.loads(Path(args.account_contract).read_text())
            contract["funding_evidence"]["binance"]["EMPTY"] = dict(
                path=str(path),
                sha256=hashlib.sha256(Path(path).read_bytes()).hexdigest(),
            )
            Path(args.account_contract).write_text(json.dumps(contract))
            args._coverage_by_exchange = {
                "binance": dict(
                    complete=True,
                    requested=sorted(data),
                    evaluated=sorted(data),
                    failed=[],
                )
            }
            with patch("validation_account.ProjectSignalEngine", FixtureDetector), self.assertRaises(ValueError) as caught:
                validation_account.run_account_window(data, DEFAULT_CONFIG, start, end, args)
            self.assertIn("missing_or_unparseable_first_bar", str(caught.exception))
            self.assertIn("EMPTY", str(caught.exception))


class SkipNotYetListedGateTest(unittest.TestCase):
    def test_skip_row_excluded_from_completeness_and_replay(self):
        with tempfile.TemporaryDirectory() as directory:
            data, start, _end, args, first_bar = late_listing_fixture(directory)
            args._account_output_dir = str(Path(directory) / "out")
            window_end = start + pd.Timedelta(minutes=15 * 40)
            self.assertGreaterEqual(first_bar, int(window_end.timestamp() * 1000))
            scoring_rows: list[dict] = []
            with patch("validation_account.ProjectSignalEngine", FixtureDetector):
                trades, _symbols, _metrics = validation_account.run_account_window(
                    data, DEFAULT_CONFIG, start, window_end, args, scoring_rows=scoring_rows
                )
            self.assertTrue(all(trade.symbol != "LATE" for trade in trades))
            frame = pd.DataFrame(scoring_rows)
            skip_rows = frame[frame["skip_reason"] == "not_yet_listed"]
            required = frame[frame["skip_reason"].fillna("").eq("")]
            self.assertEqual(set(skip_rows["symbol"]), {"LATE"})
            self.assertTrue((skip_rows["scoring_missing_bars"] == 0).all())
            self.assertTrue((required["scoring_missing_bars"] == 0).all())
            self.assertEqual(preflight.count_not_yet_listed(scoring_rows), 1)

    def test_preflight_skip_only_when_first_bar_at_or_after_score_end(self):
        with tempfile.TemporaryDirectory() as directory:
            data, start, end, args, first_bar = late_listing_fixture(
                directory, late_index=50, window_bars=80
            )
            early_end = start + pd.Timedelta(minutes=15 * 40)
            windows = [
                {
                    "fold": "fold_early",
                    "train_start": start,
                    "train_end": start,
                    "validation_start": start,
                    "validation_end": early_end,
                },
                {
                    "fold": "fold_late",
                    "train_start": start,
                    "train_end": start,
                    "validation_start": start,
                    "validation_end": end,
                },
            ]
            payload = preflight.run_coverage_preflight(
                {"binance": data},
                windows,
                step=STEP,
                output_dir=Path(directory),
                coverage_semantics=validation_account.COVERAGE_SEMANTICS,
            )
            by_key = {(row["fold"], row["symbol"]): row for row in payload["rows"]}
            self.assertEqual(by_key[("fold_early", "LATE")]["class"], "skip_not_yet_listed")
            self.assertEqual(by_key[("fold_late", "LATE")]["class"], "listing_first_bar")
            self.assertGreaterEqual(first_bar, int(early_end.timestamp() * 1000))


class IncrementalProgressAuthorityTest(unittest.TestCase):
    def test_mid_run_progress_has_no_promotion_authority(self):
        with tempfile.TemporaryDirectory() as directory:
            data, start, end, args = full_window_fixture(directory, window_bars=80)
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
                evaluation_workers=1,
                bootstrap_iterations=0,
            )
            snapshot = {"binance": [{"symbol": symbol} for symbol in data], "okx": []}
            seen_progress: list[dict] = []

            real_write = preflight.write_run_progress

            def capture_progress(output_dir, **kwargs):
                payload = real_write(output_dir, **kwargs)
                seen_progress.append(payload)
                return payload

            with (
                patch("strategy_validation.load_or_build_snapshot", side_effect=_freeze_snapshot(snapshot)),
                patch(
                    "strategy_validation.prepare_snapshot_datasets",
                    side_effect=_prepare_from({"binance": data}),
                ),
                patch(
                    "strategy_validation.load_candidates",
                    return_value=[
                        dict(name="baseline", family="baseline", overrides={}),
                        dict(name="cand", family="family", overrides={}),
                    ],
                ),
                patch("strategy_validation.default_window", return_value=(start, end)),
                patch("strategy_validation.write_run_progress", side_effect=capture_progress),
                patch("validation_account.ProjectSignalEngine", FixtureDetector),
                patch("strategy_validation.render_chart", return_value=[]),
            ):
                report = validation.run_validation(args)

            self.assertTrue(seen_progress)
            for payload in seen_progress:
                self.assertIs(payload["promotion_authority"], False)
                self.assertNotIn("passed", payload)
                self.assertNotIn("promote", payload)
                self.assertNotIn("validation_gate", payload)
            fold_metrics = pd.read_csv(report.parent / "fold_metrics.csv")
            for banned in ("passed", "promote", "promotion_authority"):
                self.assertNotIn(banned, fold_metrics.columns)
            final = json.loads((report.parent / "run_progress.json").read_text())
            self.assertEqual(final["phase"], "done")
            self.assertIs(final["promotion_authority"], False)
            self.assertTrue((report.parent / "manifest.json").exists())


class DocumentationAndSemanticsTest(unittest.TestCase):
    def test_strategy_validation_doc_has_preflight_section(self):
        text = Path("docs/STRATEGY_VALIDATION.md").read_text(encoding="utf-8")
        self.assertIn("## 预检 / 进度产物", text)
        self.assertIn("B1", text)
        self.assertIn("B4", text)
        self.assertIn("promotion_authority", text)
        self.assertIn("skip_reason=not_yet_listed", text)

    def test_coverage_semantics_conflict_is_named(self):
        with self.assertRaises(ValueError) as caught:
            preflight.run_coverage_preflight(
                {"binance": {"A": [bar(0)]}},
                [
                    {
                        "fold": "fold_1",
                        "validation_start": START,
                        "validation_end": START + pd.Timedelta(minutes=15),
                    }
                ],
                step=STEP,
                output_dir=Path(tempfile.mkdtemp()),
                coverage_semantics="wrong_semantics",
            )
        self.assertIn("coverage_semantics=", str(caught.exception))
        self.assertIn("wrong_semantics", str(caught.exception))


class FullWindowGoldenUnchangedTest(unittest.TestCase):
    def test_full_window_symbols_keep_golden_binding(self):
        with tempfile.TemporaryDirectory() as directory:
            data, start, end, args = full_window_fixture(directory)
            args._account_output_dir = str(Path(directory) / "out")
            with patch("validation_account.ProjectSignalEngine", FixtureDetector):
                _trades, _symbols, metrics = validation_account.run_account_window(
                    data, DEFAULT_CONFIG, start, end, args
                )
            artifact = json.loads(Path(metrics["account_artifact_path"]).read_text())
            binding = artifact["validation_binding"]
            self.assertEqual(binding["data_sha256"], "d22357075d32464df16ae02531851c4b9ff2c9667d9c95180a4283ba85ea1ccd")
            self.assertEqual(
                binding["signal_inputs_sha256"],
                "3da3aca63b681195beb26cbe3595d520098cb08caf9c6a95fe4539a79286f5d0",
            )
            self.assertEqual(binding["events_sha256"], "b13fcabb7bb919074abcc163f203e3b434c8c5415aeadf26c9d9fc00880573cc")


if __name__ == "__main__":
    unittest.main()
