#!/usr/bin/env python3
from __future__ import annotations

import argparse
import concurrent.futures
import dataclasses
import gzip
import hashlib
import html
import json
import math
import os
import platform
import sys
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from backtest_statistics import benjamini_hochberg, build_exploratory_group_tables, weekly_block_bootstrap_difference
from config import config_value, load_config
from data_client import fetch_coingecko_top_market_symbols, interval_ms, read_json_url
from historical_market_data import (
    enrich_microstructure,
    fetch_binance_funding_history,
    fetch_binance_oi_metrics,
    fetch_binance_um_klines,
    fetch_okx_funding_history,
    fetch_okx_klines_range,
    sha256_file,
    write_json,
)
from indicators import calculate_indicators
from position_manager import LEGACY_RATIO_V1, LINEAR_USDM_V1, RETURN_MODEL_CHOICES, calculate_return_pct
from project_signal_backtest import (
    SignalTrade,
    add_higher_timeframe_context,
    calculate_metrics,
    execution_metadata,
    run_backtest,
)
from strategy import DEFAULT_CONFIG, HIGHER_TREND_INTERVAL, ProjectSignalEngine, StrategyConfig
from strategy_universe import STABLE_BASE_ASSETS
from validation_account import (
    COVERAGE_SEMANTICS,
    account_evidence_valid,
    freeze_coverage,
    load_contract,
    load_funding,
    run_account_window,
)
from validation_preflight import (
    atomic_write_csv,
    count_not_yet_listed,
    run_coverage_preflight,
    write_run_progress,
)
from validation_resume import (
    ResumeRejected,
    RunDirectoryLock,
    build_run_identity,
    compare_identities,
    emit_resume_rejection,
    funding_digest_from_contract_path,
    load_seed_state_from_csvs,
    normalize_completed_units,
    prepare_resume_directory,
    preflight_reusable,
    summarize_completed_folds,
    unit_key,
    verified_skip_units,
)

BINANCE_FUTURES_EXCHANGE_INFO = "https://fapi.binance.com/fapi/v1/exchangeInfo"
BINANCE_FUTURES_TICKERS = "https://fapi.binance.com/fapi/v1/ticker/24hr"
DEFAULT_SEED = 20260620
PREPARED_CACHE_VERSION = 2
SCORING_COVERAGE_COLUMNS = [
    "exchange",
    "symbol",
    "fold",
    "scoring_start",
    "scoring_end",
    "scoring_expected_bars",
    "scoring_bars",
    "scoring_missing_bars",
    "coverage_semantics",
    "skip_reason",
]
COVERAGE_SEMANTICS_AUTHORITY = (
    "owner planner item20 e319; design sha256 "
    "7dd18d248ae9d1e727f7c901196ba9959d509151685446fa8425d43324374c22"
)
COVERAGE_SEMANTICS_NOTE = (
    "每品种从 max(score_start,first_bar) 起评分；上市后缺口仍拒绝；"
    "全局 data_coverage 列含上市前诊断，非本闸门；这不是 20260621 旧报告的语义"
)
CANDIDATE_FAMILY_FIELDS = {
    "confirmation": {"confirmation_mode"},
    "divergence": {"min_divergence_strength"},
    "rsi": {"buy_rsi_threshold", "sell_rsi_threshold"},
    "adx": {"adx_long_max", "adx_short_max"},
    "microstructure": {"microstructure_enabled", "require_microstructure"},
    "volume_sequence": {"volume_sequence_enabled"},
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="抗过拟合策略验证：时间样本外、有限候选、多品种与跨交易所复核")
    parser.add_argument("--interval", default="15m")
    parser.add_argument("--start", default=None, help="UTC起始日，默认最近完整UTC日往前两年")
    parser.add_argument("--end", default=None, help="UTC结束日（开区间），默认今天00:00 UTC")
    parser.add_argument("--top-n", type=int, default=100)
    parser.add_argument("--okx-top-n", type=int, default=20)
    parser.add_argument("--min-quote-volume", type=float, default=None)
    parser.add_argument("--reward-risk", type=float, default=2.0)
    parser.add_argument("--max-hold-bars", type=int, default=96)
    parser.add_argument("--fee-rate", type=float, default=0.001)
    parser.add_argument("--return-model", choices=RETURN_MODEL_CHOICES, default=LINEAR_USDM_V1)
    parser.add_argument("--holding-limit-convention", choices=["entry_bar_is_first", "legacy_inclusive_end"],
                        default="entry_bar_is_first")
    parser.add_argument("--min-group-trades", type=int, default=30)
    parser.add_argument("--bootstrap-iterations", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="bootstrap固定随机种子")
    parser.add_argument("--data-workers", type=int, default=4, help="历史数据并发准备进程/线程，默认4")
    parser.add_argument("--data-executor", choices=["process", "thread"], default="process", help="历史数据并发方式，默认多进程")
    parser.add_argument("--evaluation-workers", type=int, default=max(1, min(8, os.cpu_count() or 4)), help="候选回放并发进程，默认最多8")
    parser.add_argument("--cache-dir", default="runtime/backtest-data")
    parser.add_argument("--reports-dir", default="reports")
    parser.add_argument("--universe-snapshot", default=None, help="复用既有universe_snapshot.json")
    parser.add_argument("--candidate-overrides", default=None, help="额外候选YAML；只允许strategy字段")
    parser.add_argument("--account-contract", default=None, help="显式冻结研究账户/成本及按交易所资金费源SHA合同；缺失时仅诊断不可晋级")
    parser.add_argument("--skip-okx", action="store_true")
    parser.add_argument("--smoke", action="store_true", help="仅运行BTC最近7天网络/产物冒烟验证")
    parser.add_argument(
        "--experiment-registry-id",
        default=None,
        help="P1 experiment registry id from the unified runner; bare calls omit this and set registry_missing",
    )
    parser.add_argument(
        "--resume-dir",
        default=None,
        help=(
            "刀3：在同一未完成报告目录内按 completed_units 断点续跑（禁止另开新 stamp）。"
            "与 resume_strategy_validation.py（整包重放到新目录）不同；"
            "旧刀2-only progress（无 completed_units）硬拒。"
        ),
    )
    return parser.parse_args()


def apply_registry_manifest_fields(manifest: dict[str, Any], *, experiment_registry_id: str | None) -> dict[str, Any]:
    """Whitelist-only registry fields on the validation manifest (P1 B1).

    With an id: write ``experiment_registry_id``. Without: write ``registry_missing=true``.
    Never touches coverage / gate / candidate result fields.
    """
    if experiment_registry_id:
        manifest["experiment_registry_id"] = experiment_registry_id
        manifest.pop("registry_missing", None)
    else:
        manifest["registry_missing"] = True
        manifest.pop("experiment_registry_id", None)
    return manifest


def allows_authoritative_candidate_path(*, experiment_registry_id: str | None, smoke: bool) -> bool:
    """Bare (unregistered) or smoke runs must not write an authoritative candidate YAML."""
    if smoke:
        return False
    return bool(experiment_registry_id)


def registry_degraded_summary_text() -> str:
    """Summary text for unregistered bare calls: not a formal conclusion / promotion pass."""
    return (
        "本跑未登记 experiment_registry_id（registry_missing=true）；"
        "结果仅作诊断，不具备正式结论资格，亦不可作为晋级依据。"
    )


def is_registry_degraded_manifest(manifest: dict[str, Any]) -> bool:
    """True when the run is an unregistered bare call (B1 informal path)."""
    return manifest.get("registry_missing") is True


def registry_degraded_decision_label() -> str:
    return "非正式诊断"


def registry_degraded_findings_heading() -> str:
    return "门槛诊断命中（非正式；未写研究候选文件）"


def registry_degraded_next_steps_text() -> str:
    return "须经统一 runner 登记后重跑，方可作为正式结论；当前产物仅作诊断。"


def validation_execution_metadata(args: argparse.Namespace) -> dict[str, Any]:
    """Pin the diagnostic accounting without claiming portfolio execution."""
    convention = getattr(args, "holding_limit_convention", "entry_bar_is_first")
    if convention not in {"entry_bar_is_first", "legacy_inclusive_end"}:
        raise ValueError("unsupported holding-limit convention")
    account_contract = load_contract(args) if getattr(args, "account_contract", None) else None
    metadata = execution_metadata(
        getattr(args, "return_model", LINEAR_USDM_V1),
        getattr(args, "max_hold_bars", 96),
        convention == "legacy_inclusive_end",
    )
    if account_contract is not None:
        contract, sha, _directory = account_contract
        return {**metadata, "execution_scope": "synchronized_linear_perpetual_account_v1",
                "equity_boundary": "shared_cash_plus_bar_close_open_position_mtm",
                "timestamp_boundary": "signal_close_known_at_then_next_actual_open",
                "fill_boundary": "shared_portfolio_actual_notional_and_explicit_slippage",
                "stop_mode": "structure_atr", "funding_included": True,
                "independent_slippage_included": True,
                "cost_pressure_boundary": "shared_account_replay_double_notional_fee_and_slippage",
                "account_contract_sha256": sha, "account_execution": contract["execution"],
                "mark_frequency": "bar_close"}
    return {**metadata, "execution_scope": "multi_symbol_signal_validation",
            "stop_mode": "structure_atr",
            "cost_pressure_boundary": "fixed_full_exit_trades_extra_notional_fees_only"}


def utc_timestamp(value: Any) -> pd.Timestamp:
    timestamp = pd.Timestamp(value)
    return timestamp.tz_localize("UTC") if timestamp.tzinfo is None else timestamp.tz_convert("UTC")


def default_window(args: argparse.Namespace) -> tuple[pd.Timestamp, pd.Timestamp]:
    end = utc_timestamp(args.end) if args.end else pd.Timestamp(datetime.now(timezone.utc).date(), tz="UTC")
    if args.smoke:
        return end - pd.Timedelta(days=7), end
    start = utc_timestamp(args.start) if args.start else end - pd.DateOffset(years=2)
    return start, end


