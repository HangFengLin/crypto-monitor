"""Read-only public settlement evidence, separate from immutable legacy caches.

OKX funding-rate archives carry only ``instrument_name,funding_rate,funding_time``
and expose no mark price, so ``collect_okx_funding`` reconstructs the settlement
mark price from the public mark-price candle whose ``ts`` equals the settlement
instant. The recorded ``mark_price`` is therefore the **open of the confirmed
mark-price candle at the settlement instant** — a reconstruction published as
``mark_price_field="open_at_settlement"`` — and **not** a native ``markPrice``
field of the funding-rate endpoint. No interpolation, no neighbouring-bar
fallback, no traded/index price and no other venue is ever used.
"""
from __future__ import annotations

import json
import math
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from typing import Any

OKX_FUNDING_EVIDENCE_SOURCE = (
    "OKX funding-rate archives /api/v5/public/funding-rate-history "
    "+ /api/v5/market/history-mark-price-candles"
)
OKX_MARK_PRICE_FIELD = "open_at_settlement"
OKX_MARK_PRICE_NOTE = (
    "reconstructed from the open of the confirmed mark-price candle at the settlement instant; "
    "not a native funding-rate markPrice field"
)
OKX_MARK_PRICE_BAR_MS = {
    "1H": 3_600_000,
    "2H": 7_200_000,
    "4H": 14_400_000,
    "6H": 21_600_000,
    "12H": 43_200_000,
    "1D": 86_400_000,
}
DEFAULT_MARK_PRICE_MAX_PAGES = 200


def public_funding_page(symbol, start, end, limit):
    query = urllib.parse.urlencode({"symbol": symbol, "startTime": start,
                                   "endTime": end, "limit": limit})
    url = "https://fapi.binance.com/fapi/v1/fundingRate?" + query
    for attempt in range(3):
        try:
            with urllib.request.urlopen(url, timeout=12) as response:
                return json.load(response)
        except (OSError, ValueError):
            if attempt == 2:
                raise
            time.sleep(.25 * (attempt + 1))


def collect_funding(symbol, start, end, *, provider=public_funding_page,
                    limit=1000, max_pages=30):
    """Collect [start,end); incomplete evidence never becomes zero funding."""
    if not isinstance(start, int) or not isinstance(end, int) or start >= end:
        raise ValueError("invalid funding interval")
    if not isinstance(limit, int) or not 1 <= limit <= 1000 or max_pages < 1:
        raise ValueError("invalid pagination budget")
    cursor = start
    records, raw_records, gaps = [], [], []
    exhausted = False
    pages = 0
    for _ in range(max_pages):
        batch = provider(symbol, cursor, end - 1, limit)
        pages += 1
        if not isinstance(batch, list):
            raise ValueError("funding response must be a list")
        if not batch:
            exhausted = True
            break
        timestamps = [int(item["fundingTime"]) for item in batch]
        if timestamps[0] < cursor or any(b <= a for a, b in zip(timestamps, timestamps[1:])):
            raise ValueError("funding pagination must advance strictly")
        raw_records.extend(batch)
        for item, timestamp in zip(batch, timestamps):
            if not start <= timestamp < end:
                continue
            try:
                rate = float(item["fundingRate"])
                mark = float(item["markPrice"])
                if not math.isfinite(rate) or not math.isfinite(mark) or mark <= 0:
                    raise ValueError("invalid mark/rate")
                records.append({"time": timestamp, "rate": rate, "mark_price": mark})
            except (KeyError, TypeError, ValueError):
                gaps.append({"time": timestamp, "reason": "invalid_settlement"})
        cursor = timestamps[-1] + 1
        if len(batch) < limit or cursor >= end:
            exhausted = True
            break
    return {"symbol": symbol, "exchange": "binance", "market": "linear_perpetual",
            "source": "Binance /fapi/v1/fundingRate",
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
            "start": start, "end": end, "complete": exhausted and not gaps,
            "incomplete_reason": None if exhausted else "page_budget_exhausted",
            "records": records, "raw_records": raw_records, "gaps": gaps,
            "pages": pages}


def _ms_to_utc(value: int) -> datetime:
    """Convert epoch milliseconds to an aware datetime for the public fetchers."""
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc)


