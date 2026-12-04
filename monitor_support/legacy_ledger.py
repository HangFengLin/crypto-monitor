"""Read-only projection of archived OKX Demo positions; never modifies ledger files."""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .values import parse_float


def okx_demo_outcome(position: dict[str, Any]) -> str:
    if position.get("status") == "open":
        return "open"
    return_pct = parse_float(position.get("return_pct"))
    if return_pct is None:
        return "unknown"
    if return_pct > 0:
        return "win"
    if return_pct < 0:
        return "loss"
    return "breakeven"


def okx_demo_notional_usdt(position: dict[str, Any]) -> float | None:
    sizing = position.get("position_sizing")
    if isinstance(sizing, dict):
        notional = parse_float(sizing.get("notional_usdt"))
        if notional is not None:
            return notional
    entry_price = parse_float(position.get("entry_price"))
    size = parse_float(position.get("size"))
    if entry_price is None or size is None:
        return None
    ct_val = parse_float(sizing.get("ctVal")) if isinstance(sizing, dict) else None
    multiplier = ct_val if ct_val is not None else 1.0
    return abs(entry_price * size * multiplier)


def normalize_okx_demo_position(position: dict[str, Any]) -> dict[str, Any]:
    trade = dict(position)
    trade["mode"] = "okx_demo"
    trade["outcome"] = okx_demo_outcome(position)
    notional_usdt = okx_demo_notional_usdt(position)
    return_pct = parse_float(position.get("return_pct"))
    trade["notional_usdt"] = notional_usdt
    trade["pnl_usdt"] = notional_usdt * return_pct if notional_usdt is not None and return_pct is not None else None
    trade["pnl_usdt_estimated"] = trade["pnl_usdt"] is not None
    return trade


def calculate_okx_demo_stats(trades: list[dict[str, Any]]) -> dict[str, Any]:
    closed = [trade for trade in trades if trade.get("status") == "closed"]
    open_trades = [trade for trade in trades if trade.get("status") == "open"]
    returns = [parse_float(trade.get("return_pct")) or 0.0 for trade in closed]
    pnls = [parse_float(trade.get("pnl_usdt")) or 0.0 for trade in closed]
    wins = [trade for trade in closed if trade.get("outcome") == "win"]
    losses = [trade for trade in closed if trade.get("outcome") == "loss"]
    breakevens = [trade for trade in closed if trade.get("outcome") == "breakeven"]
    return {
        "total_trades": len(trades),
        "open_trades": len(open_trades),
        "closed_trades": len(closed),
        "wins": len(wins),
        "losses": len(losses),
        "breakevens": len(breakevens),
        "win_rate": len(wins) / len(closed) if closed else 0.0,
        "expectancy": sum(returns) / len(returns) if returns else 0.0,
        "total_return": sum(returns),
        "realized_pnl_usdt": sum(pnls),
    }


def read_okx_demo_ledger(candidates: Sequence[Path]) -> dict[str, Any]:
    """Use the first existing path; the configured path always comes first."""
    source = next((path for path in candidates if path.exists()), candidates[0])
    if not source.exists():
        return {
            "mode": "okx_demo",
            "source_exists": False,
            "source_updated_at": None,
            "trades": [],
            "stats": calculate_okx_demo_stats([]),
            "retention_note": "未找到 OKX Demo 历史账本；不会创建或清理数据",
        }
    try:
        data = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {
            "mode": "okx_demo",
            "source_exists": True,
            "source_updated_at": source.stat().st_mtime if source.exists() else None,
            "trades": [],
            "stats": calculate_okx_demo_stats([]),
            "error": "OKX Demo 历史账本读取失败",
            "retention_note": "保留原始账本；请先修复 JSON 文件后再展示",
        }
    positions = data.get("positions", []) if isinstance(data, dict) else []
    trades = [normalize_okx_demo_position(position) for position in positions if isinstance(position, dict)]
    trades.sort(key=lambda trade: parse_float(trade.get("closed_at")) or parse_float(trade.get("opened_at")) or 0.0, reverse=True)
    return {
        "mode": "okx_demo",
        "source_exists": True,
        "source_updated_at": source.stat().st_mtime,
        "trades": trades,
        "stats": calculate_okx_demo_stats(trades),
        "retention_note": "展示保留的 OKX Demo 历史开平仓记录；USDT 盈亏按记录名义本金估算，不代表账户净值",
    }
