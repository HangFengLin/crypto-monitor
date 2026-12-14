"""Three-gate (三道门) promotion field validation — fail-closed.

The v0.2 spec requires four P1 registry fields before anything may enter
promotion (registry authority ``promotion_candidate``):

    gate1_verdict, gate2_path_evidence_ref, gate3_oos_window, drawdown_hard_caps

Boundary (spec §5.3): this module checks **structure and declared values only**.
It never invents research parameters (δ, ``n_min``, drawdown numbers), never
reads evidence bytes and never judges whether a study is good — those stay
review duties (docs/STRATEGY_VALIDATION.md「三道门」, experiments/registry/schema.md).
Every problem found is reported; an empty error list is the only accepted outcome,
so a missing, null, blank, mistyped or non-passing value can never slip through.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from datetime import date, datetime, timezone
from typing import Any

PROMOTION_GATE_FIELDS = (
    "gate1_verdict",
    "gate2_path_evidence_ref",
    "gate3_oos_window",
    "drawdown_hard_caps",
)

# 门① verdict vocabulary: only an explicit pass token opens promotion.
GATE1_PASS_VERDICTS = frozenset({"pass", "passed", "通过"})

# 门② evidence reference: repo evidence identity convention is path + sha256.
GATE2_KEYS = ("path", "sha256")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

# 门③ OOS window keys; interpreted as the half-open interval [start, end).
GATE3_KEYS = ("start", "end")
DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

# 永久曝光窗 2024-06-20 → 2026-06-20（含首尾整日）。新 OOS 不得与其有任何接触或重叠。
PERMANENT_EXPOSURE_START = datetime(2024, 6, 20, tzinfo=timezone.utc)
PERMANENT_EXPOSURE_END = datetime(2026, 6, 20, 23, 59, 59, 999999, tzinfo=timezone.utc)

# 三类回撤硬上限：单笔 / 日内 / 组合；每类必须同时给出数值与口径。
DRAWDOWN_CAP_KEYS = ("per_trade", "intraday", "portfolio")
CAP_KEYS = ("value", "basis")
# 日内切日时区必须显式声明（规格 §4.2 P2-2：UTC 或 UTC+8）。
# 词边界 + 合法偏移：拒绝 "outcome" / "dutch"（英文词内假匹配）与 "UTC+99" / "UTC+15"
# （非法偏移），同时兼容中文紧贴写法（如 "账户净值%，UTC+8切日"）。
#  - 有偏移时：偏移必须是 ±0..14（可带 :MM，MM 00–59），且其后不得紧跟字母/数字/冒号/符号；
#  - 无偏移时：UTC 之后不得紧跟字母/数字/冒号/正负号（否则视为写坏或写了非法偏移）。
TIMEZONE_RE = re.compile(
    r"(?<![A-Za-z])UTC(?:"
    r"[+-](?:0?[0-9]|1[0-4])(?::[0-5][0-9])?(?![A-Za-z0-9:+-])"
    r"|(?![A-Za-z0-9:+-])"
    r")",
    re.IGNORECASE,
)


class GateFieldError(ValueError):
    """Raised when a promotion gate field is missing or fails validation."""


def collect_gate_field_errors(fields: Mapping[str, Any]) -> list[str]:
    """Return every reason ``fields`` cannot enter promotion (empty = accepted).

    ``fields`` maps the four gate field names to their raw values; absent keys
    are reported as missing. This function never raises, so read-side callers
    may inspect historical rows without triggering a rejection.
    """
    if not isinstance(fields, Mapping):
        return ["promotion gate fields must be a mapping of field name to value"]
    errors: list[str] = []
    for name, checker in (
        ("gate1_verdict", _gate1_errors),
        ("gate2_path_evidence_ref", _gate2_errors),
        ("gate3_oos_window", _gate3_errors),
        ("drawdown_hard_caps", _drawdown_cap_errors),
    ):
        if name not in fields:
            errors.append(f"{name}: missing (required to enter promotion)")
            continue
        errors.extend(checker(fields[name]))
    return errors


def validate_promotion_gate_fields(fields: Mapping[str, Any]) -> None:
    """Raise :class:`GateFieldError` unless all four gate fields pass."""
    errors = collect_gate_field_errors(fields)
    if errors:
        raise GateFieldError("; ".join(errors))


def _gate1_errors(value: Any) -> list[str]:
    name = "gate1_verdict"
    if value is None:
        return [f"{name}: null (required to enter promotion)"]
    if not isinstance(value, str):
        return [f"{name}: must be a string, got {type(value).__name__}"]
    if not value.strip():
        return [f"{name}: blank (required to enter promotion)"]
    if value.strip().lower() not in GATE1_PASS_VERDICTS:
        allowed = " / ".join(sorted(GATE1_PASS_VERDICTS))
        return [f"{name}: {value!r} is not a passing verdict (allowed: {allowed})"]
    return []


def _gate2_errors(value: Any) -> list[str]:
    name = "gate2_path_evidence_ref"
    if value is None:
        return [f"{name}: null (required to enter promotion)"]
    if not isinstance(value, Mapping):
        return [f"{name}: must be an object with {', '.join(GATE2_KEYS)}, got {type(value).__name__}"]
    if not value:
        return [f"{name}: empty object (required to enter promotion)"]
    errors = _unknown_key_errors(name, value, GATE2_KEYS)
    path = value.get("path")
    if "path" not in value:
        errors.append(f"{name}.path: missing")
    elif not isinstance(path, str):
        errors.append(f"{name}.path: must be a string, got {type(path).__name__}")
    elif not path.strip():
        errors.append(f"{name}.path: blank")
    sha = value.get("sha256")
    if "sha256" not in value:
        errors.append(f"{name}.sha256: missing")
    elif not isinstance(sha, str):
        errors.append(f"{name}.sha256: must be a string, got {type(sha).__name__}")
    elif not SHA256_RE.match(sha.strip()):
        errors.append(f"{name}.sha256: must be 64 hex characters")
    return errors


def _gate3_errors(value: Any) -> list[str]:
    name = "gate3_oos_window"
    if value is None:
        return [f"{name}: null (required to enter promotion)"]
    if not isinstance(value, Mapping):
        return [f"{name}: must be an object with {', '.join(GATE3_KEYS)}, got {type(value).__name__}"]
    if not value:
        return [f"{name}: empty object (required to enter promotion)"]
    errors = _unknown_key_errors(name, value, GATE3_KEYS)
    instants: dict[str, datetime] = {}
    for key in GATE3_KEYS:
        raw = value.get(key)
        if key not in value:
            errors.append(f"{name}.{key}: missing")
            continue
        if not isinstance(raw, str):
            errors.append(f"{name}.{key}: must be a string, got {type(raw).__name__}")
            continue
        if not raw.strip():
            errors.append(f"{name}.{key}: blank")
            continue
        instant = _parse_instant(raw)
        if instant is None:
            errors.append(f"{name}.{key}: unparseable ISO date/datetime {raw!r}")
            continue
        instants[key] = instant
    if len(instants) != len(GATE3_KEYS):
        return errors
    start, end = instants["start"], instants["end"]
    if not start < end:
        errors.append(f"{name}: start must be strictly before end")
    if start <= PERMANENT_EXPOSURE_END and end >= PERMANENT_EXPOSURE_START:
        errors.append(
            f"{name}: overlaps the permanently exposed window "
            "2024-06-20→2026-06-20; a new OOS window must lie strictly outside it"
        )
    return errors


def _drawdown_cap_errors(value: Any) -> list[str]:
    name = "drawdown_hard_caps"
    if value is None:
        return [f"{name}: null (required to enter promotion)"]
    if not isinstance(value, Mapping):
        return [f"{name}: must be an object with {', '.join(DRAWDOWN_CAP_KEYS)}, got {type(value).__name__}"]
    if not value:
        return [f"{name}: empty object (required to enter promotion)"]
    errors = _unknown_key_errors(name, value, DRAWDOWN_CAP_KEYS)
    for cap_key in DRAWDOWN_CAP_KEYS:
        cap_name = f"{name}.{cap_key}"
        if cap_key not in value:
            errors.append(f"{cap_name}: missing (numeric cap and basis are both required)")
            continue
        cap = value[cap_key]
        if not isinstance(cap, Mapping):
            errors.append(f"{cap_name}: must be an object with {', '.join(CAP_KEYS)}, got {type(cap).__name__}")
            continue
        if not cap:
            errors.append(f"{cap_name}: empty object (numeric cap and basis are both required)")
            continue
        errors.extend(_unknown_key_errors(cap_name, cap, CAP_KEYS))
        if "value" not in cap:
            errors.append(f"{cap_name}.value: missing")
        else:
            errors.extend(_cap_value_errors(f"{cap_name}.value", cap["value"]))
        basis = cap.get("basis")
        if "basis" not in cap:
            errors.append(f"{cap_name}.basis: missing")
        elif not isinstance(basis, str):
            errors.append(f"{cap_name}.basis: must be a string, got {type(basis).__name__}")
        elif not basis.strip():
            errors.append(f"{cap_name}.basis: blank")
        elif cap_key == "intraday" and not TIMEZONE_RE.search(basis):
            errors.append(f"{cap_name}.basis: must declare the day-cut timezone (UTC or UTC+8)")
    return errors


def _cap_value_errors(name: str, value: Any) -> list[str]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return [f"{name}: must be a number, got {type(value).__name__}"]
    if not math.isfinite(float(value)):
        return [f"{name}: must be a finite number"]
    if float(value) <= 0:
        return [f"{name}: must be greater than 0"]
    return []


def _unknown_key_errors(name: str, value: Mapping[str, Any], allowed: tuple[str, ...]) -> list[str]:
    unknown = sorted(str(key) for key in value if key not in allowed)
    if not unknown:
        return []
    return [f"{name}: unexpected key(s) {', '.join(unknown)} (allowed: {', '.join(allowed)})"]


def _parse_instant(raw: str) -> datetime | None:
    text = raw.strip()
    if DATE_ONLY_RE.match(text):
        try:
            day = date.fromisoformat(text)
        except ValueError:
            return None
        return datetime(day.year, day.month, day.day, tzinfo=timezone.utc)
    normalized = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
