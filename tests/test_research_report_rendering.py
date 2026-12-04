"""Offline contracts for research report rendering and the original CLI entry points."""

from __future__ import annotations

import contextlib
import hashlib
import importlib
import inspect
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import warnings
from pathlib import Path
from unittest.mock import patch

import pandas as pd

import analyze_child_signal_backtest as child
import analyze_trade_regime as regime

ROOT = Path(__file__).resolve().parents[1]


def child_inputs(protection: bool = True, diagnosis: int = 0):
    trades = pd.DataFrame([
        {
            "symbol": '<BTC & "quoted">', "sample": sample,
            "exit_reason": "protection_reached" if protection else "stop_loss",
            "bars_held": 2, "pre_exit_mfe_r": 1.2, "horizon_mfe_r": 2.5,
            "horizon_close_return_pct": 0.015, "hit_2r_before_initial_stop": "true",
            "first_2r_bar": 4, "first_initial_stop_bar": 7,
            "hit_1r_before_initial_stop": True, "hit_1_5r_before_initial_stop": "yes",
            "horizon_close_r_path": "[0, 0.5, 1, 1.5, 2]",
            "return_pct": 0.01, "entry_time": f"2026-01-0{index + 1}T00:00:00Z",
            "entry_price": 100.0, "initial_risk": 1.0, "initial_stop_loss": 99.0,
            "first_1r_bar": 2, "first_1_5r_bar": 3, "horizon_close_price": 102.0,
        }
        for index, sample in enumerate(("fit", "holdout"))
    ])
    metrics = pd.DataFrame([
        {"sample": sample, "trades": count, "win_rate": 0.5, "win_rate_ci_low": 0.1,
         "win_rate_ci_high": 0.9, "expectancy": 0.01, "expectancy_ci_low": -0.01,
         "expectancy_ci_high": 0.02, "double_cost_expectancy": 0.008}
        for sample, count in (("all", 2), ("fit", 1), ("holdout", 1))
    ])
    cf = pd.DataFrame([
        {"reward_risk": rr, "win_rate": 0.5, "expectancy": mean,
         "expectancy_ci_low": low, "expectancy_ci_high": 0.03,
         "target_rate": 0.5, "stop_rate": 0.25, "timeout_rate": 0.25}
        for rr, mean, low in (
            (1.0, -0.01 if diagnosis == 0 else 0.01, -0.02),
            (1.5, 0.02, 0.005 if diagnosis == 1 else -0.01),
            (2.0, 0.01, -0.01),
        )
    ])
    return trades, metrics, cf


def regime_inputs(promising: bool = False, empty: bool = False):
    stats = {"trades": 2, "avg_return_pct": 0.0125, "take_profit_rate": 0.5}
    summary = {
        "overall": stats, "fit": {**stats, "avg_return_pct": None},
        "holdout": {**stats, "avg_return_pct": float("nan")},
        "promising_regime_count": int(promising),
        "coverage": {"symbols_requested": 2, "symbols_ok": 1, "symbols_failed": 1},
    }
    shift = pd.DataFrame([
        {"metric": "btc_ret_30d", "fit_mean": 0.01, "holdout_mean": None,
         "fit_median": 3.0, "holdout_minus_fit_mean": float("nan")},
    ])
    distribution = pd.DataFrame([
        {"bucket": "breadth_bucket", "value": "weak", "fit_share": 0.2,
         "holdout_share": 0.4, "holdout_minus_fit_share": 0.2},
        {"bucket": "breadth_bucket", "value": "strong", "fit_share": 0.8,
         "holdout_share": 0.6, "holdout_minus_fit_share": -0.2},
    ])
    groups = pd.DataFrame([{"bucket": "btc_direction_bucket", "value": "uptrend",
                            "trades": 2, "avg_return_pct": -0.01}])
    candidates = pd.DataFrame([{"scope": "holdout", "mean_return_pct": 0.02,
                                "ci025_return_pct": -0.01, "p_nonpositive": 0.1}])
    symbols = pd.DataFrame([
        {"symbol": "AAA", "trades": 1, "avg_return_pct": -0.01},
        {"symbol": "ZZZ", "trades": 1, "avg_return_pct": 0.02},
    ])
    coverage = [{"symbol": "AAA", "status": "ok"},
                {"symbol": "ZZZ", "status": "<em>offline & unavailable</em>"}]
    if empty:
        shift, groups, candidates, symbols = (pd.DataFrame() for _ in range(4))
        distribution = pd.DataFrame(columns=["holdout_minus_fit_share"])
        coverage = []
    return summary, shift, distribution, groups, candidates, symbols, coverage, '<run & "id">'


