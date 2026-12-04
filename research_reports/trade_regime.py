"""Trade-regime HTML and table presentation; no market-data dependencies."""

from __future__ import annotations

from html import escape
from pathlib import Path
from typing import Any

import pandas as pd


def pct(value: float | int | None, digits: int = 2) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value) * 100:.{digits}f}%"


def num(value: float | int | None, digits: int = 4) -> str:
    if value is None or pd.isna(value):
        return "—"
    return f"{float(value):.{digits}f}"


def format_stats_table(frame: pd.DataFrame) -> pd.DataFrame:
    table = frame.copy()
    for col in table.columns:
        if col.endswith("_rate") or col.endswith("_share") or col in {
            "avg_return_pct",
            "median_return_pct",
            "sum_return_pct",
            "fit_avg_return_pct",
            "holdout_avg_return_pct",
            "holdout_minus_fit_avg_return_pct",
            "mean_return_pct",
            "ci025_return_pct",
            "ci975_return_pct",
            "double_cost_proxy_mean_pct",
        }:
            table[col] = table[col].map(lambda value: pct(value))
        elif col.endswith("_mean") or col.endswith("_median") or col == "holdout_minus_fit_mean":
            table[col] = table[col].map(lambda value: pct(value) if pd.notna(value) and abs(float(value)) < 2 else num(value))
    return table


def df_html(frame: pd.DataFrame, max_rows: int = 20) -> str:
    if frame.empty:
        return "<p class='muted'>无数据。</p>"
    return format_stats_table(frame.head(max_rows)).to_html(index=False, escape=False, classes="data-table")


def render_html(
    summary: dict[str, Any],
    shift: pd.DataFrame,
    distribution: pd.DataFrame,
    group_stats: pd.DataFrame,
    candidate_check_frame: pd.DataFrame,
    symbols: pd.DataFrame,
    coverage: list[dict[str, Any]],
    run_id: str,
) -> str:
    overall = summary["overall"]
    fit = summary["fit"]
    holdout = summary["holdout"]
    promising_note = (
        "发现 fit 与 holdout 均为正期望的单维环境切片，但仍需重跑样本外验证。"
        if summary["promising_regime_count"]
        else "未发现同时满足 fit 与 holdout 正期望且样本数足够的单维宏观/个币环境切片。"
    )
    worst_symbols = symbols.head(12) if not symbols.empty else symbols
    best_symbols = symbols.sort_values(["avg_return_pct", "trades"], ascending=[False, False]).head(12) if not symbols.empty else symbols
    failed_coverage = pd.DataFrame([row for row in coverage if row.get("status") != "ok"]).head(20)

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <title>底分型 Long 环境归因报告 - {escape(run_id)}</title>
  <style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif; margin: 32px; color: #172033; }}
    h1, h2 {{ color: #101828; }}
    .card {{ background: #f8fafc; border: 1px solid #e5e7eb; border-radius: 12px; padding: 16px 18px; margin: 16px 0; }}
    .metric-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: 12px; }}
    .metric {{ background: white; border: 1px solid #e5e7eb; border-radius: 10px; padding: 12px; }}
    .metric .label {{ color: #667085; font-size: 13px; }}
    .metric .value {{ font-size: 22px; font-weight: 700; margin-top: 4px; }}
    table.data-table {{ border-collapse: collapse; width: 100%; font-size: 13px; margin: 10px 0 24px; }}
    table.data-table th, table.data-table td {{ border: 1px solid #e5e7eb; padding: 7px 8px; text-align: right; }}
    table.data-table th:first-child, table.data-table td:first-child,
    table.data-table th:nth-child(2), table.data-table td:nth-child(2) {{ text-align: left; }}
    table.data-table th {{ background: #eef2f7; }}
    .muted {{ color: #667085; }}
    .warn {{ color: #b42318; font-weight: 700; }}
    .ok {{ color: #067647; font-weight: 700; }}
  </style>
</head>
<body>
  <h1>底分型确认 Long：fit vs holdout 宏观与个币环境归因</h1>
  <p class="muted">Run: {escape(run_id)}。本报告只用于假设生成，不是上线规则，也没有修改生产配置。</p>

  <div class="card">
    <h2>结论先看</h2>
    <p><span class="warn">当前证据仍不支持上线。</span>{escape(promising_note)}</p>
    <p>这一步的价值在于定位“信号失效时的环境”，不是继续调参。下一轮如果要验证，应只选择 1-2 个宏观/个币过滤假设重新跑 universe backtest。</p>
  </div>

  <div class="metric-grid">
    <div class="metric"><div class="label">总交易</div><div class="value">{overall["trades"]}</div></div>
    <div class="metric"><div class="label">总体期望/笔</div><div class="value">{pct(overall["avg_return_pct"])}</div></div>
    <div class="metric"><div class="label">fit 期望/笔</div><div class="value">{pct(fit["avg_return_pct"])}</div></div>
    <div class="metric"><div class="label">holdout 期望/笔</div><div class="value">{pct(holdout["avg_return_pct"])}</div></div>
    <div class="metric"><div class="label">fit TP率</div><div class="value">{pct(fit["take_profit_rate"])}</div></div>
    <div class="metric"><div class="label">holdout TP率</div><div class="value">{pct(holdout["take_profit_rate"])}</div></div>
  </div>

  <h2>fit 与 holdout 的环境均值差异</h2>
  <p class="muted">环境值按交易入场时可见的最近一根已完成 BTC/市场/个币日线对齐；不使用未来日线。</p>
  {df_html(shift, 30)}

  <h2>环境桶分布变化</h2>
  {df_html(distribution.sort_values("holdout_minus_fit_share", ascending=False), 40)}

  <h2>单维宏观/个币环境切片表现</h2>
  <p class="muted">只看单维桶，最小样本数阈值为脚本参数；这是“假设生成表”，不能直接生成生产规则。</p>
  {df_html(group_stats, 40)}

  <h2>候选切片 bootstrap 压力检查</h2>
  <p class="muted">仅检查 fit 与 holdout 都为正期望且样本数足够的单维切片。double-cost proxy 使用额外 0.20% 成本压力近似。</p>
  {df_html(candidate_check_frame, 20)}

  <h2>亏损与盈利品种线索</h2>
  <h3>Bottom symbols</h3>
  {df_html(worst_symbols, 12)}
  <h3>Top symbols</h3>
  {df_html(best_symbols, 12)}

  <h2>市场广度数据覆盖</h2>
  <p>请求品种 {summary["coverage"]["symbols_requested"]} 个，成功 {summary["coverage"]["symbols_ok"]} 个，失败/无数据 {summary["coverage"]["symbols_failed"]} 个。</p>
  {df_html(failed_coverage, 20)}
</body>
</html>
"""


def write_html(
    path: Path,
    summary: dict[str, Any],
    shift: pd.DataFrame,
    distribution: pd.DataFrame,
    group_stats: pd.DataFrame,
    candidate_check_frame: pd.DataFrame,
    symbols: pd.DataFrame,
    coverage: list[dict[str, Any]],
    run_id: str,
) -> None:
    """Compatibility writer; HTML construction itself is pure."""
    path.write_text(
        render_html(summary, shift, distribution, group_stats, candidate_check_frame, symbols, coverage, run_id),
        encoding="utf-8",
    )