def _okx_funding_provider(inst_id, start, end, *, max_pages=None):
    """Default funding source: official monthly archives plus the public REST tail.

    The frozen ``inst_id`` is passed straight through; it is never rebuilt from
    the symbol. Archive retrieval is not paginated, so one provider call covers
    the requested window and reports itself exhausted.
    """
    from historical_market_data import fetch_okx_funding_history

    rows = fetch_okx_funding_history(inst_id, _ms_to_utc(start), _ms_to_utc(end))
    return {"rows": rows, "pages": 1, "exhausted": True}


def _okx_mark_price_provider(inst_id, start, end, *, bar="4H", max_pages=None):
    """Default mark source: confirmed public history mark-price candles."""
    from historical_market_data import fetch_okx_mark_price_candles

    stats: dict[str, Any] = {}
    rows = fetch_okx_mark_price_candles(
        inst_id,
        _ms_to_utc(start),
        _ms_to_utc(end),
        bar=bar,
        max_pages=DEFAULT_MARK_PRICE_MAX_PAGES if max_pages is None else max_pages,
        include_unconfirmed=True,
        page_stats=stats,
    )
    return {"rows": rows, "pages": int(stats.get("pages", 0)), "exhausted": bool(stats.get("exhausted", False))}


def _provider_rows(result: Any, name: str) -> list[Any]:
    rows = result.get("rows") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        raise ValueError(f"{name} provider must expose a row list")
    return rows


def _provider_pages(result: dict[str, Any], name: str) -> int:
    value = result.get("pages")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} provider must report an integer page count")
    return value


def _provider_exhausted(result: dict[str, Any], name: str) -> bool:
    value = result.get("exhausted")
    if not isinstance(value, bool):
        raise ValueError(f"{name} provider must report pagination coverage as a bool")
    return value


def _okx_settlement_time(row: dict[str, Any]) -> int | None:
    for key in ("fundingTime", "timestamp"):
        if key in row:
            try:
                return int(row[key])
            except (TypeError, ValueError):
                return None
    return None


def _okx_settlement_rate(row: dict[str, Any]) -> Any:
    for key in ("fundingRate", "funding_rate"):
        if key in row:
            return row[key]
    return None