class ResearchReportRenderingTests(unittest.TestCase):
    def test_child_html_contract(self):
        # SHA-256 snapshots were captured from the pre-refactor HTML, not regenerated
        # from the new renderer. Text assertions explain important byte-level contracts.
        snapshots = {
            (True, 0): "2e8fe10fc63ca3130170ed6f7811e68f9676d3ae7329600d84b03bc850f2f671",
            (True, 1): "1373ab0f1359e9b9899aa6b96313781281a18e304c03bf9f1daa5a3ddd367a5d",
            (False, 2): "4c97c7ccd80fe25a48ab88431872f9cd14366ea21c0508a8d876028e2d45457b",
        }
        for (protection, diagnosis), expected in snapshots.items():
            with self.subTest(protection=protection, diagnosis=diagnosis):
                trades, metrics, cf = child_inputs(protection, diagnosis)
                originals = [frame.copy(deep=True) for frame in (trades, metrics, cf)]
                report = child.build_report(Path("unused"), trades, metrics, cf, 7,
                                            {'gate <&"': diagnosis == 1}, 0.5, 0.75)
                self.assertEqual(hashlib.sha256(report.encode()).hexdigest(), expected)
                self.assertIn("gate &lt;&amp;&quot;", report)
                self.assertIn('data-contract-section="executive-summary"', report)
                for name in ("sample_size", "exit_reasons", "target_reach", "counterfactual_rr", "winner_paths"):
                    self.assertIn(f'src="{name}.png"', report)
                if protection:
                    self.assertIn("&lt;BTC &amp; &quot;quoted&quot;&gt;", report)
                else:
                    self.assertIn("没有 protection_reached 交易。", report)
                for original, actual in zip(originals, (trades, metrics, cf)):
                    pd.testing.assert_frame_equal(actual, original)

    def test_regime_html_contract(self):
        snapshots = {(False, False): "3212d4a6af4f3c23865ee9b92649cec16d10e3dcfc3973565e150f1e865a6e46",
                     (True, False): "a3aac60607c0ec4a1ab29d38c84aa3394cfd7163cb03c3afbbdd80467f8e77c3", (False, True): "721939c946f0dbe257aea06584335bb2d874ffa5ab2d5d187bfcf82c77b77801"}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "report.html"
            for (promising, empty), expected in snapshots.items():
                with self.subTest(promising=promising, empty=empty):
                    inputs = regime_inputs(promising, empty)
                    originals = [frame.copy(deep=True) for frame in inputs[1:6]]
                    self.assertIsNone(regime.write_html(path, *inputs))
                    report = path.read_text(encoding="utf-8")
                    self.assertEqual(hashlib.sha256(report.encode()).hexdigest(), expected)
                    self.assertIn("&lt;run &amp; &quot;id&quot;&gt;", report)
                    self.assertIn("总体期望/笔", report)
                    self.assertIn("1.25%", report)
                    self.assertIn("—", report)
                    if empty:
                        self.assertEqual(report.count("<p class='muted'>无数据。</p>"), 7)
                    else:
                        # Existing pandas escape=False behavior is intentionally preserved.
                        self.assertIn("<em>offline & unavailable</em>", report)
                    for original, actual in zip(originals, inputs[1:6]):
                        pd.testing.assert_frame_equal(actual, original)

    def test_table_formatting_retains_distinct_null_and_escaping_policies(self):
        frame = pd.DataFrame([{"label<&": "<b>&", "value": float("nan")}])
        table = child.html_table(frame, ["label<&", "value"], {"value": child.pct})
        self.assertIn("<th>label&lt;&amp;</th>", table)
        self.assertIn("<td>&lt;b&gt;&amp;</td>", table)
        self.assertIn("<td>nan%</td>", table)
        self.assertEqual(child.pct(0.01234), "1.23%")
        with self.assertRaises(TypeError):
            child.pct(None)
        self.assertEqual(regime.pct(None), "—")
        self.assertEqual(regime.num(float("nan")), "—")
        self.assertEqual(regime.pct(0.01234, digits=3), "1.234%")
        self.assertEqual(regime.num(3, digits=2), "3.00")
        self.assertEqual(regime.df_html(pd.DataFrame()), "<p class='muted'>无数据。</p>")
        raw = pd.DataFrame([{"label": "<b>first</b>", "avg_return_pct": 0.01},
                            {"label": "second", "avg_return_pct": 0.02}])
        table = regime.df_html(raw, max_rows=1)
        self.assertIn("<b>first</b>", table)
        self.assertIn("1.00%", table)
        self.assertNotIn("second", table)

    def test_cli_parsing_defaults_and_overrides(self):
        with patch.object(sys, "argv", ["child", "--run-dir", "run"]):
            args = child.parse_args()
        self.assertEqual((args.bootstrap_iterations, args.seed), (2000, 20260622))
        self.assertIsNone(args.output_dir)
        self.assertIsNone(args.baseline_trades)
        with patch.object(sys, "argv", ["child", "--run-dir", "run", "--baseline-trades", "old.csv",
                                        "--output-dir", "out", "--bootstrap-iterations", "3", "--seed", "42"]):
            args = child.parse_args()
        self.assertEqual((args.run_dir, args.baseline_trades, args.output_dir),
                         (Path("run"), Path("old.csv"), Path("out")))
        self.assertEqual((args.bootstrap_iterations, args.seed), (3, 42))
        with patch.object(sys, "argv", ["regime", "--run-dir", "run"]):
            args = regime.parse_args()
        self.assertEqual(args.cache_dir, Path("runtime/regime-analysis-cache"))
        self.assertIsNone(args.output_dir)
        self.assertEqual((args.benchmark_symbol, args.instrument_type, args.daily_interval), ("BTCUSDT", "SWAP", "1d"))
        self.assertEqual((args.warmup_days, args.min_group_trades, args.max_breadth_symbols), (260, 10, 0))
        with patch.object(sys, "argv", ["regime", "--run-dir", "run", "--cache-dir", "cache", "--output-dir", "out",
                                        "--benchmark-symbol", "ETHUSDT", "--instrument-type", "SPOT",
                                        "--daily-interval", "2d", "--warmup-days", "90", "--min-group-trades", "2",
                                        "--max-breadth-symbols", "5"]):
            args = regime.parse_args()
        self.assertEqual((args.cache_dir, args.output_dir), (Path("cache"), Path("out")))
        self.assertEqual((args.benchmark_symbol, args.instrument_type, args.daily_interval), ("ETHUSDT", "SPOT", "2d"))
        self.assertEqual((args.warmup_days, args.min_group_trades, args.max_breadth_symbols), (90, 2, 5))

    def test_script_help_does_not_run_analysis(self):
        with tempfile.TemporaryDirectory() as directory:
            for script in ("analyze_child_signal_backtest.py", "analyze_trade_regime.py"):
                result = subprocess.run([sys.executable, str(ROOT / script), "--help"], cwd=directory,
                                        text=True, capture_output=True, check=False, timeout=30)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("--run-dir", result.stdout)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_original_import_surface_and_signatures(self):
        names = {
            child: ("json_default", "parse_args", "sample_metrics", "numeric_bar", "as_bool", "bool_series",
                    "counterfactual_returns", "counterfactual_table", "parse_r_path", "add_chart_header",
                    "chart_theme", "save_figure", "render_charts", "html_table", "pct", "build_report", "sha256", "main"),
            regime: ("parse_args", "as_utc_timestamp", "pct", "num", "ensure_utc", "expanding_percentile",
                     "rows_to_daily_frame", "add_btc_metrics", "fetch_daily", "add_symbol_metrics", "fetch_breadth_frame",
                     "bucket_direction", "bucket_percentile", "bucket_breadth", "bucket_relative_strength", "bucket_drawdown",
                     "enrich_trades", "aggregate", "grouped_stats", "environment_shift", "bucket_distribution", "symbol_stats",
                     "bootstrap_mean", "candidate_checks", "format_stats_table", "df_html", "make_summary", "write_html", "main"),
        }
        for module, functions in names.items():
            for name in functions:
                self.assertTrue(callable(getattr(module, name)), f"{module.__name__}.{name}")
        child_display = importlib.import_module("research_reports.child_signal")
        regime_display = importlib.import_module("research_reports.trade_regime")
        self.assertIs(child.html_table, child_display.html_table)
        self.assertIs(child.save_figure, child_display.save_figure)
        self.assertIs(regime.write_html, regime_display.write_html)
        self.assertEqual(list(inspect.signature(child.render_charts).parameters),
                         ["output_dir", "trades", "metrics", "counterfactual", "old_exact_count"])
        self.assertEqual(list(inspect.signature(child.build_report).parameters),
                         ["output_dir", "trades", "metrics", "counterfactual", "old_exact_count", "gates", "symbol_breadth", "concentration"])
        self.assertEqual(list(inspect.signature(regime.write_html).parameters),
                         ["path", "summary", "shift", "distribution", "group_stats", "candidate_check_frame", "symbols", "coverage", "run_id"])
        self.assertEqual(inspect.signature(regime.pct).parameters["digits"].default, 2)
        self.assertEqual(inspect.signature(regime.df_html).parameters["max_rows"].default, 20)

    def test_fresh_imports_do_not_start_work(self):
        code = '''
import importlib
import os
import sys

def deny_work(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "os.mkdir", "subprocess.Popen", "os.system"}:
        raise AssertionError("unexpected import work: " + event)
    if event == "open":
        mode, flags = args[1], args[2]
        if (isinstance(mode, str) and any(c in mode for c in "wax+")) or (flags & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)):
            raise AssertionError("unexpected import write: " + str(args[0]))

sys.addaudithook(deny_work)
before = os.environ.get("MPLCONFIGDIR")
for name in ("research_reports", "research_reports.child_signal", "research_reports.trade_regime",
             "analyze_child_signal_backtest", "analyze_trade_regime"):
    importlib.import_module(name)
assert os.environ.get("MPLCONFIGDIR") == before
assert "matplotlib.pyplot" not in sys.modules
assert "seaborn" not in sys.modules
'''
        with tempfile.TemporaryDirectory() as directory:
            env = {**os.environ, "PYTHONPATH": str(ROOT)}
            result = subprocess.run([sys.executable, "-B", "-c", code], cwd=directory, env=env,
                                    text=True, capture_output=True, check=False, timeout=30)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout, "")
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_chart_preparation_preserves_counts_bool_parsing_and_missing_paths(self):
        trades, metrics, cf = child_inputs()
        trades.loc[0, "horizon_close_r_path"] = "invalid"
        trades.loc[0, "hit_1r_before_initial_stop"] = False
        expected = [{"file": "prepared.png"}]
        with patch.object(child, "render_chart_data", return_value=expected) as draw:
            self.assertIs(child.render_charts(Path("out"), trades, metrics, cf, None), expected)
        output, samples, exits, reach, actual_cf, paths, count = draw.call_args.args
        self.assertEqual((output, count), (Path("out"), 2))
        self.assertEqual(samples["trades"].tolist(), [1, 1, 2])
        self.assertEqual(exits["trades"].tolist(), [2])
        self.assertEqual(reach["rate"].tolist(), [0.5, 1.0, 1.0])
        self.assertIs(actual_cf, cf)
        self.assertEqual(paths[0], ([], 0, ""))
        self.assertEqual(paths[1], ([0.0, 0.5, 1.0, 1.5, 2.0], 2, '<BTC & "quoted"> / holdout'))

    def test_chart_files_and_map_remain_aligned_with_html(self):
        # Real local plotting, no network or API. PNG bytes depend on installed fonts;
        # the stable contract is filenames, valid PNGs, and the HTML/chart-map links.
        import matplotlib

        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {"MPLCONFIGDIR": directory}):
            matplotlib.use("Agg")
            import matplotlib.pyplot as plt

            try:
                trades, metrics, cf = child_inputs()
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore", UserWarning)
                    chart_map = child.render_charts(Path(directory), trades, metrics, cf, 7)
                self.assertEqual([row["section"] for row in chart_map], ["sample", "exit", "target", "counterfactual", "paths"])
                self.assertEqual([row["type"] for row in chart_map], ["bar", "ranked bar", "bar", "dot interval", "multi-series line"])
                report = child.build_report(Path(directory), trades, metrics, cf, 7, {}, 0.5, 0.75)
                for chart in chart_map:
                    image = Path(directory) / chart["file"]
                    self.assertTrue(image.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
                    self.assertIn(f'src="{image.name}"', report)
            finally:
                plt.close("all")

    def test_regime_main_offline_artifacts_and_default_output(self):
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            trades, _, _ = child_inputs()
            trades["symbol"] = ["AAA", "ZZZ"]
            trades["exit_time"] = ["2026-01-01T01:00:00Z", "2026-01-02T01:00:00Z"]
            trades.to_csv(run / "trades.csv", index=False)
            (run / "manifest.json").write_text(json.dumps({"run_id": "offline-run"}), encoding="utf-8")
            daily = pd.DataFrame({
                "symbol": "BTCUSDT", "available_at": pd.date_range("2025-01-01", periods=400, tz="UTC"),
                "open": [100 + i * 0.2 for i in range(400)],
                "close": [100 + i * 0.2 for i in range(400)],
                "high": [101 + i * 0.2 for i in range(400)],
                "low": [99 + i * 0.2 for i in range(400)], "volume": 1000,
            })
            coverage = [{"symbol": "AAA", "status": "empty"}, {"symbol": "ZZZ", "status": "empty"}]
            cache = run / "cache"
            stdout = io.StringIO()
            with patch.object(sys, "argv", ["regime", "--run-dir", str(run), "--cache-dir", str(cache)]), \
                    patch.object(regime, "fetch_daily", return_value=daily) as fetch, \
                    patch.object(regime, "fetch_breadth_frame", return_value=(pd.DataFrame(), coverage, pd.DataFrame())) as breadth, \
                    patch.object(regime, "fetch_okx_klines_range", side_effect=AssertionError("network forbidden")) as remote, \
                    contextlib.redirect_stdout(stdout):
                regime.main()
            remote.assert_not_called()
            self.assertEqual(fetch.call_args.args[0], "BTCUSDT")
            self.assertEqual(fetch.call_args.args[3:], ("SWAP", cache))
            self.assertEqual(breadth.call_args.args[0], ["AAA", "ZZZ"])
            summary = json.loads(stdout.getvalue())
            self.assertEqual(summary["run_id"], "offline-run")
            self.assertEqual(summary["overall"]["trades"], 2)
            self.assertEqual(summary["inputs"]["min_group_trades"], 10)
            self.assertEqual(summary["coverage"], {"symbols_requested": 2, "symbols_ok": 0, "symbols_failed": 2})
            self.assertEqual(json.loads((run / "regime_attribution_summary.json").read_text()), summary)
            report = (run / "regime_attribution_report.html").read_text(encoding="utf-8")
            self.assertIn("offline-run", report)
            for name in ("trades_with_regime", "regime_group_stats", "regime_candidate_checks", "regime_environment_shift",
                         "regime_bucket_distribution", "regime_symbol_outcomes", "regime_data_coverage"):
                self.assertTrue((run / f"{name}.csv").exists())

    def test_child_main_offline_artifacts_and_default_output(self):
        with tempfile.TemporaryDirectory() as directory:
            run = Path(directory)
            trades, _, _ = child_inputs()
            trades.to_csv(run / "trades.csv", index=False)
            (run / "manifest.json").write_text(json.dumps({"args": {"fee_rate": 0.001}}), encoding="utf-8")

            def fake_charts(output_dir, *_args):
                names = ["sample_size", "exit_reasons", "target_reach", "counterfactual_rr", "winner_paths"]
                for name in names:
                    (output_dir / f"{name}.png").write_bytes(b"offline-chart")
                return [{"file": f"{name}.png"} for name in names]

            stdout = io.StringIO()
            with patch.object(sys, "argv", ["child", "--run-dir", str(run), "--bootstrap-iterations", "3", "--seed", "9"]), \
                    patch.object(child, "render_charts", side_effect=fake_charts), contextlib.redirect_stdout(stdout):
                child.main()
            output = run / "child_signal_analysis"
            self.assertEqual(stdout.getvalue().strip(), str(output / "report.html"))
            metrics = json.loads((output / "analysis_metrics.json").read_text())
            self.assertEqual((metrics["bootstrap_iterations"], metrics["seed"], metrics["new_total_trades"]), (3, 9, 2))
            hashes = json.loads((output / "artifact_hashes.json").read_text())
            self.assertEqual(len(hashes), 12)
            for name, digest in hashes.items():
                self.assertEqual(hashlib.sha256((output / name).read_bytes()).hexdigest(), digest)
            notes = json.loads((output / "source_notes.json").read_text())
            self.assertEqual(notes["source_run"], str(run))
            self.assertEqual(len(notes["chart_map"]), 5)


if __name__ == "__main__":
    unittest.main()
