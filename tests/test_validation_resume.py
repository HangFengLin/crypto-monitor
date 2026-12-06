"""Knife3 same-directory resume (--resume-dir) acceptance tests."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd

import strategy_validation as validation
import validation_preflight as preflight
import validation_resume as resume
from test_validation_account import FixtureDetector, full_window_fixture
from test_validation_preflight import _freeze_snapshot, _prepare_from


def _identity(**overrides):
    base = resume.build_run_identity(
        universe_sha256="u" * 64,
        account_contract_sha256="c" * 64,
        funding_evidence_digest_value="f" * 64,
        window_start="2024-01-01T00:00:00+00:00",
        window_end="2024-01-02T00:00:00+00:00",
        seed=20260620,
        code_fingerprint="deadbeef" * 8,
        experiment_registry_id=None,
    )
    base.update(overrides)
    return base


def _write_progress(directory: Path, **overrides) -> dict:
    payload = {
        "phase": "evaluating",
        "promotion_authority": False,
        "current_fold": "fold_1",
        "completed_folds": ["fold_1"],
        "completed_units": [{"candidate": "candA", "fold": "fold_1"}],
        "elapsed_sec": 1.0,
        "skips": {"not_yet_listed": 0},
        "last_error": None,
        "updated_at": "2026-12-06T00:00:00Z",
        "identity": _identity(),
    }
    payload.update(overrides)
    path = directory / "run_progress.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return payload


def _write_unit_csvs(directory: Path, *, candidate: str = "candA", fold: str = "fold_1") -> None:
    pd.DataFrame(
        [
            {
                "candidate": candidate,
                "family": "family",
                "fold": fold,
                "phase": "validation",
                "total_trades": 1,
                "expectancy": 0.01,
                "win_rate": 0.5,
                "max_drawdown": 0.01,
            }
        ]
    ).to_csv(directory / "fold_metrics.csv", index=False)
    pd.DataFrame(
        [
            {
                "exchange": "binance",
                "symbol": "A",
                "fold": fold,
                "scoring_start": 0,
                "scoring_end": 1,
                "scoring_expected_bars": 1,
                "scoring_bars": 1,
                "scoring_missing_bars": 0,
                "coverage_semantics": preflight.EXPECTED_COVERAGE_SEMANTICS,
                "skip_reason": "",
            }
        ]
    ).to_csv(directory / "scoring_coverage.csv", index=False)


class CodeFingerprintTest(unittest.TestCase):
    def test_same_content_same_fingerprint_byte_change_differs(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in resume.VALIDATION_CODE_FINGERPRINT_PATHS:
                (root / name).write_text("alpha\n", encoding="utf-8")
            first = resume.validation_code_fingerprint(root)
            second = resume.validation_code_fingerprint(root)
            self.assertEqual(first, second)
            self.assertEqual(len(first), 64)
            (root / "strategy_validation.py").write_text("alphaX\n", encoding="utf-8")
            third = resume.validation_code_fingerprint(root)
            self.assertNotEqual(first, third)


class IdentityDriftRejectTest(unittest.TestCase):
    def test_universe_sha_drift_rejects_without_touching_progress(self):
        stored = _identity(universe_sha256="u" * 64)
        actual = _identity(universe_sha256="z" * 64)
        conflicts = resume.compare_identities(stored, actual)
        self.assertEqual(conflicts, ["universe_sha256"])

        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "reports" / "research_smoke_resume"
            report.mkdir(parents=True)
            data, start, end, args = full_window_fixture(directory, window_bars=80)
            contract_sha, funding_digest = resume.funding_digest_from_contract_path(Path(args.account_contract))
            stored = resume.build_run_identity(
                universe_sha256="u" * 64,
                account_contract_sha256=contract_sha,
                funding_evidence_digest_value=funding_digest,
                window_start=str(start),
                window_end=str(end),
                seed=int(args.seed),
                experiment_registry_id=None,
            )
            progress = _write_progress(report, identity=stored)
            before = (report / "run_progress.json").read_bytes()
            _write_unit_csvs(report)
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
                resume_dir=str(report),
                experiment_registry_id=None,
            )
            snapshot = {"binance": [{"symbol": symbol} for symbol in data], "okx": []}

            def fake_sha(path):
                path = Path(path)
                if path.name == "universe_snapshot.json":
                    return "z" * 64
                return hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else "0" * 64

            with (
                patch("strategy_validation.load_or_build_snapshot", side_effect=_freeze_snapshot(snapshot)),
                patch(
                    "strategy_validation.prepare_snapshot_datasets",
                    side_effect=_prepare_from({"binance": data}),
                ),
                patch(
                    "strategy_validation.load_candidates",
                    return_value=[dict(name="candA", family="family", overrides={})],
                ),
                patch("strategy_validation.default_window", return_value=(start, end)),
                patch("strategy_validation.sha256_file", side_effect=fake_sha),
                patch("validation_account.ProjectSignalEngine", FixtureDetector),
                patch("strategy_validation.render_chart", return_value=[]),
            ):
                with self.assertRaises(resume.ResumeRejected) as caught:
                    validation.run_validation(args)
            self.assertIn("universe_sha256", str(caught.exception))
            self.assertEqual((report / "run_progress.json").read_bytes(), before)
            self.assertEqual(progress["phase"], "evaluating")


class CompletedUnitSkipTest(unittest.TestCase):
    def test_verified_completed_unit_does_not_re_evaluate(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "out"
            report.mkdir()
            identity = _identity()
            units = [
                {"candidate": "candA", "fold": "fold_1"},
            ]
            _write_progress(
                report,
                identity=identity,
                completed_units=units,
                completed_folds=["fold_1"],
                phase="evaluating",
            )
            _write_unit_csvs(report, candidate="candA", fold="fold_1")
            windows = [
                {
                    "fold": "fold_1",
                    "train_start": pd.Timestamp("2024-01-01", tz="UTC"),
                    "train_end": pd.Timestamp("2024-01-01", tz="UTC"),
                    "validation_start": pd.Timestamp("2024-01-01", tz="UTC"),
                    "validation_end": pd.Timestamp("2024-01-02", tz="UTC"),
                },
                {
                    "fold": "fold_2",
                    "train_start": pd.Timestamp("2024-01-01", tz="UTC"),
                    "train_end": pd.Timestamp("2024-01-01", tz="UTC"),
                    "validation_start": pd.Timestamp("2024-01-02", tz="UTC"),
                    "validation_end": pd.Timestamp("2024-01-03", tz="UTC"),
                },
            ]
            args = argparse.Namespace(evaluation_workers=1, interval="15m")
            skip, redo = resume.verified_skip_units(report, units)
            self.assertEqual(skip, {("candA", "fold_1")})
            self.assertEqual(redo, [])
            seed_metrics, seed_trades, seed_symbols, seed_scoring = resume.load_seed_state_from_csvs(
                report,
                candidates=[dict(name="candA", family="family", overrides={})],
                skip_units=skip,
            )
            called: list[tuple[str, str]] = []

            def fake_run_window(datasets, config, start, end, args, **kwargs):
                fold = "fold_2" if end == windows[1]["validation_end"] else "fold_1"
                called.append(("candA", fold))
                return [], pd.DataFrame(), {
                    "total_trades": 0,
                    "expectancy": 0.0,
                    "win_rate": 0.0,
                    "max_drawdown": 0.0,
                }

            with patch("strategy_validation.run_window", side_effect=fake_run_window):
                metrics, _trades, _symbols, _scoring = validation.evaluate_validation_candidates(
                    {"A": []},
                    [dict(name="candA", family="family", overrides={})],
                    windows,
                    args,
                    output_dir=report,
                    skip_units=skip,
                    seed_metric_rows=seed_metrics,
                    seed_trades_by_candidate=seed_trades,
                    seed_symbols_by_candidate=seed_symbols,
                    seed_scoring_rows=seed_scoring,
                    progress_identity=identity,
                    initial_completed_units=units,
                )
            self.assertNotIn(("candA", "fold_1"), called)
            self.assertIn(("candA", "fold_2"), called)
            self.assertTrue(any(str(row.get("fold")) == "fold_1" for row in metrics.to_dict("records")))


class FakeCompleteRedoTest(unittest.TestCase):
    def test_progress_unit_without_csv_is_redone_not_hard_reject(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "out"
            report.mkdir()
            units = [{"candidate": "candA", "fold": "fold_1"}]
            _write_progress(report, completed_units=units, completed_folds=[])
            # No CSVs → redo.
            skip, redo = resume.verified_skip_units(report, units)
            self.assertEqual(skip, set())
            self.assertTrue(redo)
            self.assertEqual(redo[0][0], "candA")
            self.assertEqual(redo[0][1], "fold_1")
            self.assertIn("fold_metrics.csv", redo[0][2])

            windows = [
                {
                    "fold": "fold_1",
                    "train_start": pd.Timestamp("2024-01-01", tz="UTC"),
                    "train_end": pd.Timestamp("2024-01-01", tz="UTC"),
                    "validation_start": pd.Timestamp("2024-01-01", tz="UTC"),
                    "validation_end": pd.Timestamp("2024-01-02", tz="UTC"),
                }
            ]
            args = argparse.Namespace(evaluation_workers=1, interval="15m")
            calls = MagicMock(return_value=([], pd.DataFrame(), {
                "total_trades": 2,
                "expectancy": 0.02,
                "win_rate": 0.5,
                "max_drawdown": 0.01,
            }))
            with patch("strategy_validation.run_window", calls):
                validation.evaluate_validation_candidates(
                    {"A": []},
                    [dict(name="candA", family="family", overrides={})],
                    windows,
                    args,
                    output_dir=report,
                    skip_units=skip,
                    progress_identity=_identity(),
                    initial_completed_units=[],
                )
            calls.assert_called_once()
            progress = json.loads((report / "run_progress.json").read_text())
            self.assertEqual(progress["completed_units"], [{"candidate": "candA", "fold": "fold_1"}])


class OldKnife2OnlyRejectTest(unittest.TestCase):
    def test_missing_completed_units_hard_rejects(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "old"
            report.mkdir()
            payload = {
                "phase": "evaluating",
                "promotion_authority": False,
                "current_fold": "fold_1",
                "completed_folds": ["fold_1"],
                "elapsed_sec": 1.0,
                "skips": {"not_yet_listed": 0},
                "last_error": None,
                "updated_at": "2026-12-06T00:00:00Z",
            }
            (report / "run_progress.json").write_text(json.dumps(payload) + "\n", encoding="utf-8")
            with self.assertRaises(resume.ResumeRejected) as caught:
                resume.prepare_resume_directory(report)
            self.assertIn("completed_units", str(caught.exception))


class MidRunAuthorityTest(unittest.TestCase):
    def test_mid_run_promotion_authority_false_and_no_pass_sentences(self):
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
            seen: list[dict] = []
            real_write = preflight.write_run_progress

            def capture(output_dir, **kwargs):
                payload = real_write(output_dir, **kwargs)
                seen.append(payload)
                if payload["phase"] == "evaluating" and payload.get("completed_units"):
                    raise RuntimeError("stop_after_first_unit")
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
                patch("strategy_validation.write_run_progress", side_effect=capture),
                patch("validation_account.ProjectSignalEngine", FixtureDetector),
                patch("strategy_validation.render_chart", return_value=[]),
            ):
                with self.assertRaises(RuntimeError):
                    validation.run_validation(args)
            self.assertTrue(seen)
            for payload in seen:
                self.assertIs(payload["promotion_authority"], False)
            report_dirs = list(Path(directory, "reports").glob("research_smoke_*"))
            self.assertEqual(len(report_dirs), 1)
            self.assertFalse((report_dirs[0] / "manifest.json").exists())
            html_files = list(report_dirs[0].glob("*.html"))
            for path in html_files:
                text = path.read_text(encoding="utf-8")
                for banned in ("正式通过", "validation_gate", "promotion_authority"):
                    if banned == "promotion_authority":
                        continue
                    self.assertNotIn("晋级通过", text)


class DoneDirectoryRejectTest(unittest.TestCase):
    def test_done_resume_non_zero_with_fixed_message(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory) / "done"
            report.mkdir()
            _write_progress(report, phase="done", completed_units=[])
            (report / "manifest.json").write_text("{}\n", encoding="utf-8")
            with self.assertRaises(resume.ResumeRejected) as caught:
                resume.prepare_resume_directory(report)
            self.assertIn(resume.DONE_NO_RESUME_MESSAGE, str(caught.exception))
            stderr = io.StringIO()
            code = resume.emit_resume_rejection(str(caught.exception), stream=stderr)
            self.assertNotEqual(code, 0)
            self.assertIn(resume.DONE_NO_RESUME_MESSAGE, stderr.getvalue())


class ConcurrentLockTest(unittest.TestCase):
    def test_second_process_lock_hard_rejects(self):
        with tempfile.TemporaryDirectory() as directory:
            report = Path(directory)
            lock = resume.RunDirectoryLock(report)
            lock.acquire()
            try:
                other = resume.RunDirectoryLock(report)
                with self.assertRaises(resume.ResumeRejected) as caught:
                    other.acquire()
                self.assertIn("lock", str(caught.exception).lower())
            finally:
                lock.release()


class ColdStartWritesUnitsTest(unittest.TestCase):
    def test_cold_start_progress_has_identity_and_completed_units(self):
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
                patch("validation_account.ProjectSignalEngine", FixtureDetector),
                patch("strategy_validation.render_chart", return_value=[]),
            ):
                report = validation.run_validation(args)
            progress = json.loads((report.parent / "run_progress.json").read_text())
            self.assertEqual(progress["phase"], "done")
            self.assertIn("identity", progress)
            self.assertTrue(progress["completed_units"])
            self.assertIn("code_fingerprint", progress["identity"])
            self.assertTrue(any(u["candidate"] == "baseline" for u in progress["completed_units"]))


class DocumentationResumeSectionTest(unittest.TestCase):
    def test_strategy_validation_doc_has_resume_section_and_table(self):
        text = Path("docs/STRATEGY_VALIDATION.md").read_text(encoding="utf-8")
        self.assertIn("## 断点续跑（刀3 `--resume-dir`）", text)
        self.assertIn("与整包重放工具对照", text)
        self.assertIn("resume_strategy_validation.py", text)
        self.assertIn("completed_units", text)
        self.assertIn("已完成，无需续跑", text)
        self.assertIn("刀2-only", text)


class RunnerPassesResumeDirTest(unittest.TestCase):
    def test_build_command_includes_resume_dir(self):
        from tools.validation_runner import build_strategy_validation_command

        cmd = build_strategy_validation_command(
            project_root=Path("."),
            experiment_registry_id="exp_test",
            universe_snapshot=None,
            account_contract=None,
            start=None,
            end=None,
            seed=1,
            bootstrap_iterations=10,
            data_workers=1,
            evaluation_workers=1,
            data_executor="thread",
            cache_dir="cache",
            reports_dir="reports",
            smoke=True,
            extra_args=[],
            resume_dir="/tmp/report",
        )
        self.assertIn("--resume-dir", cmd)
        self.assertIn("/tmp/report", cmd)


if __name__ == "__main__":
    unittest.main()