def collect_okx_funding(symbol, inst_id, start, end, *, funding_provider=None, mark_price_provider=None,
                        max_pages=None, mark_price_max_pages=DEFAULT_MARK_PRICE_MAX_PAGES, bar="4H"):
    """Collect OKX [start,end) settlement evidence with a reconstructed mark price.

    ``symbol`` must be the frozen universe symbol and ``inst_id`` the frozen
    ``okx_inst_id`` binding; neither is derived from the other. ``mark_price(T)``
    is the open of the confirmed mark-price candle whose ``ts`` equals the
    settlement instant ``T`` — a reconstruction, not a native funding-rate
    ``markPrice`` field. Settlements that are not on the ``bar`` grid, that have
    no candle, that are unconfirmed, or that carry an invalid rate/mark become
    gaps and force ``complete=false``; nothing is interpolated or zero-filled.

    Providers return ``{"rows": [...], "pages": int, "exhausted": bool}``. The
    defaults wrap ``historical_market_data`` and are imported lazily so tests
    never touch the network.
    """
    if isinstance(start, bool) or isinstance(end, bool) or not isinstance(start, int) or not isinstance(end, int) or start >= end:
        raise ValueError("invalid funding interval")
    if not isinstance(symbol, str) or not symbol or not isinstance(inst_id, str) or not inst_id:
        raise ValueError("frozen symbol and inst_id bindings are required")
    if bar not in OKX_MARK_PRICE_BAR_MS:
        raise ValueError(f"unsupported mark price bar: {bar}")
    for budget in (max_pages, mark_price_max_pages):
        if budget is not None and (isinstance(budget, bool) or not isinstance(budget, int) or budget < 1):
            raise ValueError("invalid pagination budget")

    funding_source = _okx_funding_provider if funding_provider is None else funding_provider
    mark_source = _okx_mark_price_provider if mark_price_provider is None else mark_price_provider
    funding_result = funding_source(inst_id, start, end, max_pages=max_pages)
    mark_result = mark_source(inst_id, start, end, bar=bar, max_pages=mark_price_max_pages)
    funding_rows = _provider_rows(funding_result, "funding")
    mark_rows = _provider_rows(mark_result, "mark price")
    funding_pages = _provider_pages(funding_result, "funding")
    mark_pages = _provider_pages(mark_result, "mark price")
    funding_exhausted = _provider_exhausted(funding_result, "funding")
    mark_exhausted = _provider_exhausted(mark_result, "mark price")

    gaps: list[dict[str, Any]] = []
    settlements: list[tuple[int, dict[str, Any]]] = []
    previous: int | None = None
    for row in funding_rows:
        if not isinstance(row, dict):
            raise ValueError("funding rows must be objects")
        timestamp = _okx_settlement_time(row)
        if timestamp is None:
            gaps.append({"time": None, "reason": "invalid_settlement"})
            continue
        if previous is not None and timestamp <= previous:
            raise ValueError("funding pagination must advance strictly")
        previous = timestamp
        settlements.append((timestamp, row))

    mark_index: dict[int, dict[str, Any]] = {}
    for row in mark_rows:
        if not isinstance(row, dict):
            raise ValueError("mark price rows must be objects")
        try:
            mark_index[int(row["timestamp"])] = row
        except (KeyError, TypeError, ValueError):
            raise ValueError("mark price rows must expose an integer timestamp") from None

    step = OKX_MARK_PRICE_BAR_MS[bar]
    records: list[dict[str, Any]] = []
    raw_records: list[dict[str, Any]] = []
    for timestamp, row in settlements:
        if not start <= timestamp < end:
            continue
        if timestamp % step:
            gaps.append({"time": timestamp, "reason": "settlement_not_on_mark_bar_grid"})
            continue
        raw_rate = _okx_settlement_rate(row)
        try:
            rate = float(raw_rate)
        except (TypeError, ValueError):
            gaps.append({"time": timestamp, "reason": "invalid_settlement"})
            continue
        if not math.isfinite(rate):
            gaps.append({"time": timestamp, "reason": "invalid_settlement"})
            continue
        candle = mark_index.get(timestamp)
        if candle is None:
            gaps.append({"time": timestamp, "reason": "missing_mark_price"})
            continue
        if str(candle.get("confirm")) != "1":
            gaps.append({"time": timestamp, "reason": "unconfirmed_mark_price"})
            continue
        try:
            mark = float(candle["open"])
        except (KeyError, TypeError, ValueError):
            gaps.append({"time": timestamp, "reason": "invalid_mark_price"})
            continue
        if not math.isfinite(mark) or mark <= 0:
            gaps.append({"time": timestamp, "reason": "invalid_mark_price"})
            continue
        records.append({"time": timestamp, "rate": rate, "mark_price": mark})
        raw_records.append({"fundingTime": timestamp, "fundingRate": raw_rate, "markPrice": mark,
                            "instId": inst_id, "source": row.get("source")})

    complete = funding_exhausted and mark_exhausted and not gaps
    if not funding_exhausted:
        incomplete_reason = "page_budget_exhausted"
    elif not mark_exhausted:
        incomplete_reason = "mark_price_page_budget_exhausted"
    elif gaps:
        incomplete_reason = "gaps_present"
    else:
        incomplete_reason = None
    mark_sources = sorted({str(row.get("source")) for row in mark_rows if row.get("source")})
    return {"symbol": symbol, "inst_id": inst_id, "exchange": "okx", "market": "linear_perpetual",
            "source": OKX_FUNDING_EVIDENCE_SOURCE,
            "retrieved_at": datetime.now(timezone.utc).isoformat(),
            "start": start, "end": end, "complete": complete,
            "incomplete_reason": incomplete_reason,
            "records": records, "raw_records": raw_records, "gaps": gaps,
            "pages": {"funding": funding_pages, "mark_price": mark_pages},
            "mark_price_bar": bar, "mark_price_field": OKX_MARK_PRICE_FIELD,
            "mark_price_source": "+".join(mark_sources) or "okx_history_mark_price_candles",
            "mark_price_note": OKX_MARK_PRICE_NOTE}
