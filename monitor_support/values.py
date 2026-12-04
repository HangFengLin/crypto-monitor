"""Numeric conversion shared by market data, alert text and ledger projections."""

from __future__ import annotations

from typing import Any


def parse_float(value: Any) -> float | None:
    if value in ("", None):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None
