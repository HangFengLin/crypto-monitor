#!/usr/bin/env python3
"""Build a decision report for a pre-filtered universe child-signal run."""

from __future__ import annotations

import argparse
import ast
import hashlib
import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from backtest_statistics import weekly_block_bootstrap_summary, wilson_interval
from research_reports.child_signal import COLORS as COLORS
from research_reports.child_signal import TOKENS as TOKENS
from research_reports.child_signal import add_chart_header as add_chart_header
from research_reports.child_signal import chart_theme as chart_theme
from research_reports.child_signal import html_table as html_table
from research_reports.child_signal import pct as pct
from research_reports.child_signal import render_chart_data, render_report
from research_reports.child_signal import save_figure as save_figure

SEED = 20260622
ITERATIONS = 2000


def json_default(value: Any) -> Any:
    if isinstance(value, np.bool_):
        return bool(value)
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.floating):
        return float(value)
    if isinstance(value, np.ndarray):
        return value.tolist()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="分析独立子信号 universe 回测和止盈路径")
    parser.add_argument("--run-dir", type=Path, required=True)
    parser.add_argument("--baseline-trades", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--bootstrap-iterations", type=int, default=ITERATIONS)
    parser.add_argument("--seed", type=int, default=SEED)
    return parser.parse_args()


def sample_metrics(
    frame: pd.DataFrame,
    label: str,
    *,
    fee_rate: float,
    iterations: int,
    seed: int,
) -> dict[str, Any]:
    returns = pd.to_numeric(frame.get("return_pct"), errors="coerce").dropna()
    wins = int((returns > 0).sum())
    low, high = wilson_interval(wins, len(returns))
    bootstrap = weekly_block_bootstrap_summary(
        frame.to_dict("records"),
        value_key="return_pct",
        time_key="entry_time",
        iterations=iterations,
        seed=seed,
    )
    gross_profit = float(returns[returns > 0].sum())
    gross_loss = abs(float(returns[returns <= 0].sum()))
    return {
        "sample": label,
        "trades": int(len(returns)),
        "win_rate": wins / len(returns) if len(returns) else 0.0,
        "win_rate_ci_low": low,
        "win_rate_ci_high": high,
        "expectancy": float(returns.mean()) if len(returns) else 0.0,
        "expectancy_ci_low": bootstrap["ci_low"],
        "expectancy_ci_high": bootstrap["ci_high"],
        "p_nonpositive": bootstrap["p_nonpositive"],
        "profit_factor": gross_profit / gross_loss if gross_loss else float("inf"),
        "double_cost_expectancy": float((returns - fee_rate * 2).mean()) if len(returns) else 0.0,
    }


def numeric_bar(value: Any) -> int | None:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return None
    return int(value)


def as_bool(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes"}
    return bool(value)


def bool_series(series: pd.Series) -> pd.Series:
    return series.map(as_bool)


def counterfactual_returns(frame: pd.DataFrame, reward_risk: float, fee_rate: float) -> pd.DataFrame:
    result = frame.copy()
    target_column = {1.0: "first_1r_bar", 1.5: "first_1_5r_bar", 2.0: "first_2r_bar"}[reward_risk]
    returns: list[float] = []
    reasons: list[str] = []
    for row in result.to_dict("records"):
        entry = float(row["entry_price"])
        risk = float(row["initial_risk"])
        stop = numeric_bar(row.get("first_initial_stop_bar"))
        target = numeric_bar(row.get(target_column))
        if stop is not None and (target is None or stop <= target):
            exit_price = float(row["initial_stop_loss"])
            reason = "stop_loss"
        elif target is not None:
            exit_price = entry + risk * reward_risk
            reason = "target"
        else:
            exit_price = float(row["horizon_close_price"])
            reason = "timeout"
        returns.append(exit_price / entry - 1 - fee_rate * 2)
        reasons.append(reason)
    result["counterfactual_return"] = returns
    result["counterfactual_reason"] = reasons
    return result


def counterfactual_table(
    frame: pd.DataFrame,
    *,
    fee_rate: float,
    iterations: int,
    seed: int,
) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for index, multiple in enumerate((1.0, 1.5, 2.0)):
        simulated = counterfactual_returns(frame, multiple, fee_rate)
        stats = weekly_block_bootstrap_summary(
            simulated.rename(columns={"counterfactual_return": "value"}).to_dict("records"),
            value_key="value",
            time_key="entry_time",
            iterations=iterations,
            seed=seed + index,
        )
        reasons = simulated["counterfactual_reason"].value_counts()
        rows.append(
            {
                "reward_risk": multiple,
                "trades": len(simulated),
                "win_rate": float((simulated["counterfactual_return"] > 0).mean()),
                "expectancy": stats["mean"],
                "expectancy_ci_low": stats["ci_low"],
                "expectancy_ci_high": stats["ci_high"],
                "p_nonpositive": stats["p_nonpositive"],
                "target_rate": float(reasons.get("target", 0) / len(simulated)) if len(simulated) else 0.0,
                "stop_rate": float(reasons.get("stop_loss", 0) / len(simulated)) if len(simulated) else 0.0,
                "timeout_rate": float(reasons.get("timeout", 0) / len(simulated)) if len(simulated) else 0.0,
            }
        )
    return pd.DataFrame(rows)


def parse_r_path(value: Any) -> list[float]:
    if isinstance(value, list):
        return [float(item) for item in value]
    if value in (None, "") or (isinstance(value, float) and math.isnan(value)):
        return []
    try:
        parsed = ast.literal_eval(str(value))
    except (ValueError, SyntaxError):
        return []
    return [float(item) for item in parsed] if isinstance(parsed, list) else []


def render_charts(
    output_dir: Path,
    trades: pd.DataFrame,
    metrics: pd.DataFrame,
    counterfactual: pd.DataFrame,
    old_exact_count: int | None,
) -> list[dict[str, Any]]:
    """Prepare chart series in the analysis layer; drawing is delegated."""
    sample_rows = []
    if old_exact_count is not None:
        sample_rows.append({"cohort": "旧混合回测\n事后 exact", "trades": old_exact_count})
    for sample in ("fit", "holdout"):
        count = int(metrics.loc[metrics["sample"] == sample, "trades"].iloc[0])
        sample_rows.append({"cohort": f"独立回测\n{sample}", "trades": count})
    sample_rows.append({"cohort": "独立回测\n总样本", "trades": len(trades)})
    sample_frame = pd.DataFrame(sample_rows)
    exits = trades["exit_reason"].value_counts().rename_axis("exit_reason").reset_index(name="trades")
    exits = exits.sort_values("trades")
    reach = pd.DataFrame(
        {
            "target": ["1R", "1.5R", "2R"],
            "rate": [
                bool_series(trades["hit_1r_before_initial_stop"]).mean(),
                bool_series(trades["hit_1_5r_before_initial_stop"]).mean(),
                bool_series(trades["hit_2r_before_initial_stop"]).mean(),
            ],
        }
    )
    protection = trades[trades["exit_reason"] == "protection_reached"].copy()
    protection = protection.sort_values("horizon_mfe_r", ascending=False).head(5)
    paths = []
    for _, row in protection.iterrows():
        path = parse_r_path(row.get("horizon_close_r_path"))
        if not path:
            # Preserve palette positions even when a selected trade has no path.
            paths.append(([], 0, ""))
            continue
        exit_bar = max(0, min(int(row["bars_held"]), len(path) - 1))
        paths.append((path, exit_bar, f"{row['symbol']} / {row['sample']}"))
    return render_chart_data(output_dir, sample_frame, exits, reach, counterfactual, paths, len(trades))


def build_report(
    output_dir: Path,
    trades: pd.DataFrame,
    metrics: pd.DataFrame,
    counterfactual: pd.DataFrame,
    old_exact_count: int | None,
    gates: dict[str, bool],
    symbol_breadth: float,
    concentration: float,
) -> str:
    """Keep the original API while preparing analytical facts for presentation."""
    exit_counts = trades["exit_reason"].value_counts()
    protection_count = int(exit_counts.get("protection_reached", 0))
    tp_count = int(exit_counts.get("take_profit", 0))
    protected = trades[trades["exit_reason"] == "protection_reached"].copy()
    protected_2r = protected[
        protected.apply(
            lambda row: numeric_bar(row.get("first_2r_bar")) is not None
            and (numeric_bar(row.get("first_initial_stop_bar")) is None or numeric_bar(row.get("first_2r_bar")) < numeric_bar(row.get("first_initial_stop_bar"))),
            axis=1,
        )
    ]
    reliable = all(gates.values())
    cf = counterfactual.set_index("reward_risk")
    if cf.loc[1.0, "expectancy"] <= 0:
        tp_diagnosis = "即使 1R 固定目标也没有正期望，首要问题更像是进场质量，而不是单纯把 2R 调低。"
    elif cf.loc[1.5, "expectancy"] > cf.loc[1.0, "expectancy"] and cf.loc[1.5, "expectancy_ci_low"] > 0:
        tp_diagnosis = "1.5R 路径期望优于 1R 且区间为正，现有 1R 立即平仓过早；应先研究真正的保护止损状态机。"
    else:
        tp_diagnosis = "1R 之后的延长持有没有稳定改善期望，说明该子信号的趋势延续弱；直接把 TP 改成 1.5R/2R 不能解决问题。"

    typical = protected.sort_values("horizon_mfe_r", ascending=False).head(10).copy()
    if not typical.empty:
        typical["2R_before_stop"] = typical["hit_2r_before_initial_stop"].map(as_bool)
    return render_report(
        metrics, counterfactual, old_exact_count, gates, symbol_breadth, concentration,
        len(trades), protection_count, tp_count, len(protected_2r), typical, reliable, tp_diagnosis,
    )


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main() -> None:
    args = parse_args()
    run_dir = args.run_dir.expanduser().resolve()
    output_dir = (args.output_dir or run_dir / "child_signal_analysis").expanduser().resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    manifest = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    trades = pd.read_csv(run_dir / "trades.csv")
    if trades.empty:
        raise ValueError("run has no trades")
    fee_rate = float(manifest["args"]["fee_rate"])
    metrics = pd.DataFrame(
        [
            sample_metrics(trades, "all", fee_rate=fee_rate, iterations=args.bootstrap_iterations, seed=args.seed),
            sample_metrics(trades[trades["sample"] == "fit"], "fit", fee_rate=fee_rate, iterations=args.bootstrap_iterations, seed=args.seed + 1),
            sample_metrics(trades[trades["sample"] == "holdout"], "holdout", fee_rate=fee_rate, iterations=args.bootstrap_iterations, seed=args.seed + 2),
        ]
    )
    counterfactual = counterfactual_table(trades, fee_rate=fee_rate, iterations=args.bootstrap_iterations, seed=args.seed + 10)
    symbol_returns = trades.groupby("symbol", sort=True)["return_pct"].agg(["count", "sum", "mean"]).reset_index()
    symbol_breadth = float((symbol_returns["mean"] >= 0).mean()) if len(symbol_returns) else 0.0
    positive = symbol_returns[symbol_returns["sum"] > 0]["sum"]
    concentration = float(positive.max() / positive.sum()) if len(positive) and positive.sum() > 0 else 1.0
    indexed = metrics.set_index("sample")
    gates = {
        "总样本至少 100 笔": int(indexed.loc["all", "trades"]) >= 100,
        "holdout 至少 30 笔": int(indexed.loc["holdout", "trades"]) >= 30,
        "fit 与 holdout 期望同为正": indexed.loc["fit", "expectancy"] > 0 and indexed.loc["holdout", "expectancy"] > 0,
        "holdout 周 bootstrap 95% 下界高于 0": indexed.loc["holdout", "expectancy_ci_low"] > 0,
        "双倍成本后总体仍为正期望": indexed.loc["all", "double_cost_expectancy"] > 0,
        "至少 50% 有效币种不亏": symbol_breadth > 0.5,
        "单一币种正盈利贡献不超过 25%": concentration <= 0.25,
    }

    old_exact_count: int | None = None
    if args.baseline_trades and args.baseline_trades.exists():
        baseline = pd.read_csv(args.baseline_trades)
        old_exact_count = int(
            (
                baseline["signal"].eq("long")
                & baseline["structure_text"].fillna("").eq("底分型确认")
            ).sum()
        )

    chart_map = render_charts(output_dir, trades, metrics, counterfactual, old_exact_count)
    metrics.to_csv(output_dir / "sample_metrics.csv", index=False)
    counterfactual.to_csv(output_dir / "counterfactual_rr.csv", index=False)
    symbol_returns.to_csv(output_dir / "symbol_metrics.csv", index=False)
    protection = trades[trades["exit_reason"] == "protection_reached"].sort_values("horizon_mfe_r", ascending=False).head(20)
    protection.to_csv(output_dir / "typical_winners.csv", index=False)
    analysis = {
        "reliable": all(gates.values()),
        "gates": gates,
        "old_exact_count": old_exact_count,
        "new_total_trades": len(trades),
        "symbol_breadth": symbol_breadth,
        "profit_concentration": concentration,
        "exit_reasons": trades["exit_reason"].value_counts().to_dict(),
        "bootstrap_iterations": args.bootstrap_iterations,
        "seed": args.seed,
    }
    (output_dir / "analysis_metrics.json").write_text(
        json.dumps(analysis, ensure_ascii=False, indent=2, default=json_default),
        encoding="utf-8",
    )
    source_notes = {
        "report_mode": "html",
        "audience": "product stakeholders",
        "source_run": str(run_dir),
        "source_manifest_sha256": sha256(run_dir / "manifest.json"),
        "source_trades_sha256": sha256(run_dir / "trades.csv"),
        "chart_map": chart_map,
        "method": "prespecified exact child signal; weekly block bootstrap; Wilson interval; fixed-entry path counterfactual",
        "omissions": {"cross_exchange": "not requested for this focused child-signal run", "production_change": "intentionally not performed"},
        "required_structure_map": {
            "title": "title",
            "executive_summary": "executive-summary",
            "key_findings": ["key-findings", "exit-mechanism", "target-diagnostics"],
            "recommended_next_steps": "recommended-next-steps",
            "further_questions": "further-questions",
            "caveats": "caveats-and-assumptions",
        },
    }
    (output_dir / "source_notes.json").write_text(
        json.dumps(source_notes, ensure_ascii=False, indent=2, default=json_default),
        encoding="utf-8",
    )
    report = build_report(output_dir, trades, metrics, counterfactual, old_exact_count, gates, symbol_breadth, concentration)
    (output_dir / "report.html").write_text(report, encoding="utf-8")
    artifact_names = [
        "report.html",
        "analysis_metrics.json",
        "source_notes.json",
        "sample_metrics.csv",
        "counterfactual_rr.csv",
        "symbol_metrics.csv",
        "typical_winners.csv",
        "sample_size.png",
        "exit_reasons.png",
        "target_reach.png",
        "counterfactual_rr.png",
        "winner_paths.png",
    ]
    hashes = {name: sha256(output_dir / name) for name in artifact_names}
    (output_dir / "artifact_hashes.json").write_text(json.dumps(hashes, indent=2), encoding="utf-8")
    print(output_dir / "report.html")


if __name__ == "__main__":
    main()
