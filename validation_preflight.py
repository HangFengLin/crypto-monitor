"""Shared fold-symbol classification and scoring-coverage helpers (knives 1+2).

Preflight and the account evaluation loop must call the same
``classify_fold_symbol`` / ``scoring_coverage_ok`` function objects. Skip and
reject decisions are never duplicated as separate if-chains.
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

import pandas as pd

from runtime_utils import atomic_write_text

FoldSymbolClass = Literal["full", "listing_first_bar", "skip_not_yet_listed", "would_reject"]
EXPECTED_COVERAGE_SEMANTICS = "per_symbol_listing_first_bar"
SKIP_REASON_NOT_YET_LISTED = "not_yet_listed"
REASON_MISSING_FIRST_BAR = "missing_or_unparseable_first_bar"
REASON_SCORING_GAP = "scoring_gap"

PROGRESS_PHASES = frozenset({"evaluating", "finalizing", "failed", "done"})


def resolve_first_bar_ms(rows: list[dict[str, Any]] | None) -> int | None:
    """Resolve first real bar open_time with the same path as PR #8.

    Returns ``None`` when bars are missing or any open_time is unparseable /
    non-finite. Callers must treat ``None`` as ``would_reject``, never as skip.
    """
    if not rows:
        return None
    times: list[int] = []
    for bar in rows:
        try:
            value = int(bar["open_time"])
        except (KeyError, TypeError, ValueError):
            return None
        if isinstance(value, bool) or not math.isfinite(value):
            return None
        times.append(value)
    if not times:
        return None
    return min(times)


def classify_fold_symbol(
    first_bar: int | float | None,
    score_start: int | float,
    score_end: int | float,
) -> FoldSymbolClass:
    """Classify one symbol against a fold scoring window ``[score_start, score_end)``.

    Public classes match the preflight JSON schema. Missing / non-finite
    ``first_bar`` yields ``would_reject`` (never ``skip_not_yet_listed``).
    """
    if (
        first_bar is None
        or isinstance(first_bar, bool)
        or not isinstance(first_bar, (int, float))
        or not math.isfinite(first_bar)
    ):
        return "would_reject"
    first = int(first_bar)
    start = int(score_start)
    end = int(score_end)
    if first >= end:
        return "skip_not_yet_listed"
    if first <= start:
        return "full"
    return "listing_first_bar"


def scoring_coverage_ok(
    eff_start: int,
    score_end: int,
    bars: list[dict[str, Any]],
    step: int,
) -> bool:
    """Continuous per-symbol scoring coverage from ``eff_start`` to ``score_end``.

    This is the single implementation used by both preflight and the account
    scoring path; do not copy the predicate elsewhere.
    """
    selected = [bar for bar in bars if eff_start <= int(bar["open_time"]) < score_end]
    if not selected:
        return False
    if int(selected[0]["open_time"]) != eff_start:
        return False
    if int(selected[-1]["close_time"]) + 1 != score_end:
        return False
    if len(selected) * step != score_end - eff_start:
        return False
    return True


def check_coverage_semantics_consistency(coverage_semantics: str) -> list[str]:
    """Return named conflicts when the frozen semantics constant drifts."""
    conflicts: list[str] = []
    if coverage_semantics != EXPECTED_COVERAGE_SEMANTICS:
        conflicts.append(
            f"coverage_semantics={coverage_semantics!r} != {EXPECTED_COVERAGE_SEMANTICS!r}"
        )
    return conflicts


def skip_scoring_row(
    *,
    exchange: str,
    symbol: str,
    score_end: int,
    coverage_semantics: str,
) -> dict[str, Any]:
    """Explicit scoring audit row for ``skip_not_yet_listed`` (proposal A / B1)."""
    return dict(
        exchange=exchange,
        symbol=symbol,
        scoring_start=score_end,
        scoring_end=score_end,
        scoring_expected_bars=0,
        scoring_bars=0,
        scoring_missing_bars=0,
        coverage_semantics=coverage_semantics,
        skip_reason=SKIP_REASON_NOT_YET_LISTED,
    )


def atomic_write_json(path: Path, payload: Any) -> None:
    atomic_write_text(
        path,
        json.dumps(payload, ensure_ascii=False, indent=2, default=str, allow_nan=False) + "\n",
    )


def atomic_write_csv(path: Path, frame: pd.DataFrame) -> None:
    atomic_write_text(path, frame.to_csv(index=False))


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def write_run_progress(
    output_dir: Path,
    *,
    phase: str,
    current_fold: str | None,
    completed_folds: list[str],
    elapsed_sec: float,
    skips_not_yet_listed: int,
    last_error: str | None = None,
) -> dict[str, Any]:
    """Atomically refresh ``run_progress.json``. ``promotion_authority`` is always false."""
    if phase not in PROGRESS_PHASES:
        raise ValueError(f"unsupported run_progress phase: {phase}")
    payload = {
        "phase": phase,
        "promotion_authority": False,
        "current_fold": current_fold,
        "completed_folds": list(completed_folds),
        "elapsed_sec": float(elapsed_sec),
        "skips": {"not_yet_listed": int(skips_not_yet_listed)},
        "last_error": last_error,
        "updated_at": utc_now_iso(),
    }
    atomic_write_json(output_dir / "run_progress.json", payload)
    return payload


def count_not_yet_listed(scoring_rows: list[dict[str, Any]]) -> int:
    return sum(1 for row in scoring_rows if row.get("skip_reason") == SKIP_REASON_NOT_YET_LISTED)


def classify_symbol_for_window(
    bars: list[dict[str, Any]] | None,
    score_start: int,
    score_end: int,
    step: int,
) -> tuple[FoldSymbolClass, int | None, str | None]:
    """Classify one symbol and optionally upgrade coverage failures to would_reject."""
    first_bar = resolve_first_bar_ms(bars)
    classification = classify_fold_symbol(first_bar, score_start, score_end)
    if classification == "would_reject":
        return classification, first_bar, REASON_MISSING_FIRST_BAR
    if classification == "skip_not_yet_listed":
        return classification, first_bar, None
    assert first_bar is not None
    eff_start = max(int(score_start), int(first_bar))
    if not scoring_coverage_ok(eff_start, int(score_end), bars or [], step):
        return "would_reject", first_bar, REASON_SCORING_GAP
    return classification, first_bar, None


def run_coverage_preflight(
    datasets_by_exchange: dict[str, dict[str, list[dict[str, Any]]]],
    windows: list[dict[str, Any]],
    *,
    step: int,
    output_dir: Path,
    coverage_semantics: str,
    universe_sha256: str | None = None,
    write_csv: bool = True,
) -> dict[str, Any]:
    """Write ``preflight_coverage.json`` for every (fold, exchange, symbol)."""
    conflicts = check_coverage_semantics_consistency(coverage_semantics)
    if conflicts:
        raise ValueError("coverage_semantics conflicts: " + "; ".join(conflicts))

    rows: list[dict[str, Any]] = []
    summary = {
        "full": 0,
        "listing_first_bar": 0,
        "skip_not_yet_listed": 0,
        "would_reject": 0,
    }
    for window in windows:
        fold = str(window["fold"])
        # Walk-forward windows already expose the scoring half-open interval as
        # validation_start/validation_end; do not invent a second window.
        score_start = int(pd.Timestamp(window["validation_start"]).timestamp() * 1000)
        score_end = int(pd.Timestamp(window["validation_end"]).timestamp() * 1000)
        for exchange, datasets in datasets_by_exchange.items():
            for symbol in sorted(datasets):
                classification, first_bar, reason = classify_symbol_for_window(
                    datasets[symbol], score_start, score_end, step
                )
                summary[classification] = summary.get(classification, 0) + 1
                rows.append(
                    {
                        "fold": fold,
                        "exchange": exchange,
                        "symbol": symbol,
                        "score_start": score_start,
                        "score_end": score_end,
                        "first_bar": first_bar,
                        "class": classification,
                        "reason": reason,
                    }
                )

    payload = {
        "coverage_semantics": coverage_semantics,
        "created_at": utc_now_iso(),
        "universe_sha256": universe_sha256,
        "rows": rows,
        "summary": summary,
    }
    atomic_write_json(output_dir / "preflight_coverage.json", payload)
    if write_csv:
        atomic_write_csv(output_dir / "preflight_coverage.csv", pd.DataFrame(rows))
    return payload