def strategy_hash(config: StrategyConfig) -> str:
    payload = json.dumps(dataclasses.asdict(config), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def config_with_overrides(overrides: dict[str, Any]) -> StrategyConfig:
    allowed = {field.name for field in dataclasses.fields(StrategyConfig)}
    unknown = sorted(set(overrides) - allowed)
    if unknown:
        raise ValueError(f"unknown StrategyConfig overrides: {', '.join(unknown)}")
    return dataclasses.replace(DEFAULT_CONFIG, **overrides)


def builtin_candidates() -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = [{"name": "baseline", "family": "baseline", "overrides": {}}]
    candidates.extend(
        {"name": f"confirmation_{mode}", "family": "confirmation", "overrides": {"confirmation_mode": mode}}
        for mode in ["either", "both", "ma_only", "macd_only"]
        if mode != DEFAULT_CONFIG.confirmation_mode
    )
    candidates.extend(
        {"name": f"divergence_{value:.2f}", "family": "divergence", "overrides": {"min_divergence_strength": value}}
        for value in [0.15, 0.20, 0.25]
        if not math.isclose(value, DEFAULT_CONFIG.min_divergence_strength)
    )
    candidates.extend(
        {
            "name": f"rsi_{buy}_{sell}",
            "family": "rsi",
            "overrides": {"buy_rsi_threshold": buy, "sell_rsi_threshold": sell},
        }
        for buy, sell in [(35, 65), (40, 60), (45, 55)]
        if (buy, sell) != (DEFAULT_CONFIG.buy_rsi_threshold, DEFAULT_CONFIG.sell_rsi_threshold)
    )
    candidates.extend(
        {
            "name": f"adx_{long_value}_{short_value}",
            "family": "adx",
            "overrides": {"adx_long_max": long_value, "adx_short_max": short_value},
        }
        for long_value, short_value in [(24, 28), (28, 32), (32, 36)]
        if (long_value, short_value) != (DEFAULT_CONFIG.adx_long_max, DEFAULT_CONFIG.adx_short_max)
    )
    candidates.extend(
        [
            {"name": "microstructure_disabled", "family": "microstructure", "overrides": {"microstructure_enabled": False, "require_microstructure": False}},
            {"name": "microstructure_required", "family": "microstructure", "overrides": {"microstructure_enabled": True, "require_microstructure": True}},
        ]
    )
    return candidates


def load_candidates(path: str | None) -> list[dict[str, Any]]:
    candidates = builtin_candidates()
    if path:
        payload = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
        if not isinstance(payload, dict):
            raise ValueError("candidate override YAML must be a mapping")
        if set(payload) == {"strategy"}:
            extra = [{"name": f"external_{Path(path).stem}", "strategy": payload["strategy"]}]
        elif set(payload) == {"candidates"} and isinstance(payload["candidates"], list):
            extra = payload["candidates"]
        else:
            raise ValueError("candidate override YAML allows only 'strategy' or 'candidates'")
        for item in extra:
            if not isinstance(item, dict) or not isinstance(item.get("strategy"), dict) or not item.get("name"):
                raise ValueError("candidate entries require name and strategy mapping")
            overrides = dict(item["strategy"])
            config_with_overrides(overrides)
            matching_families = [family for family, fields in CANDIDATE_FAMILY_FIELDS.items() if set(overrides) <= fields]
            if len(matching_families) != 1:
                raise ValueError("each candidate must change fields from exactly one approved parameter family")
            candidates.append({"name": str(item["name"]), "family": matching_families[0], "overrides": overrides})
    names = [candidate["name"] for candidate in candidates]
    if len(names) != len(set(names)):
        raise ValueError("candidate names must be unique")
    return candidates


def collect_oi_signal_dates(bars: list[dict[str, Any]]) -> list[Any]:
    """Collect potential decision dates without making OI itself a prerequisite."""
    # Only the microstructure-required candidate consumes OI as an entry gate,
    # and candidates never combine families. Therefore baseline confirmation
    # events are the complete decision-relevant OI date set.
    probe_config = dataclasses.replace(DEFAULT_CONFIG, require_microstructure=False)
    signal_times: set[Any] = set()
    engine = ProjectSignalEngine(probe_config)
    ready: list[dict[str, Any]] = []
    seen: set[tuple[str, Any]] = set()
    for bar in bars:
        if bar.get("macd") is None:
            continue
        ready.append(bar)
        signal = engine.detect(ready[-250:])
        if signal.get("signal") not in {"long", "short"}:
            continue
        key = (str(signal["signal"]), signal.get("divergence_time"))
        if key in seen:
            continue
        seen.add(key)
        close_time = bar.get("close_time")
        signal_times.add(pd.to_datetime(int(close_time), unit="ms", utc=True) if close_time is not None else utc_timestamp(bar["time"]))
    return sorted(signal_times, key=utc_timestamp)


def fetch_binance_futures_market() -> tuple[set[str], dict[str, dict[str, Any]]]:
    exchange_info = read_json_url(BINANCE_FUTURES_EXCHANGE_INFO)
    tradable = {
        str(item.get("symbol", "")).upper()
        for item in exchange_info.get("symbols", [])
        if item.get("status") == "TRADING" and item.get("contractType") == "PERPETUAL" and item.get("quoteAsset") == "USDT"
    }
    tickers_payload = read_json_url(BINANCE_FUTURES_TICKERS)
    tickers = {str(item.get("symbol", "")).upper(): item for item in tickers_payload if isinstance(item, dict)}
    return tradable, tickers


def build_universe_snapshot(top_n: int, min_quote_volume: float, okx_top_n: int) -> dict[str, Any]:
    from data_client import fetch_okx_tickers, fetch_okx_trade_symbols

    coins = fetch_coingecko_top_market_symbols(top_n)
    binance_symbols, binance_tickers = fetch_binance_futures_market()
    okx_symbols = fetch_okx_trade_symbols("USDT", "SWAP")
    okx_tickers = fetch_okx_tickers("SWAP")
    included: list[dict[str, Any]] = []
    excluded: list[dict[str, Any]] = []
    for coin in coins:
        base = str(coin.get("symbol", "")).upper()
        symbol = f"{base}USDT"
        reason = None
        ticker = binance_tickers.get(symbol, {})
        quote_volume = float(ticker.get("quoteVolume") or 0.0)
        if not base or base in STABLE_BASE_ASSETS:
            reason = "stable_or_invalid"
        elif symbol not in binance_symbols:
            reason = "no_binance_um_perpetual"
        elif quote_volume < min_quote_volume:
            reason = "below_liquidity_floor"
        item = {
            "symbol": symbol,
            "base_asset": base,
            "name": coin.get("name"),
            "market_cap_rank": coin.get("market_cap_rank"),
            "binance_quote_volume": quote_volume,
            "okx_inst_id": okx_symbols.get(symbol),
            "okx_quote_volume": (okx_tickers.get(symbol) or {}).get("quote_volume"),
        }
        if reason:
            item["reason"] = reason
            excluded.append(item)
        else:
            included.append(item)
    okx = [item for item in included if item.get("okx_inst_id")][:okx_top_n]
    return {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "top_n_requested": top_n,
        "min_quote_volume": min_quote_volume,
        "binance": included,
        "okx": okx,
        "excluded": excluded,
        "bias_note": "固定当前市值与可交易快照用于评估当前可部署池；历史结果存在幸存者与上市时间偏差。",
    }


def load_or_build_snapshot(args: argparse.Namespace, output_dir: Path, min_quote_volume: float) -> dict[str, Any]:
    if args.universe_snapshot:
        snapshot = json.loads(Path(args.universe_snapshot).read_text(encoding="utf-8"))
    elif args.smoke:
        snapshot = {
            "created_at": datetime.now(timezone.utc).isoformat(),
            "top_n_requested": 1,
            "min_quote_volume": 0,
            "binance": [{"symbol": "BTCUSDT", "market_cap_rank": 1, "name": "Bitcoin"}],
            "okx": [{"symbol": "BTCUSDT", "market_cap_rank": 1, "name": "Bitcoin", "okx_inst_id": "BTC-USDT-SWAP"}],
            "excluded": [],
            "bias_note": "network smoke only",
        }
    else:
        snapshot = build_universe_snapshot(args.top_n, min_quote_volume, args.okx_top_n)
    write_json(output_dir / "universe_snapshot.json", snapshot)
    return snapshot


def failed_coverage_row(
    symbol: str,
    exchange: str,
    interval: str,
    fetch_start: pd.Timestamp,
    end: pd.Timestamp,
    error: BaseException,
) -> dict[str, Any]:
    expected = max(0, math.ceil((end - fetch_start) / pd.Timedelta(milliseconds=interval_ms(interval))))
    return {
        "symbol": symbol,
        "exchange": exchange,
        "error": f"{type(error).__name__}: {error}",
        "bars": 0,
        "expected_bars": expected,
        "missing_bars": expected,
        "kline_coverage": 0.0,
        "funding_coverage": 0.0,
        "oi_coverage": 0.0,
        "funding_rows": 0,
        "oi_rows": 0,
    }


def prepare_symbol_bars(
    exchange: str,
    symbol: str,
    interval: str,
    fetch_start: pd.Timestamp,
    end: pd.Timestamp,
    cache_dir: Path,
    *,
    include_oi: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    prepared_path = prepared_cache_path(exchange, symbol, interval, fetch_start, end, cache_dir, include_oi)
    cached_prepared = load_prepared_cache(prepared_path)
    if cached_prepared is not None:
        return cached_prepared
    if exchange == "binance":
        raw = fetch_binance_um_klines(symbol, interval, fetch_start, end, cache_dir)
        higher_raw = fetch_binance_um_klines(symbol, HIGHER_TREND_INTERVAL, fetch_start - pd.Timedelta(days=50), end, cache_dir)
        funding = fetch_binance_funding_history(symbol, fetch_start, end, cache_dir)
    else:
        raw = fetch_okx_klines_range(symbol, interval, fetch_start, end, cache_dir=cache_dir)
        higher_raw = fetch_okx_klines_range(symbol, HIGHER_TREND_INTERVAL, fetch_start - pd.Timedelta(days=50), end, cache_dir=cache_dir)
        funding = fetch_okx_funding_history(symbol, fetch_start, end, cache_dir=cache_dir)
    if not raw:
        return [], {"symbol": symbol, "exchange": exchange, "error": "no_klines"}
    bars = add_higher_timeframe_context(calculate_indicators(raw), calculate_indicators(higher_raw))

    # Optional microstructure never changes entry eligibility. Use that pass to
    # identify the small set of dates for which archived OI is decision-relevant.
    signal_dates = collect_oi_signal_dates(bars)
    oi_rows = fetch_binance_oi_metrics(symbol, signal_dates, cache_dir) if include_oi and signal_dates else []
    enriched, coverage = enrich_microstructure(bars, funding, oi_rows, interval)
    coverage.update(
        {
            "symbol": symbol,
            "exchange": exchange,
            "first_bar": str(enriched[0]["time"]),
            "last_bar": str(enriched[-1]["time"]),
            "probe_signals": len(signal_dates),
            "oi_proxy": "binance_vision_um_metrics" if exchange == "okx" else "native_binance_um_metrics",
            "expected_bars": max(0, math.ceil((end - fetch_start) / pd.Timedelta(milliseconds=interval_ms(interval)))),
        }
    )
    coverage["missing_bars"] = max(0, int(coverage["expected_bars"]) - len(enriched))
    coverage["kline_coverage"] = len(enriched) / coverage["expected_bars"] if coverage["expected_bars"] else 0.0
    write_prepared_cache(prepared_path, enriched, coverage)
    return enriched, coverage


def prepared_cache_path(
    exchange: str,
    symbol: str,
    interval: str,
    fetch_start: pd.Timestamp,
    end: pd.Timestamp,
    cache_dir: Path,
    include_oi: bool,
) -> Path:
    key = f"{int(fetch_start.timestamp() * 1000)}_{int(end.timestamp() * 1000)}_{strategy_hash(DEFAULT_CONFIG)[:12]}_oi{int(include_oi)}_v{PREPARED_CACHE_VERSION}.json.gz"
    return cache_dir / "prepared" / exchange / symbol.upper() / interval / key


def load_prepared_cache(path: Path) -> tuple[list[dict[str, Any]], dict[str, Any]] | None:
    if not path.exists():
        return None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            payload = json.load(handle)
        bars = list(payload["bars"])
        for bar in bars:
            bar["time"] = pd.Timestamp(bar["time"])
        return bars, dict(payload["coverage"])
    except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
        path.unlink(missing_ok=True)
        return None


def write_prepared_cache(path: Path, bars: list[dict[str, Any]], coverage: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    with gzip.open(temporary, "wt", encoding="utf-8", compresslevel=5) as handle:
        json.dump({"bars": bars, "coverage": coverage}, handle, ensure_ascii=False, default=str, separators=(",", ":"))
    temporary.replace(path)


def prepare_snapshot_item(payload: tuple[str, dict[str, Any], str, pd.Timestamp, pd.Timestamp, Path]) -> tuple[str, list[dict[str, Any]], dict[str, Any]]:
    """Process/thread worker for one immutable snapshot item."""
    exchange, item, interval, fetch_start, end, cache_dir = payload
    symbol = str(item["symbol"])
    print(f"准备 {exchange.title()} {symbol} 历史数据", flush=True)
    try:
        bars, coverage = prepare_symbol_bars(exchange, symbol, interval, fetch_start, end, cache_dir)
    except Exception as exc:
        bars, coverage = [], failed_coverage_row(symbol, exchange, interval, fetch_start, end, exc)
    return symbol, bars, coverage


def prepare_snapshot_datasets(
    exchange: str,
    items: list[dict[str, Any]],
    args: argparse.Namespace,
    fetch_start: pd.Timestamp,
    end: pd.Timestamp,
    cache_dir: Path,
) -> tuple[dict[str, list[dict[str, Any]]], list[dict[str, Any]]]:
    """Prepare independent symbols concurrently while preserving snapshot order."""
    workers = max(1, int(getattr(args, "data_workers", 4)))
    # OKX public historical endpoints rate-limit concurrent pagination very
    # aggressively. Serial preparation is slower per batch but deterministic
    # and avoids silently reducing a requested top-20 robustness sample.
    if exchange == "okx":
        workers = 1

    payloads = [(exchange, item, args.interval, fetch_start, end, cache_dir) for item in items]
    if workers == 1 or len(items) <= 1:
        results = [prepare_snapshot_item(payload) for payload in payloads]
    else:
        executor_class = concurrent.futures.ProcessPoolExecutor if getattr(args, "data_executor", "process") == "process" else concurrent.futures.ThreadPoolExecutor
        with executor_class(max_workers=min(workers, len(items))) as executor:
            results = list(executor.map(prepare_snapshot_item, payloads))
    datasets: dict[str, list[dict[str, Any]]] = {}
    coverage_rows: list[dict[str, Any]] = []
    for symbol, bars, coverage in results:
        coverage_rows.append(coverage)
        if bars:
            datasets[symbol] = bars
    return datasets, coverage_rows


def walk_forward_windows(start: pd.Timestamp, end: pd.Timestamp, embargo_bars: int, interval: str) -> tuple[list[dict[str, pd.Timestamp]], pd.Timestamp]:
    interval_delta = pd.Timedelta(milliseconds=interval_ms(interval))
    raw_test_start = start + (end - start) * 0.80
    elapsed_intervals = math.ceil((raw_test_start - start) / interval_delta)
    test_start = start + elapsed_intervals * interval_delta
    embargo = pd.Timedelta(milliseconds=embargo_bars * interval_ms(interval))
    windows: list[dict[str, pd.Timestamp]] = []
    cursor = start
    fold_index = 1
    while True:
        train_end = cursor + pd.Timedelta(days=240)
        validation_start = train_end + embargo
        validation_end = validation_start + pd.Timedelta(days=60)
        if validation_end > test_start:
            break
        windows.append(
            {
                "fold": f"fold_{fold_index}",
                "train_start": cursor,
                "train_end": train_end,
                "validation_start": validation_start,
                "validation_end": validation_end,
            }
        )
        cursor += pd.Timedelta(days=60)
        fold_index += 1
    return windows, test_start + embargo


def trade_equity(trades: Iterable[SignalTrade]) -> pd.Series:
    ordered = sorted(trades, key=lambda trade: pd.Timestamp(trade.exit_time))
    equity = 1.0
    values = [equity]
    index = [pd.Timestamp("1970-01-01", tz="UTC")]
    for trade in ordered:
        equity *= 1.0 + trade.return_pct
        values.append(equity)
        timestamp = utc_timestamp(trade.exit_time)
        index.append(timestamp)
    return pd.Series(values, index=index, name="Equity")


def run_window(
    datasets: dict[str, list[dict[str, Any]]],
    config: StrategyConfig,
    score_start: pd.Timestamp,
    score_end: pd.Timestamp,
    args: argparse.Namespace,
    *,
    fee_rate: float | None = None,
    executor: concurrent.futures.Executor | None = None,
    exchange: str = "binance",
    fee_multiplier: int = 1,
    slippage_multiplier: int = 1,
    scoring_rows: list[dict[str, Any]] | None = None,
) -> tuple[list[SignalTrade], pd.DataFrame, dict[str, Any]]:
    if getattr(args, "account_contract", None):
        if fee_rate is not None:
            raise ValueError("account costs must use explicit frozen multipliers")
        return run_account_window(datasets, config, score_start, score_end, args,
                                  exchange=exchange, fee_multiplier=fee_multiplier,
                                  slippage_multiplier=slippage_multiplier, scoring_rows=scoring_rows)
    metadata = validation_execution_metadata(args)
    interval_delta = pd.Timedelta(milliseconds=interval_ms(args.interval))
    warmup = 250 * interval_delta
    # Reserve a full holding horizon at the right edge. This prevents the last
    # bar of a fold from turning an unresolved position into an artificial
    # profitable/loss-making timeout.
    entry_end = score_end - args.max_hold_bars * interval_delta
    tasks: list[tuple[Any, ...]] = []
    for symbol, bars in datasets.items():
        sliced = [bar for bar in bars if score_start - warmup <= utc_timestamp(bar["time"]) < score_end]
        if not sliced:
            continue
        tasks.append(
            (
                symbol,
                sliced,
                config,
                score_start,
                score_end,
                entry_end,
                args.reward_risk,
                args.max_hold_bars,
                fee_rate if fee_rate is not None else args.fee_rate,
                metadata["return_model"],
                metadata["holding_limit_convention"] == "legacy_inclusive_end",
            )
        )
    if executor is not None:
        results = list(executor.map(score_symbol_window, tasks))
    elif int(getattr(args, "evaluation_workers", 1)) > 1 and len(tasks) > 1:
        with concurrent.futures.ProcessPoolExecutor(max_workers=min(int(args.evaluation_workers), len(tasks))) as local_executor:
            results = list(local_executor.map(score_symbol_window, tasks))
    else:
        results = [score_symbol_window(task) for task in tasks]
    all_trades: list[SignalTrade] = []
    symbol_rows: list[dict[str, Any]] = []
    for symbol, retained, symbol_metrics in results:
        all_trades.extend(retained)
        symbol_rows.append({"symbol": symbol, **symbol_metrics})
    metrics = calculate_metrics(
        all_trades,
        trade_equity(all_trades),
        bootstrap_iterations=args.bootstrap_iterations,
        bootstrap_seed=getattr(args, "seed", DEFAULT_SEED),
    )
    metrics.update(account_verified=False, account_scope="trade_sequence_diagnostic_only",
                   account_blocker="MISSING_EXPLICIT_ACCOUNT_CONTRACT")
    return all_trades, pd.DataFrame(symbol_rows), metrics


def score_symbol_window(task: tuple[Any, ...]) -> tuple[str, list[SignalTrade], dict[str, float]]:
    """Process-safe scoring unit for one symbol and one fixed time window."""
    (symbol, sliced, config, score_start, score_end, entry_end, reward_risk,
     max_hold_bars, fee_rate, return_model, legacy_holding_limit) = task
    trades, _curve = run_backtest(
        sliced,
        reward_risk,
        max_hold_bars,
        fee_rate,
        strategy_config=config,
        entry_start_time=score_start,
        entry_end_time=entry_end,
        return_model=return_model,
        legacy_holding_limit=legacy_holding_limit,
    )
    retained = [trade for trade in trades if score_start <= utc_timestamp(trade.entry_time) and utc_timestamp(trade.exit_time) < score_end]
    for trade in retained:
        trade.symbol = symbol
    metrics = calculate_metrics(retained, trade_equity(retained), bootstrap_iterations=0)
    return symbol, retained, metrics


def trade_records(trades: Iterable[SignalTrade], **extra: Any) -> list[dict[str, Any]]:
    rows = []
    for trade in trades:
        row = dataclasses.asdict(trade)
        row["symbol"] = getattr(trade, "symbol", "")
        row.update(extra)
        rows.append(row)
    return rows


def _normalize_scoring_row(row: dict[str, Any], fold: str) -> dict[str, Any]:
    item = {**row, "fold": fold}
    item.setdefault("skip_reason", "")
    if item.get("skip_reason") is None:
        item["skip_reason"] = ""
    return item


def evaluate_validation_candidates(
    datasets: dict[str, list[dict[str, Any]]],
    candidates: list[dict[str, Any]],
    windows: list[dict[str, pd.Timestamp]],
    args: argparse.Namespace,
    *,
    output_dir: Path | None = None,
    progress_started_at: float | None = None,
    skip_units: set[tuple[str, str]] | None = None,
    seed_metric_rows: list[dict[str, Any]] | None = None,
    seed_trades_by_candidate: dict[str, list[dict[str, Any]]] | None = None,
    seed_symbols_by_candidate: dict[str, list[pd.DataFrame]] | None = None,
    seed_scoring_rows: list[dict[str, Any]] | None = None,
    progress_identity: dict[str, Any] | None = None,
    initial_completed_units: list[dict[str, str]] | None = None,
) -> tuple[pd.DataFrame, dict[str, list[dict[str, Any]]], dict[str, pd.DataFrame], list[dict[str, Any]]]:
    skip = set(skip_units or ())
    metric_rows: list[dict[str, Any]] = list(seed_metric_rows or [])
    trades_by_candidate: dict[str, list[dict[str, Any]]] = {
        candidate["name"]: list((seed_trades_by_candidate or {}).get(candidate["name"], []))
        for candidate in candidates
    }
    symbols_by_candidate: dict[str, list[pd.DataFrame]] = {
        candidate["name"]: list((seed_symbols_by_candidate or {}).get(candidate["name"], []))
        for candidate in candidates
    }
    scoring_by_fold: dict[tuple[str, str, str], dict[str, Any]] = {}
    for row in seed_scoring_rows or []:
        item = _normalize_scoring_row(row, str(row.get("fold", "")))
        scoring_by_fold[(str(item["exchange"]), str(item["symbol"]), str(item["fold"]))] = item
    completed_units = normalize_completed_units(initial_completed_units)
    completed_unit_keys = {unit_key(item["candidate"], item["fold"]) for item in completed_units}
    fold_names = [str(window["fold"]) for window in windows]
    candidate_names = [candidate["name"] for candidate in candidates]
    completed_folds = summarize_completed_folds(
        completed_units, candidate_names=candidate_names, fold_names=fold_names
    )
    started_at = progress_started_at if progress_started_at is not None else time.time()
    worker_count = max(1, int(getattr(args, "evaluation_workers", 1)))
    executor_context: Any = (
        concurrent.futures.ProcessPoolExecutor(max_workers=worker_count)
        if worker_count > 1 and len(datasets) > 1
        else None
    )
    try:
        for window in windows:
            for candidate_index, candidate in enumerate(candidates):
                fold_name = str(window["fold"])
                key = unit_key(candidate["name"], fold_name)
                if key in skip:
                    # Verified skip: keep seeded CSV rows; do not re-evaluate.
                    if key not in completed_unit_keys:
                        completed_units.append({"candidate": candidate["name"], "fold": fold_name})
                        completed_unit_keys.add(key)
                    completed_folds = summarize_completed_folds(
                        completed_units, candidate_names=candidate_names, fold_names=fold_names
                    )
                    continue
                config = config_with_overrides(candidate["overrides"])
                collected: list[dict[str, Any]] = []
                trades, symbol_metrics, metrics = run_window(
                    datasets,
                    config,
                    window["validation_start"],
                    window["validation_end"],
                    args,
                    executor=executor_context,
                    scoring_rows=collected,
                )
                for row in collected:
                    scoring_key = (str(row["exchange"]), str(row["symbol"]), fold_name)
                    item = _normalize_scoring_row(row, fold_name)
                    frozen = scoring_by_fold.get(scoring_key)
                    if frozen is not None and frozen != item:
                        raise ValueError(f"inconsistent per-symbol scoring coverage across candidates: {scoring_key}")
                    scoring_by_fold[scoring_key] = item
                metric_row = {
                    "candidate": candidate["name"],
                    "family": candidate["family"],
                    "fold": window["fold"],
                    "phase": "validation",
                    "train_start": window["train_start"],
                    "train_end": window["train_end"],
                    "validation_start": window["validation_start"],
                    "validation_end": window["validation_end"],
                    **metrics,
                }
                # Incremental artifacts must never carry promotion booleans.
                for banned in ("passed", "promote", "validation_gate", "promotion_authority"):
                    metric_row.pop(banned, None)
                # Replace any stale row for this unit (fake-complete redo).
                metric_rows = [
                    row
                    for row in metric_rows
                    if unit_key(str(row.get("candidate", "")), str(row.get("fold", ""))) != key
                ]
                metric_rows.append(metric_row)
                unit_trades = trade_records(
                    trades, candidate=candidate["name"], fold=window["fold"], phase="validation"
                )
                trades_by_candidate[candidate["name"]] = [
                    row
                    for row in trades_by_candidate[candidate["name"]]
                    if str(row.get("fold", "")) != fold_name
                ]
                trades_by_candidate[candidate["name"]].extend(unit_trades)
                if not symbol_metrics.empty:
                    symbol_metrics = symbol_metrics.assign(candidate=candidate["name"], fold=window["fold"])
                    symbols_by_candidate[candidate["name"]] = [
                        frame
                        for frame in symbols_by_candidate[candidate["name"]]
                        if "fold" not in frame.columns or str(frame["fold"].iloc[0]) != fold_name
                    ]
                    symbols_by_candidate[candidate["name"]].append(symbol_metrics)
                if key not in completed_unit_keys:
                    completed_units.append({"candidate": candidate["name"], "fold": fold_name})
                    completed_unit_keys.add(key)
                completed_units = normalize_completed_units(completed_units)
                completed_folds = summarize_completed_folds(
                    completed_units, candidate_names=candidate_names, fold_names=fold_names
                )
                if output_dir is not None:
                    scoring_rows = list(scoring_by_fold.values())
                    atomic_write_csv(output_dir / "fold_metrics.csv", pd.DataFrame(metric_rows))
                    atomic_write_csv(
                        output_dir / "scoring_coverage.csv",
                        pd.DataFrame(scoring_rows, columns=SCORING_COVERAGE_COLUMNS),
                    )
                    all_trades = [row for rows in trades_by_candidate.values() for row in rows]
                    atomic_write_csv(output_dir / "validation_trades.csv", pd.DataFrame(all_trades))
                    symbol_frames = [
                        frame for frames in symbols_by_candidate.values() for frame in frames if not frame.empty
                    ]
                    if symbol_frames:
                        atomic_write_csv(
                            output_dir / "validation_symbol_metrics.csv",
                            pd.concat(symbol_frames, ignore_index=True),
                        )
                    write_run_progress(
                        output_dir,
                        phase="evaluating",
                        current_fold=fold_name,
                        completed_folds=completed_folds,
                        elapsed_sec=time.time() - started_at,
                        skips_not_yet_listed=count_not_yet_listed(scoring_rows),
                        identity=progress_identity,
                        completed_units=completed_units,
                    )
    finally:
        if executor_context is not None:
            executor_context.shutdown(wait=True)
    return pd.DataFrame(metric_rows), trades_by_candidate, {
        key: pd.concat(value, ignore_index=True) if value else pd.DataFrame() for key, value in symbols_by_candidate.items()
    }, list(scoring_by_fold.values())


def compare_candidates(
    candidates: list[dict[str, Any]],
    fold_metrics: pd.DataFrame,
    trades_by_candidate: dict[str, list[dict[str, Any]]],
    symbols_by_candidate: dict[str, pd.DataFrame],
    bootstrap_iterations: int,
    seed: int = DEFAULT_SEED,
) -> pd.DataFrame:
    baseline_folds = fold_metrics[fold_metrics["candidate"] == "baseline"].set_index("fold")
    baseline_symbols = symbols_by_candidate.get("baseline", pd.DataFrame())
    rows: list[dict[str, Any]] = []
    for candidate in candidates:
        name = candidate["name"]
        if name == "baseline":
            continue
        comparison = weekly_block_bootstrap_difference(
            trades_by_candidate.get(name, []),
            trades_by_candidate.get("baseline", []),
            iterations=bootstrap_iterations,
            seed=seed,
        )
        candidate_folds = fold_metrics[fold_metrics["candidate"] == name].set_index("fold")
        aligned = candidate_folds.join(baseline_folds, lsuffix="_candidate", rsuffix="_baseline", how="inner")
        fold_positive = float((aligned["expectancy_candidate"] > aligned["expectancy_baseline"]).mean()) if not aligned.empty else 0.0
        max_drawdown_ratio = 0.0
        if not aligned.empty:
            baseline_dd = float(aligned.get("account_max_drawdown_baseline", pd.Series([math.nan])).abs().max())
            candidate_dd = float(aligned.get("account_max_drawdown_candidate", pd.Series([math.nan])).abs().max())
            max_drawdown_ratio = candidate_dd / baseline_dd if baseline_dd else (0.0 if candidate_dd == 0 else math.inf)

        candidate_symbols = symbols_by_candidate.get(name, pd.DataFrame())
        symbol_nonworse = 0.0
        if not candidate_symbols.empty and not baseline_symbols.empty:
            def aggregate_symbols(frame: pd.DataFrame, label: str) -> pd.DataFrame:
                weighted = frame.assign(weighted_return=frame["expectancy"] * frame["total_trades"])
                grouped = weighted.groupby("symbol", as_index=True).agg(total_trades=("total_trades", "sum"), weighted_return=("weighted_return", "sum"))
                grouped[label] = grouped["weighted_return"].div(grouped["total_trades"]).fillna(0.0)
                return grouped[["total_trades", label]].rename(columns={"total_trades": f"{label}_trades"})

            candidate_macro = aggregate_symbols(candidate_symbols, "candidate")
            baseline_macro = aggregate_symbols(baseline_symbols, "baseline")
            symbol_compare = candidate_macro.join(baseline_macro, how="inner")
            symbol_compare = symbol_compare[(symbol_compare["candidate_trades"] + symbol_compare["baseline_trades"]) > 0]
            symbol_nonworse = float((symbol_compare["candidate"] >= symbol_compare["baseline"]).mean()) if not symbol_compare.empty else 0.0
        rows.append(
            {
                "candidate": name,
                "family": candidate["family"],
                "overrides": json.dumps(candidate["overrides"], ensure_ascii=False, sort_keys=True),
                **comparison,
                "fold_positive_ratio": fold_positive,
                "symbol_nonworse_ratio": symbol_nonworse,
                "max_drawdown_ratio": max_drawdown_ratio,
                "account_gate_ready": bool(not aligned.empty and baseline_folds.index.is_unique
                    and candidate_folds.index.is_unique and set(candidate_folds.index) == set(baseline_folds.index) and
                    all(account_evidence_valid(row) for row in baseline_folds.to_dict("records")) and
                    all(account_evidence_valid(row) for row in candidate_folds.to_dict("records")) and
                    len(set(baseline_folds.get("account_contract_sha256", [])) |
                        set(candidate_folds.get("account_contract_sha256", []))) == 1),
            }
        )
    frame = pd.DataFrame(rows)
    if frame.empty:
        return frame
    corrections = benjamini_hochberg(frame["p_value"].tolist(), alpha=0.10)
    frame["q_value"] = [item["q_value"] for item in corrections]
    frame["fdr_reject"] = [item["reject"] for item in corrections]
    frame["validation_gate"] = (
        frame["fdr_reject"]
        & frame["account_gate_ready"]
        & (frame["delta"] > 0)
        & (frame["fold_positive_ratio"] >= 0.70)
        & (frame["symbol_nonworse_ratio"] > 0.50)
        & (frame["max_drawdown_ratio"] <= 1.10)
    )
    return frame.sort_values(["validation_gate", "delta"], ascending=[False, False]).reset_index(drop=True)


def profit_concentration(trades: Iterable[SignalTrade]) -> float:
    by_symbol: dict[str, float] = {}
    for trade in trades:
        symbol = getattr(trade, "symbol", "unknown")
        by_symbol[symbol] = by_symbol.get(symbol, 0.0) + max(0.0, trade.return_pct)
    total = sum(by_symbol.values())
    return max(by_symbol.values(), default=0.0) / total if total > 0 else 1.0


def apply_extra_roundtrip_cost(trades: Iterable[SignalTrade], extra_fee_rate: float) -> list[SignalTrade]:
    """Stress fixed full exits; partial exits need a separate execution replay."""
    adjusted = []
    for trade in trades:
        if trade.stop_mode != "structure_atr":
            raise ValueError("formal cost pressure requires full structure_atr exits")
        extra_cost = extra_fee_rate * 2
        if trade.return_model == LINEAR_USDM_V1:
            # Formal validation always uses a single full structure_atr exit.
            # CSV restoration need not interpret research-only partial legs.
            extra_cost = (
                calculate_return_pct(trade.signal, trade.entry_price, trade.exit_price, 0,
                                     return_model=LINEAR_USDM_V1)
                - calculate_return_pct(trade.signal, trade.entry_price, trade.exit_price, extra_fee_rate,
                                       return_model=LINEAR_USDM_V1)
            )
        next_return = trade.return_pct - extra_cost
        if trade.return_model != LEGACY_RATIO_V1 and abs(next_return) < 1e-12:
            next_return = 0.0
        outcome = "win" if next_return > 0 else "breakeven" if next_return == 0 and trade.return_model != LEGACY_RATIO_V1 else "loss"
        next_trade = dataclasses.replace(trade, return_pct=next_return, outcome=outcome)
        if hasattr(trade, "symbol"):
            next_trade.symbol = trade.symbol
        adjusted.append(next_trade)
    return adjusted


def passes_final_candidate_gates(
    baseline_metrics: dict[str, float],
    candidate_metrics: dict[str, float],
    double_cost_metrics: dict[str, float],
    *,
    okx_direction_consistent: bool,
    max_symbol_profit_share: float,
) -> bool:
    """Apply the predeclared holdout gates without weakening missing evidence."""
    if not all(account_evidence_valid(metrics) for metrics in
               (baseline_metrics, candidate_metrics, double_cost_metrics)):
        return False
    if (len({metrics["account_contract_sha256"] for metrics in
             (baseline_metrics, candidate_metrics, double_cost_metrics)}) != 1
            or any(metrics.get("fee_multiplier") != 1 or metrics.get("slippage_multiplier") != 1
                   for metrics in (baseline_metrics, candidate_metrics))
            or double_cost_metrics.get("fee_multiplier") != 2
            or double_cost_metrics.get("slippage_multiplier") != 2):
        return False
    baseline_drawdown_limit = abs(baseline_metrics["account_max_drawdown"]) * 1.10
    return bool(
        candidate_metrics["total_trades"] >= 100
        and candidate_metrics["expectancy"] > baseline_metrics["expectancy"]
        and abs(candidate_metrics["account_max_drawdown"]) <= baseline_drawdown_limit
        and double_cost_metrics["expectancy"] > 0
        and okx_direction_consistent
        and max_symbol_profit_share <= 0.25
    )


def build_data_config_manifest(cache_dir: Path, snapshot_path: Path, candidates: list[dict[str, Any]]) -> dict[str, Any]:
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    symbols = {str(item.get("symbol", "")).upper() for venue in ("binance", "okx") for item in snapshot.get(venue, [])}
    normalized_symbols = {"".join(character for character in symbol if character.isalnum()) for symbol in symbols}
    cache_files = []
    if cache_dir.exists():
        for path in sorted(item for item in cache_dir.rglob("*") if item.is_file() and not item.name.endswith(".tmp")):
            normalized_path = "".join(character for character in path.as_posix().upper() if character.isalnum())
            if not any(symbol and symbol in normalized_path for symbol in normalized_symbols):
                continue
            cache_files.append(
                {
                    "path": str(path.relative_to(cache_dir)),
                    "bytes": path.stat().st_size,
                    "sha256": sha256_file(path),
                }
            )
    candidate_payload = json.dumps(candidates, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    production_config_path = Path("config.yaml")
    code_files = [
        Path("strategy_validation.py"),
        Path("validation_account.py"),
        Path("validation_preflight.py"),
        Path("research_portfolio.py"),
        Path("historical_market_data.py"),
        Path("backtest_statistics.py"),
        Path("project_signal_backtest.py"),
        Path("position_manager.py"),
        Path("resume_strategy_validation.py"),
        Path("strategy.py"),
        Path("requirements-validation.txt"),
    ]
    return {
        "base_config_sha256": strategy_hash(DEFAULT_CONFIG),
        "production_config_file_sha256": sha256_file(production_config_path) if production_config_path.exists() else None,
        "candidate_set_sha256": hashlib.sha256(candidate_payload.encode("utf-8")).hexdigest(),
        "universe_snapshot_sha256": sha256_file(snapshot_path),
        "cache_root": str(cache_dir),
        "cache_files": cache_files,
        "code_files": [
            {"path": str(path), "sha256": sha256_file(path)} for path in code_files if path.exists()
        ],
        "python": sys.version,
        "platform": platform.platform(),
    }


def render_chart(candidate_comparison: pd.DataFrame, output_dir: Path) -> list[Path]:
    if candidate_comparison.empty or len(candidate_comparison) < 4:
        return []
    finite_delta = pd.to_numeric(candidate_comparison.get("delta"), errors="coerce").dropna()
    if finite_delta.empty or math.isclose(float(finite_delta.abs().max()), 0.0, abs_tol=1e-15):
        return []
    os.environ.setdefault("MPLCONFIGDIR", "/tmp/matplotlib")
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        import seaborn as sns
    except ModuleNotFoundError:
        return []
    plot = candidate_comparison.sort_values("delta").copy()
    plot["gate_label"] = plot["validation_gate"].map({True: "Validation gate passed", False: "Not passed"})
    fig, ax = plt.subplots(figsize=(10, max(4.5, len(plot) * 0.42)), facecolor="#FCFCFD")
    sns.set_theme(style="whitegrid", rc={"axes.facecolor": "#FFFFFF", "figure.facecolor": "#FCFCFD", "grid.color": "#E6E8F0"})
    palette = {"Validation gate passed": "#A3BEFA", "Not passed": "#E2E5EA"}
    sns.barplot(data=plot, x="delta", y="candidate", hue="gate_label", dodge=False, palette=palette, ax=ax, edgecolor="#2E4780", linewidth=0.8)
    legend = ax.get_legend()
    if legend is not None:
        legend.set_title("")
        legend.set_frame_on(False)
    ax.axvline(0, color="#464C55", linewidth=1)
    ax.set_xlabel("Validation expectancy delta per trade")
    ax.set_ylabel("")
    ax.grid(axis="x", color="#E6E8F0", linewidth=0.8)
    ax.grid(axis="y", visible=False)
    ax.set_title("Out-of-sample candidate expectancy delta", loc="left", fontsize=14, color="#1F2430", pad=30)
    ax.text(0, 1.015, "Per-trade return versus baseline; blue marks the joint validation gate.", transform=ax.transAxes, color="#6F768A", fontsize=9)
    sns.despine(ax=ax)
    fig.tight_layout()
    output = output_dir / "candidate_expectancy_delta.png"
    fig.savefig(output, dpi=180, bbox_inches="tight", facecolor="#FCFCFD")
    fig.savefig(output.with_suffix(".svg"), bbox_inches="tight", facecolor="#FCFCFD")
    plt.close(fig)
    return [output]


def html_table(frame: pd.DataFrame, columns: list[str], percent_columns: set[str] | None = None, limit: int = 30) -> str:
    percent_columns = percent_columns or set()
    if frame.empty:
        return '<p class="muted">没有可展示的数据。</p>'
    display = frame.loc[:, [column for column in columns if column in frame.columns]].head(limit).copy()
    for column in display.columns:
        if column in percent_columns:
            display[column] = display[column].map(lambda value: f"{float(value):.2%}" if pd.notna(value) else "-")
    return display.to_html(index=False, escape=True, classes="data-table", border=0)


def render_report(
    output_dir: Path,
    manifest: dict[str, Any],
    fold_metrics: pd.DataFrame,
    comparison: pd.DataFrame,
    test_summary: dict[str, Any],
    group_stats: pd.DataFrame,
) -> Path:
    charts = render_chart(comparison, output_dir)
    account_mode = manifest.get("execution_metadata", {}).get("execution_scope") == "synchronized_linear_perpetual_account_v1"
    metric_definition = ("账户回撤来自统一资金、风险预算与并发持仓约束下每根收盘盯市净值；包含实际成交名义手续费、显式滑点及结算资金费；收盘盯市不代表盘中最坏回撤。" if account_mode else "逐笔退出复合曲线仅作信号诊断，不含持仓盯市、账户资金分配和结算资金费，不能用于正式账户门禁。")
    cost_definition = ("双倍成本使用相同账户合同完整重放：名义手续费率和独立滑点各乘二，资金费结算源保持冻结。" if account_mode else "诊断费用扰动不属于完整账户成本压力证据。")
    status = test_summary.get("status", "baseline_retained")
    selected = test_summary.get("selected_candidate") or "无"
    selected_display = {
        "microstructure_required": "强制微观结构确认",
        "microstructure_disabled": "关闭微观结构",
    }.get(str(selected), str(selected))
    baseline_folds = fold_metrics[fold_metrics.get("candidate", pd.Series(dtype=str)) == "baseline"] if not fold_metrics.empty else pd.DataFrame()
    validation_trades = int(baseline_folds["total_trades"].sum()) if not baseline_folds.empty else 0
    if validation_trades and not baseline_folds.empty:
        validation_expectancy = float((baseline_folds["expectancy"] * baseline_folds["total_trades"]).sum() / validation_trades)
        validation_win_rate = float((baseline_folds["win_rate"] * baseline_folds["total_trades"]).sum() / validation_trades)
        validation_max_drawdown = float(baseline_folds["max_drawdown"].min())
    else:
        validation_expectancy = 0.0
        validation_win_rate = 0.0
        validation_max_drawdown = 0.0
    registry_degraded = is_registry_degraded_manifest(manifest)
    if registry_degraded:
        # Bare unregistered call: never claim a generated candidate file or a formal pass.
        summary_text = registry_degraded_summary_text()
        decision_label = registry_degraded_decision_label()
        findings_heading = (
            registry_degraded_findings_heading()
            if status == "candidate_passed"
            else ("网络与产物链路完成冒烟" if status == "smoke_only" else "最终测试否决候选，继续使用基线")
        )
        next_steps_text = registry_degraded_next_steps_text()
    elif status == "candidate_passed":
        summary_text = "候选通过冻结研究筛选门槛与账户口径检查，已生成研究候选文件；RESEARCH_ONLY，不授权交易。"
        decision_label = "候选通过"
        findings_heading = "候选通过全部最终门槛"
        next_steps_text = "候选只能进入后续模拟盘一致性验证，不能直接实盘。"
    elif status == "smoke_only":
        summary_text = "官方数据、时间对齐、候选回放和报告产物冒烟完成；一周样本不用于参数晋级判断。"
        decision_label = "仅冒烟"
        findings_heading = "网络与产物链路完成冒烟"
        next_steps_text = "执行完整两年多品种验证。"
    else:
        summary_text = "没有候选通过全部门槛，基线策略保持不变；这避免了根据噪声自动改写生产参数。"
        decision_label = "保留基线"
        findings_heading = "最终测试否决候选，继续使用基线"
        next_steps_text = "继续积累新样本；不要因本次未晋级而放宽统计门槛。"
    chart_html = "".join(f'<figure><img src="{html.escape(path.name)}" alt="候选收益增量图"></figure>' for path in charts)
    if not charts:
        chart_html = '<p class="muted">当前数据不足以形成诚实的候选比较图，保留精确表格。</p>'
    test_rows = []
    for key, label in (("baseline", "最终测试基线"), ("candidate", "最终测试候选"), ("double_cost", "候选双倍成本")):
        values = test_summary.get(key)
        if isinstance(values, dict):
            test_rows.append({"phase": label, **values})
    okx = test_summary.get("okx")
    if isinstance(okx, dict):
        for key, label in (("baseline", "OKX基线"), ("candidate", "OKX候选")):
            values = okx.get(key)
            if isinstance(values, dict):
                test_rows.append({"phase": label, **values})
    test_evidence = html_table(pd.DataFrame(test_rows), ["phase", "total_trades", "win_rate", "expectancy", "account_max_drawdown", "account_verified"], {"win_rate", "expectancy", "account_max_drawdown"}, 10)
    gate_rows: list[dict[str, Any]] = []
    baseline_test = test_summary.get("baseline") if isinstance(test_summary.get("baseline"), dict) else {}
    candidate_test = test_summary.get("candidate") if isinstance(test_summary.get("candidate"), dict) else {}
    double_cost = test_summary.get("double_cost") if isinstance(test_summary.get("double_cost"), dict) else {}
    okx_baseline = okx.get("baseline") if isinstance(okx, dict) and isinstance(okx.get("baseline"), dict) else {}
    okx_candidate = okx.get("candidate") if isinstance(okx, dict) and isinstance(okx.get("candidate"), dict) else {}
    selected_row = comparison[comparison["candidate"] == selected].head(1) if not comparison.empty and selected != "无" else pd.DataFrame()
    if candidate_test:
        drawdown_limit = abs(float(baseline_test.get("account_max_drawdown", math.inf))) * 1.10
        validation_passed = bool(selected_row.iloc[0].get("validation_gate")) if not selected_row.empty else False
        okx_direction = (
            float(okx_candidate.get("expectancy", -math.inf)) >= float(okx_baseline.get("expectancy", math.inf))
            and float(okx_candidate.get("expectancy", -math.inf)) > 0
        )
        concentration = float(test_summary.get("max_symbol_profit_share", math.inf))
        gate_rows = [
            {"gate": "完整冻结账户与资金费证据", "threshold": "账户、费用、滑点、资金费、覆盖全部完整", "observed": "通过" if all(account_evidence_valid(m) for m in (baseline_test,candidate_test,double_cost,okx_baseline,okx_candidate)) else "未通过", "passed": all(account_evidence_valid(m) for m in (baseline_test,candidate_test,double_cost,okx_baseline,okx_candidate))},
            {"gate": "验证期FDR联合门槛", "threshold": "通过", "observed": "通过" if validation_passed else "未通过", "passed": validation_passed},
            {"gate": "最终测试交易数", "threshold": ">= 100", "observed": int(candidate_test.get("total_trades", 0)), "passed": float(candidate_test.get("total_trades", 0)) >= 100},
            {"gate": "最终测试期望优于基线", "threshold": f"> {float(baseline_test.get('expectancy', 0)):.3%}", "observed": f"{float(candidate_test.get('expectancy', 0)):.3%}", "passed": float(candidate_test.get("expectancy", 0)) > float(baseline_test.get("expectancy", 0))},
            {"gate": "最大回撤", "threshold": f"<= {drawdown_limit:.2%}", "observed": f"{abs(float(candidate_test.get('account_max_drawdown', math.inf))):.2%}", "passed": abs(float(candidate_test.get("account_max_drawdown", math.inf))) <= drawdown_limit},
            {"gate": "双倍成本期望", "threshold": "> 0", "observed": f"{float(double_cost.get('expectancy', 0)):.3%}", "passed": float(double_cost.get("expectancy", 0)) > 0},
            {"gate": "OKX方向一致", "threshold": "候选>=基线且>0", "observed": f"{float(okx_candidate.get('expectancy', 0)):.3%} vs {float(okx_baseline.get('expectancy', 0)):.3%}", "passed": okx_direction},
            {"gate": "单一品种盈利贡献", "threshold": "<= 25%", "observed": f"{concentration:.2%}", "passed": concentration <= 0.25},
        ]
    gate_frame = pd.DataFrame(gate_rows)
    if not gate_frame.empty:
        gate_frame["passed"] = gate_frame["passed"].map({True: "是", False: "否"})
        gate_frame = gate_frame.rename(columns={"gate": "门槛", "threshold": "阈值", "observed": "观测值", "passed": "通过"})
    gate_evidence = html_table(gate_frame, ["门槛", "阈值", "观测值", "通过"], limit=10)
    if status == "smoke_only":
        test_evidence = '<p class="muted">冒烟模式不会解封最终测试集，也不会执行 OKX 晋级复核或成本晋级判断。</p>'
        gate_evidence = '<p class="muted">冒烟模式不执行晋级门槛。</p>'
    write_json(
        output_dir / "report_source_notes.json",
        {
            "delivery_mode": "html",
            "execution_metadata": manifest.get("execution_metadata", {}),
            "coverage_gate": manifest.get("coverage_gate", {}),
            "sample_authority": manifest.get("sample_authority"),
            "account_artifacts": sorted(str(path.relative_to(output_dir)) for path in (output_dir/"account_replays").glob("*.json")),
            "audience": "technical",
            "section_contract": [
                "title",
                "technical-summary",
                "key-findings",
                "scope-data-and-metric-definitions",
                "methodology",
                "limitations-uncertainty-and-robustness-checks",
                "recommended-next-steps",
                "further-questions",
            ],
            "chart_map": [
                {
                    "section": "key-findings",
                    "question": "Which predeclared candidate improved validation expectancy versus baseline?",
                    "family": "comparison-and-ranking",
                    "type": "diverging horizontal bar",
                    "fields": ["candidate", "delta", "validation_gate"],
                    "claim": "Blue marks candidates passing the frozen joint validation gate; no fresh OOS or trading authorization is implied.",
                    "palette_policy": "single blue root plus neutral comparator fills",
                    "artifact": charts[0].name if charts else None,
                }
            ] if charts else [],
            "chart_omission_reason": None if charts else "Candidate deltas were absent, too sparse, or all numerically zero.",
            "source_artifacts": [
                "manifest.json",
                "data_config_hashes.json",
                "data_coverage.csv",
                "scoring_coverage.csv",
                "preflight_coverage.json",
                "run_progress.json",
                "coverage_gate.json",
                "candidate_registry.json",
                "fold_metrics.csv",
                "candidate_comparison.csv",
                "test_summary.json",
                "group_stats.csv",
                "group_stats_full_8d.csv",
            ],
            "visible_sources_appendix_omitted": "Reproducibility details are preserved in machine-readable companion artifacts to keep the report decision-focused.",
        },
    )
    report = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>抗过拟合策略验证报告</title>
<style>
:root{{--ink:#1F2430;--muted:#6F768A;--line:#E6E8F0;--blue:#A3BEFA;--surface:#FCFCFD}}
*{{box-sizing:border-box}} body{{margin:0;background:var(--surface);color:var(--ink);font-family:Inter,"PingFang SC",Arial,sans-serif;line-height:1.55}}
main{{max-width:1120px;margin:0 auto;padding:48px 28px 80px}} h1{{font-size:32px;margin:0 0 28px}} h2{{margin-top:42px;font-size:22px}} h3{{font-size:16px}}
.summary{{background:#fff;border:1px solid var(--line);padding:24px;border-radius:12px}} .kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-top:18px}}
.kpi{{padding:16px;background:#fff;border:1px solid var(--line);border-radius:10px;min-width:0}} .kpi strong{{display:block;font-size:21px;overflow-wrap:anywhere;word-break:break-word}} .kpi span,.muted{{color:var(--muted);font-size:13px}}
.data-table{{width:100%;border-collapse:collapse;background:#fff;font-size:13px}} .data-table th,.data-table td{{padding:9px 10px;border-bottom:1px solid var(--line);text-align:left}} .data-table th{{background:#F4F5F7}}
.scroll{{overflow:auto;border:1px solid var(--line);border-radius:10px}} figure{{margin:20px 0}} img{{max-width:100%;height:auto;border:1px solid var(--line);background:#fff}}
code{{background:#F4F5F7;padding:2px 5px;border-radius:4px}}
</style></head><body><main>
<header data-contract-section="title"><h1>抗过拟合策略验证报告</h1></header>
<section data-contract-section="technical-summary"><h2>技术摘要</h2><div class="summary"><strong>{html.escape(summary_text)}</strong><p>验证期入选候选：<code>{html.escape(selected_display)}</code>。研究结论由冻结时间窗口及全部稳健性门槛决定；已曝光历史重放不构成新的样本外证据。</p>
<div class="kpis"><div class="kpi"><strong>{html.escape(decision_label)}</strong><span>最终决策</span></div><div class="kpi"><strong>{html.escape(selected_display)}</strong><span>验证期入选候选</span></div><div class="kpi"><strong>{manifest.get('binance_symbols',0)}</strong><span>Binance研究品种</span></div><div class="kpi"><strong>{validation_trades}</strong><span>基线验证交易</span></div><div class="kpi"><strong>{validation_win_rate:.2%}</strong><span>基线验证胜率</span></div><div class="kpi"><strong>{validation_expectancy:.3%}</strong><span>基线验证期望</span></div><div class="kpi"><strong>{validation_max_drawdown:.2%}</strong><span>最差fold回撤</span></div><div class="kpi"><strong>{manifest.get('okx_symbols_evaluated',0)}</strong><span>OKX已复核品种</span></div></div></div></section>
<section data-contract-section="key-findings"><h2>{html.escape(findings_heading)}</h2><p>门槛必须同时成立；任何一项失败都会保留基线。下表直接列出最终测试、成本压力、跨交易所方向和盈利集中度证据。</p><div class="scroll">{gate_evidence}</div><h3>最终测试与跨交易所指标</h3><div class="scroll">{test_evidence}</div><h3>验证期候选收益增量</h3><p>图中横轴是候选相对基线的每笔净收益增量；蓝色只表示通过验证期联合门槛，不表示获得新的样本外有效性或交易授权。</p>{chart_html}<div class="scroll">{html_table(comparison,['candidate','family','delta','ci_low','ci_high','p_value','q_value','fold_positive_ratio','symbol_nonworse_ratio','max_drawdown_ratio','validation_gate'],{'delta','ci_low','ci_high','fold_positive_ratio','symbol_nonworse_ratio'})}</div></section>
<section data-contract-section="scope-data-and-metric-definitions"><h2>研究范围与指标定义</h2><p>研究区间为 {html.escape(str(manifest.get('start')))} 至 {html.escape(str(manifest.get('end')))}，使用 {html.escape(str(manifest.get('interval','15m')))} K线；冻结池含 {manifest.get('binance_symbols',0)} 个 Binance USD-M 永续，OKX复核含 {manifest.get('okx_symbols_evaluated',0)} 个 SWAP。期望收益是每笔接受交易扣除成本与资金费后的算术均值。{metric_definition} 胜率区间使用 Wilson 95% 区间。{cost_definition}</p><p>资金费率和OI按源事件时间在信号K线收盘前作as-of匹配；实际发布时间与可得时间仍需独立核验。OI比率是最新15分钟值除以前19个值的均值；OKX的OI明确使用 Binance USD-M 对应合约作为代理。</p></section>
<section data-contract-section="methodology"><h2>固定候选与时间样本外设计</h2><p>最后20%时间定义为冻结最终测试窗口；是否尚未曝光须由独立协议证明，恢复旧报告始终属于已曝光诊断；前80%采用240天训练、60天验证、每60天滚动一次，并在分段间隔离96根15分钟K线。候选只改变一个参数族，不在训练窗内连续拟合。验证期增量使用UTC周分块的 {manifest.get('bootstrap_iterations',2000)} 次bootstrap和固定种子 {manifest.get('bootstrap_seed',20260620)}，随后执行BH-FDR 0.10校正。</p><div class="scroll">{html_table(fold_metrics,['candidate','fold','validation_start','validation_end','total_trades','win_rate','expectancy','max_drawdown'],{'win_rate','expectancy','max_drawdown'},50)}</div><h3>探索性分组只用于提出假设</h3><p>下表仅包含至少 {manifest.get('min_group_trades',30)} 笔的单维或预声明二维分组；完整8维联合表仅作为原始诊断，不参与候选生成或晋级。</p><div class="scroll">{html_table(group_stats,['group_dimensions','group_value','trades','win_rate','win_rate_ci_low','win_rate_ci_high','avg_return'],{'win_rate','win_rate_ci_low','win_rate_ci_high','avg_return'},40)}</div></section>
<section data-contract-section="limitations-uncertainty-and-robustness-checks"><h2>稳健性与仍然存在的限制</h2><ul><li>RESEARCH_ONLY：未设定真实客户资金和绝对经济目标，不因筛选通过而授权交易；新样本外有效性需另行冻结与补证。</li><li>所有请求、已评估、失败品种在 coverage_gate.json 冻结；缺失账户、资金费、完整覆盖均阻断正式筛选。</li><li>候选验证增量经过周分块bootstrap与FDR校正，但最终候选只有 {int(candidate_test.get('total_trades',0)) if candidate_test else 0} 笔；低于100笔门槛时不作晋级解释。</li><li>OKX使用自身K线与官方历史资金费率；OI使用 Binance USD-M 代理，不能视为OKX原生持仓结构。</li><li>品种池按研究日快照冻结，因此仍存在幸存者、上市时间与当前市值选择偏差。</li><li>不同上市日期导致单品种历史长度不同；覆盖报告保留每个品种的首尾时间和缺失比例。</li><li>晚上市品种只在上市后参与评分（每品种从 max(score_start, 该品种首根真实K线) 起）；逐品种 scoring_start 见 scoring_coverage.csv。全局 data_coverage.csv 列含上市前区间，仅为诊断比，不是本评分闸门；这不是 20260621 旧报告的语义。</li><li>折窗完全早于上市的品种记为 skips.not_yet_listed={manifest.get('skips', {}).get('not_yet_listed', 0)}（skip_reason=not_yet_listed），排除在评分完备性分母外，不计入通过也不计入覆盖失败；真实覆盖失败 / would_reject 仍阻断正式筛选。</li><li>增量 run_progress.json 的 promotion_authority 恒为 false；仅终局 manifest.json 存在且 phase=done 时可谈晋级权威。</li><li>生产 <code>config.yaml</code> 运行前后哈希一致，未部署、未重启服务。</li></ul></section>
<section data-contract-section="recommended-next-steps"><h2>建议下一步</h2><p>{html.escape(next_steps_text)}</p></section>
<section data-contract-section="further-questions"><h2>仍需持续观察</h2><p>下一阶段须先冻结未曝光样本与客户经济目标，并补足两交易所资金费原始来源与覆盖证据；工程回放结果不授权下单或启动服务。</p></section>
</main></body></html>"""
    path = output_dir / "report.html"
    path.write_text(report, encoding="utf-8")
    return path


def ensure_research_output_dir(output_dir: Path, *, smoke: bool) -> None:
    """L0 smoke runs and L1 promotion runs must never share a directory shape.

    A smoke run may not write into a ``strategy_validation_*`` promotion
    directory, and a formal run may not write into a ``research_smoke_*`` one;
    this keeps the two layers distinguishable from the directory name alone.
    """
    name = Path(output_dir).name
    if smoke and name.startswith("strategy_validation_"):
        raise RuntimeError("smoke research output must not use a promotion directory")
    if not smoke and name.startswith("research_smoke_"):
        raise RuntimeError("formal validation output must not use a research_smoke directory")


def run_validation(args: argparse.Namespace) -> Path:
    if not args.smoke:
        if not getattr(args, "account_contract", None):
            raise ValueError("formal validation requires an explicit account contract")
        if args.skip_okx:
            raise ValueError("formal coverage gate requires the frozen OKX universe")
    accounting_metadata = validation_execution_metadata(args)
    production_config_path = Path("config.yaml")
    production_config_hash_before = sha256_file(production_config_path) if production_config_path.exists() else None
    start, end = default_window(args)
    resume_dir = getattr(args, "resume_dir", None)
    resume_progress: dict[str, Any] | None = None
    resume_units: list[dict[str, str]] = []
    skip_units: set[tuple[str, str]] = set()
    run_lock: RunDirectoryLock | None = None
    if resume_dir:
        output_dir, resume_progress, resume_units = prepare_resume_directory(Path(resume_dir))
        ensure_research_output_dir(output_dir, smoke=bool(args.smoke))
        run_lock = RunDirectoryLock(output_dir)
        run_lock.acquire()
    else:
        if args.smoke:
            run_label = "research_smoke_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        else:
            run_label = "strategy_validation_" + datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        output_dir = Path(args.reports_dir) / run_label
        ensure_research_output_dir(output_dir, smoke=bool(args.smoke))
        output_dir.mkdir(parents=True, exist_ok=False)
        run_lock = RunDirectoryLock(output_dir)
        run_lock.acquire()
    args._account_output_dir = str(output_dir)
    try:
        return _run_validation_body(
            args,
            output_dir=output_dir,
            start=start,
            end=end,
            accounting_metadata=accounting_metadata,
            production_config_path=production_config_path,
            production_config_hash_before=production_config_hash_before,
            resume_progress=resume_progress,
            resume_units=resume_units,
            skip_units=skip_units,
        )
    finally:
        if run_lock is not None:
            run_lock.release()


def _run_validation_body(
    args: argparse.Namespace,
    *,
    output_dir: Path,
    start: pd.Timestamp,
    end: pd.Timestamp,
    accounting_metadata: dict[str, Any],
    production_config_path: Path,
    production_config_hash_before: str | None,
    resume_progress: dict[str, Any] | None,
    resume_units: list[dict[str, str]],
    skip_units: set[tuple[str, str]],
) -> Path:
    resuming = resume_progress is not None
    if getattr(args, "account_contract", None):
        # Preserve the exact supplied protocol. Keep relative funding resolution at
        # the original directory; every replay pins the protocol and source SHA.
        contract_dest = output_dir / "account_contract.json"
        if not resuming or not contract_dest.exists():
            contract_dest.write_bytes(Path(args.account_contract).read_bytes())
    cache_dir = Path(args.cache_dir)
    config = load_config()
    min_quote_volume = args.min_quote_volume
    if min_quote_volume is None:
        min_quote_volume = float(config_value(config, "bot", "min_quote_volume", 10_000_000))
    candidates = getattr(args, "_frozen_candidates", None) or load_candidates(args.candidate_overrides)
    if not resuming:
        write_json(output_dir / "candidate_registry.json", {
            "candidates": candidates, "base_config_sha256": strategy_hash(DEFAULT_CONFIG),
            "candidate_set_sha256": hashlib.sha256(json.dumps(candidates, ensure_ascii=False, sort_keys=True,
                                                            separators=(",", ":")).encode()).hexdigest()})
    snapshot = load_or_build_snapshot(args, output_dir, min_quote_volume)

    universe_sha = None
    snapshot_path = output_dir / "universe_snapshot.json"
    if snapshot_path.exists():
        universe_sha = sha256_file(snapshot_path)
    contract_path = Path(args.account_contract) if getattr(args, "account_contract", None) else None
    if resuming and (output_dir / "account_contract.json").exists() and (
        contract_path is None or not Path(contract_path).exists()
    ):
        contract_path = output_dir / "account_contract.json"
    account_contract_sha, funding_digest = funding_digest_from_contract_path(contract_path)
    if getattr(args, "account_contract_sha256", None):
        account_contract_sha = str(args.account_contract_sha256)
    identity = build_run_identity(
        universe_sha256=universe_sha,
        account_contract_sha256=account_contract_sha,
        funding_evidence_digest_value=funding_digest,
        window_start=str(start),
        window_end=str(end),
        seed=int(args.seed),
        coverage_semantics=COVERAGE_SEMANTICS,
        experiment_registry_id=getattr(args, "experiment_registry_id", None),
    )
    if resuming:
        assert resume_progress is not None
        stored_identity = resume_progress.get("identity") or {}
        conflicts = compare_identities(stored_identity, identity)
        if conflicts:
            raise ResumeRejected(
                "identity mismatch: " + ", ".join(conflicts) + "; refusing resume without deleting progress"
            )
        identity = dict(stored_identity)

    fetch_start = start - pd.Timedelta(days=50)
    datasets, coverage_rows = prepare_snapshot_datasets(
        "binance", list(snapshot.get("binance", [])), args, fetch_start, end, cache_dir
    )
    args._coverage_by_exchange = {
        "binance": freeze_coverage("binance", list(snapshot.get("binance", [])), datasets, coverage_rows)
    }
    okx_datasets = {}
    if not args.smoke:
        okx_datasets, okx_coverage = prepare_snapshot_datasets(
            "okx", list(snapshot.get("okx", [])), args, fetch_start, end, cache_dir)
        coverage_rows.extend(okx_coverage)
        args._coverage_by_exchange["okx"] = freeze_coverage(
            "okx", list(snapshot.get("okx", [])), okx_datasets, okx_coverage)
    write_json(output_dir / "coverage_gate.json", args._coverage_by_exchange)
    pd.DataFrame(coverage_rows).to_csv(output_dir / "data_coverage.csv", index=False)
    if not args.smoke and not all(value["complete"] for value in args._coverage_by_exchange.values()):
        raise ValueError("incomplete frozen requested/evaluated/failed coverage; see coverage_gate.json")
    if not args.smoke:
        contract, _sha, directory = load_contract(args)
        # Cross-venue source evidence is mandatory before candidate screening,
        # even if no candidate is eventually selected for the held-out replay.
        for venue, source_data in (("binance", datasets), ("okx", okx_datasets)):
            load_funding(contract, directory, venue, sorted(source_data))

    if not datasets:
        pd.DataFrame(coverage_rows).to_csv(output_dir / "data_coverage.csv", index=False)
        raise RuntimeError("no usable Binance datasets; see data_coverage.csv and retry with official data access")

    if args.smoke:
        windows = [{"fold": "smoke", "train_start": start, "train_end": start, "validation_start": start, "validation_end": end}]
        test_start = end
    else:
        windows, test_start = walk_forward_windows(start, end, args.max_hold_bars, args.interval)
    if not windows:
        raise RuntimeError("history window is too short for the configured 240d/60d walk-forward")

    # Knife 1: listing/fold coverage preflight before expensive candidate evaluation.
    preflight_datasets = {"binance": datasets}
    seed_metric_rows: list[dict[str, Any]] = []
    seed_trades: dict[str, list[dict[str, Any]]] | None = None
    seed_symbols: dict[str, list[pd.DataFrame]] | None = None
    seed_scoring: list[dict[str, Any]] = []
    initial_completed_units: list[dict[str, str]] = []
    if resuming:
        assert resume_progress is not None
        skip_units, redo_entries = verified_skip_units(output_dir, resume_units)
        for candidate_name, fold_name, missing_csv in redo_entries:
            print(
                f"resume redo unit candidate={candidate_name} fold={fold_name} missing={missing_csv}",
                file=sys.stderr,
            )
        initial_completed_units = [
            unit for unit in resume_units if unit_key(unit["candidate"], unit["fold"]) in skip_units
        ]
        seed_metric_rows, seed_trades, seed_symbols, seed_scoring = load_seed_state_from_csvs(
            output_dir, candidates=candidates, skip_units=skip_units
        )
        prior_error = resume_progress.get("last_error")
        if resume_progress.get("phase") == "failed" and prior_error:
            print(f"resuming failed run; prior last_error={prior_error}", file=sys.stderr)

        action, existing_preflight = preflight_reusable(output_dir, identity)
        if action == "reject":
            raise ResumeRejected("preflight identity mismatch relative to run_progress.identity; refusing resume")
        if action == "reuse" and existing_preflight is not None:
            preflight = existing_preflight
            print("reusing existing preflight_coverage.json (identity matched)", file=sys.stderr)
        else:
            preflight = run_coverage_preflight(
                preflight_datasets,
                windows,
                step=interval_ms(args.interval),
                output_dir=output_dir,
                coverage_semantics=COVERAGE_SEMANTICS,
                universe_sha256=universe_sha,
            )
    else:
        preflight = run_coverage_preflight(
            preflight_datasets,
            windows,
            step=interval_ms(args.interval),
            output_dir=output_dir,
            coverage_semantics=COVERAGE_SEMANTICS,
            universe_sha256=universe_sha,
        )
    preflight_rejects = int(preflight["summary"].get("would_reject", 0))
    if preflight_rejects and not args.smoke:
        write_run_progress(
            output_dir,
            phase="failed",
            current_fold=None,
            completed_folds=[],
            elapsed_sec=0.0,
            skips_not_yet_listed=int(preflight["summary"].get("skip_not_yet_listed", 0)),
            last_error=f"preflight would_reject={preflight_rejects} summary={preflight['summary']}",
            identity=identity,
            completed_units=initial_completed_units if resuming else [],
        )
        print(f"preflight blocked evaluation: {preflight['summary']}", file=sys.stderr)
        raise ValueError(f"coverage preflight would_reject={preflight_rejects}; see preflight_coverage.json")

    progress_started_at = time.time()
    if resuming and resume_progress is not None:
        progress_started_at = time.time() - float(resume_progress.get("elapsed_sec") or 0.0)
    scoring_rows: list[dict[str, Any]] = list(seed_scoring)
    write_run_progress(
        output_dir,
        phase="evaluating",
        current_fold=str(windows[0]["fold"]) if windows else None,
        completed_folds=summarize_completed_folds(
            initial_completed_units,
            candidate_names=[c["name"] for c in candidates],
            fold_names=[str(w["fold"]) for w in windows],
        ),
        elapsed_sec=0.0 if not resuming else float(resume_progress.get("elapsed_sec") or 0.0),
        skips_not_yet_listed=int(preflight["summary"].get("skip_not_yet_listed", 0)),
        identity=identity,
        completed_units=initial_completed_units,
    )
    try:
        fold_metrics, validation_trades, validation_symbol_metrics, scoring_rows = evaluate_validation_candidates(
            datasets,
            candidates,
            windows,
            args,
            output_dir=output_dir,
            progress_started_at=progress_started_at,
            skip_units=skip_units,
            seed_metric_rows=seed_metric_rows,
            seed_trades_by_candidate=seed_trades,
            seed_symbols_by_candidate=seed_symbols,
            seed_scoring_rows=seed_scoring,
            progress_identity=identity,
            initial_completed_units=initial_completed_units,
        )
    except Exception as exc:
        # Preserve completed_units / identity on failure (do not wipe progress).
        write_run_progress(
            output_dir,
            phase="failed",
            current_fold=None,
            completed_folds=summarize_completed_folds(
                initial_completed_units,
                candidate_names=[c["name"] for c in candidates],
                fold_names=[str(w["fold"]) for w in windows],
            ),
            elapsed_sec=time.time() - progress_started_at,
            skips_not_yet_listed=count_not_yet_listed(scoring_rows)
            if scoring_rows
            else int(preflight["summary"].get("skip_not_yet_listed", 0)),
            last_error=str(exc),
            identity=identity,
            completed_units=None,
        )
        raise
    write_run_progress(
        output_dir,
        phase="finalizing",
        current_fold=None,
        completed_folds=[str(window["fold"]) for window in windows],
        elapsed_sec=time.time() - progress_started_at,
        skips_not_yet_listed=count_not_yet_listed(scoring_rows),
        identity=identity,
        completed_units=None,
    )
    comparison = compare_candidates(candidates, fold_metrics, validation_trades, validation_symbol_metrics, args.bootstrap_iterations, args.seed)
    selected_name: str | None = None
    if not args.smoke and not comparison.empty:
        eligible = comparison[comparison["validation_gate"]]
        if not eligible.empty:
            selected_name = str(eligible.iloc[0]["candidate"])

    test_summary: dict[str, Any] = {"status": "smoke_only" if args.smoke else "baseline_retained", "selected_candidate": selected_name}
    final_test_trades: list[SignalTrade] = []
    okx_symbols_evaluated = len(okx_datasets)
    final_scoring: dict[tuple[str, str, str], dict[str, Any]] = {}

    def _record_final_scoring(rows: list[dict[str, Any]], fold: str) -> None:
        for row in rows:
            item = _normalize_scoring_row(row, fold)
            key = (str(item["exchange"]), str(item["symbol"]), fold)
            previous = final_scoring.get(key)
            if previous is not None and previous != item:
                raise ValueError(f"inconsistent per-symbol scoring coverage across final runs: {key}")
            final_scoring[key] = item

    if selected_name:
        selected = next(candidate for candidate in candidates if candidate["name"] == selected_name)
        test_scoring_rows: list[dict[str, Any]] = []
        baseline_test, _baseline_symbols, baseline_metrics = run_window(
            datasets, DEFAULT_CONFIG, test_start, end, args, scoring_rows=test_scoring_rows)
        _record_final_scoring(test_scoring_rows, "final_test")
        candidate_test, candidate_symbols, candidate_metrics = run_window(datasets, config_with_overrides(selected["overrides"]), test_start, end, args)
        _double_trades, _double_symbols, double_metrics = run_window(
            datasets, config_with_overrides(selected["overrides"]), test_start, end, args,
            fee_multiplier=2, slippage_multiplier=2)
        okx_delta_ok = False
        okx_metrics: dict[str, Any] = {"skipped": True} if args.skip_okx else {}
        if not args.skip_okx:
            okx_scoring_rows: list[dict[str, Any]] = []
            okx_baseline, _a, okx_baseline_metrics = run_window(
                okx_datasets, DEFAULT_CONFIG, test_start, end, args, exchange="okx",
                scoring_rows=okx_scoring_rows)
            _record_final_scoring(okx_scoring_rows, "final_test")
            okx_candidate, _b, okx_candidate_metrics = run_window(okx_datasets, config_with_overrides(selected["overrides"]), test_start, end, args, exchange="okx")
            okx_metrics = {"baseline": okx_baseline_metrics, "candidate": okx_candidate_metrics}
            okx_delta_ok = (account_evidence_valid(okx_baseline_metrics) and account_evidence_valid(okx_candidate_metrics)
                           and okx_candidate_metrics["expectancy"] >= okx_baseline_metrics["expectancy"]
                           and okx_candidate_metrics["expectancy"] > 0)
        contribution = profit_concentration(candidate_test)
        test_passed = passes_final_candidate_gates(
            baseline_metrics,
            candidate_metrics,
            double_metrics,
            okx_direction_consistent=okx_delta_ok,
            max_symbol_profit_share=contribution,
        )
        test_summary.update(
            {
                "status": "candidate_passed" if test_passed else "baseline_retained",
                "baseline": baseline_metrics,
                "candidate": candidate_metrics,
                "double_cost": double_metrics,
                "okx": okx_metrics,
                "max_symbol_profit_share": contribution,
            }
        )
        final_test_trades = candidate_test if test_passed else baseline_test
        pd.DataFrame(trade_records(baseline_test, candidate="baseline", phase="test")).to_csv(output_dir / "test_trades_baseline.csv", index=False)
        pd.DataFrame(trade_records(candidate_test, candidate=selected_name, phase="test")).to_csv(output_dir / "test_trades_candidate.csv", index=False)
        if test_passed and allows_authoritative_candidate_path(
            experiment_registry_id=getattr(args, "experiment_registry_id", None),
            smoke=bool(args.smoke),
        ):
            (output_dir / "candidate_strategy.yaml").write_text(
                yaml.safe_dump({"strategy": selected["overrides"], "evidence": {"candidate": selected_name, "base_config_sha256": strategy_hash(DEFAULT_CONFIG)}}, sort_keys=False, allow_unicode=True),
                encoding="utf-8",
            )

    all_validation_trades = [row for rows in validation_trades.values() for row in rows]
    pd.DataFrame(all_validation_trades).to_csv(output_dir / "validation_trades.csv", index=False)
    atomic_write_csv(output_dir / "fold_metrics.csv", fold_metrics)
    pd.DataFrame(windows).to_csv(output_dir / "walk_forward_folds.csv", index=False)
    comparison.to_csv(output_dir / "candidate_comparison.csv", index=False)
    coverage_frame = pd.DataFrame(coverage_rows)
    coverage_frame.to_csv(output_dir / "data_coverage.csv", index=False)
    # Independent per-symbol scoring evidence; data_coverage.csv keeps its
    # global diagnostic columns (which include pre-listing intervals).
    if final_scoring:
        merged_scoring = {
            (str(row["exchange"]), str(row["symbol"]), str(row["fold"])): _normalize_scoring_row(row, str(row["fold"]))
            for row in scoring_rows
        }
        for key, row in final_scoring.items():
            previous = merged_scoring.get(key)
            if previous is not None and previous != row:
                raise ValueError(f"inconsistent per-symbol scoring coverage across windows: {key}")
            merged_scoring[key] = row
        scoring_rows = list(merged_scoring.values())
    else:
        scoring_rows = [_normalize_scoring_row(row, str(row.get("fold", ""))) for row in scoring_rows]
    # B1: completeness is asserted only on non-skip rows; skip rows stay explicit.
    required_scoring = [
        row for row in scoring_rows if not row.get("skip_reason")
    ]
    if any(int(row.get("scoring_missing_bars", 0) or 0) != 0 for row in required_scoring):
        raise ValueError("scoring_missing_bars must be 0 for non-skip scoring coverage rows")
    skip_not_yet_listed_count = count_not_yet_listed(scoring_rows)
    atomic_write_csv(
        output_dir / "scoring_coverage.csv",
        pd.DataFrame(scoring_rows, columns=SCORING_COVERAGE_COLUMNS),
    )
    group_source = pd.DataFrame(trade_records(final_test_trades)) if final_test_trades else pd.DataFrame(validation_trades.get("baseline", []))
    group_stats, full_groups = build_exploratory_group_tables(group_source, min_trades=args.min_group_trades) if not group_source.empty else (pd.DataFrame(), pd.DataFrame())
    group_stats.to_csv(output_dir / "group_stats.csv", index=False)
    full_groups.to_csv(output_dir / "group_stats_full_8d.csv", index=False)

    production_config_hash_after = sha256_file(production_config_path) if production_config_path.exists() else None
    if production_config_hash_after != production_config_hash_before:
        raise RuntimeError("production config.yaml changed during validation; refusing to finalize artifacts")
    preflight_summary = preflight.get("summary", {})
    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "start": start.isoformat(),
        "end": end.isoformat(),
        "interval": args.interval,
        "binance_symbols": len(datasets),
        "okx_symbols": len(snapshot.get("okx", [])),
        "okx_symbols_evaluated": okx_symbols_evaluated,
        "candidate_count": len(candidates),
        "min_group_trades": args.min_group_trades,
        "bootstrap_iterations": args.bootstrap_iterations,
        "bootstrap_seed": args.seed,
        "base_config_sha256": strategy_hash(DEFAULT_CONFIG),
        "production_config_sha256_before": production_config_hash_before,
        "production_config_sha256_after": production_config_hash_after,
        "production_config_modified": False,
        "deployed": False,
        "arguments": vars(args),
        "execution_metadata": accounting_metadata,
        "coverage_gate": args._coverage_by_exchange,
        "coverage_semantics": COVERAGE_SEMANTICS,
        "coverage_semantics_authority": COVERAGE_SEMANTICS_AUTHORITY,
        "coverage_semantics_note": COVERAGE_SEMANTICS_NOTE,
        "l0_smoke": bool(args.smoke),
        "output_kind": "research_smoke" if args.smoke else "formal_validation",
        "account_verified": bool(not fold_metrics.empty and
                                  all(account_evidence_valid(row) for row in fold_metrics.to_dict("records"))),
        "prior_report": getattr(args, "_prior_report", None),
        "sample_authority": "exposed_historical_diagnostic" if getattr(args, "_prior_report", None) else "requires_independent_unexposed_oos_protocol",
        "test_summary": test_summary,
        "skips": {"not_yet_listed": skip_not_yet_listed_count},
        "preflight_summary": preflight_summary,
        "skip_not_yet_listed_count": skip_not_yet_listed_count,
        "would_reject_count": int(preflight_summary.get("would_reject", 0)),
    }
    apply_registry_manifest_fields(
        manifest,
        experiment_registry_id=getattr(args, "experiment_registry_id", None),
    )
    write_json(output_dir / "manifest.json", manifest)
    write_json(output_dir / "test_summary.json", test_summary)
    write_json(output_dir / "data_config_hashes.json", build_data_config_manifest(cache_dir, output_dir / "universe_snapshot.json", candidates))
    report_path = render_report(output_dir, manifest, fold_metrics, comparison, test_summary, group_stats)
    # Freeze artifact hashes after all report files are present.
    hashes = {str(path.relative_to(output_dir)): sha256_file(path) for path in sorted(output_dir.rglob("*")) if path.is_file()}
    write_json(output_dir / "artifact_hashes.json", hashes)
    write_run_progress(
        output_dir,
        phase="done",
        current_fold=None,
        completed_folds=[str(window["fold"]) for window in windows],
        elapsed_sec=time.time() - progress_started_at,
        skips_not_yet_listed=skip_not_yet_listed_count,
        identity=identity,
        completed_units=None,
    )
    print(f"验证完成: {report_path.resolve()}")
    return report_path


def main() -> None:
    try:
        run_validation(parse_args())
    except ResumeRejected as exc:
        code = emit_resume_rejection(str(exc))
        raise SystemExit(code) from exc


if __name__ == "__main__":
    main()
