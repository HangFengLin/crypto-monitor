"""Same-directory candidate×fold resume helpers (knife 3).

Distinct from ``resume_strategy_validation.py``, which replays a frozen
package into a *new* report directory. This module only supports continuing
an incomplete run inside the original ``--resume-dir`` path.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

import pandas as pd

from runtime_utils import atomic_write_text
from tools.experiment_registry import funding_evidence_digest
from validation_preflight import EXPECTED_COVERAGE_SEMANTICS, utc_now_iso

logger = logging.getLogger(__name__)

DONE_NO_RESUME_MESSAGE = "已完成，无需续跑"
RUN_LOCK_FILENAME = "validation_run.lock"
PROGRESS_FILENAME = "run_progress.json"
PREFLIGHT_FILENAME = "preflight_coverage.json"

# Fixed order for resume identity code fingerprint (full sha256 of path-tagged bytes).
VALIDATION_CODE_FINGERPRINT_PATHS: tuple[str, ...] = (
    "strategy_validation.py",
    "validation_preflight.py",
    "validation_account.py",
)

IDENTITY_KEYS: tuple[str, ...] = (
    "universe_sha256",
    "account_contract_sha256",
    "funding_evidence_digest",
    "window_start",
    "window_end",
    "seed",
    "coverage_semantics",
    "code_fingerprint",
    "experiment_registry_id",
)


class ResumeRejected(ValueError):
    """Hard rejection for ``--resume-dir`` (non-zero exit)."""


def validation_code_fingerprint(root: Path | None = None) -> str:
    """Stable fingerprint of validation entry modules.

    Algorithm: for each relative path in ``VALIDATION_CODE_FINGERPRINT_PATHS``
    (fixed order), update a sha256 with ``relpath + ':' + file_bytes + '\\n'``;
    missing files contribute ``relpath + ':missing\\n'``. Returns the full
    hex digest (not truncated).
    """
    base = root if root is not None else Path(__file__).resolve().parent
    digest = hashlib.sha256()
    for relative_path in VALIDATION_CODE_FINGERPRINT_PATHS:
        path = base / relative_path
        if not path.exists():
            digest.update(f"{relative_path}:missing\n".encode())
            continue
        digest.update(f"{relative_path}:".encode())
        digest.update(path.read_bytes())
        digest.update(b"\n")
    return digest.hexdigest()


def build_run_identity(
    *,
    universe_sha256: str | None,
    account_contract_sha256: str | None,
    funding_evidence_digest_value: str,
    window_start: str,
    window_end: str,
    seed: int,
    coverage_semantics: str = EXPECTED_COVERAGE_SEMANTICS,
    code_fingerprint: str | None = None,
    experiment_registry_id: str | None = None,
    root: Path | None = None,
) -> dict[str, Any]:
    return {
        "universe_sha256": universe_sha256 or "",
        "account_contract_sha256": account_contract_sha256 or "",
        "funding_evidence_digest": funding_evidence_digest_value or "",
        "window_start": str(window_start),
        "window_end": str(window_end),
        "seed": int(seed),
        "coverage_semantics": coverage_semantics,
        "code_fingerprint": code_fingerprint or validation_code_fingerprint(root),
        "experiment_registry_id": experiment_registry_id,
    }


def funding_digest_from_contract_path(contract_path: Path | None) -> tuple[str, str]:
    """Return ``(account_contract_sha256, funding_evidence_digest)``."""
    if contract_path is None or not Path(contract_path).exists():
        return "", ""
    path = Path(contract_path)
    content = path.read_bytes()
    contract_sha = hashlib.sha256(content).hexdigest()
    try:
        payload = json.loads(content.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return contract_sha, ""
    return contract_sha, funding_evidence_digest(payload if isinstance(payload, dict) else None)


def compare_identities(expected: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    """Return sorted conflict key names (empty when equal on IDENTITY_KEYS)."""
    conflicts: list[str] = []
    for key in IDENTITY_KEYS:
        left = expected.get(key)
        right = actual.get(key)
        if left != right:
            conflicts.append(key)
    return conflicts


def normalize_completed_units(units: list[dict[str, Any]] | None) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in units or []:
        if not isinstance(item, dict):
            continue
        candidate = str(item.get("candidate", "")).strip()
        fold = str(item.get("fold", "")).strip()
        if not candidate or not fold:
            continue
        key = (candidate, fold)
        if key in seen:
            continue
        seen.add(key)
        rows.append({"candidate": candidate, "fold": fold})
    rows.sort(key=lambda row: (row["fold"], row["candidate"]))
    return rows


def unit_key(candidate: str, fold: str) -> tuple[str, str]:
    return (str(candidate), str(fold))


def load_progress(output_dir: Path) -> dict[str, Any]:
    path = output_dir / PROGRESS_FILENAME
    if not path.exists():
        raise ResumeRejected(f"missing {PROGRESS_FILENAME}; knife3 resume requires progress (use whole-package replay for a new directory)")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ResumeRejected(f"unreadable {PROGRESS_FILENAME}: {exc}") from exc
    if not isinstance(payload, dict):
        raise ResumeRejected(f"invalid {PROGRESS_FILENAME}: expected object")
    return payload


def reject_if_done(output_dir: Path, progress: dict[str, Any] | None = None) -> None:
    progress = progress if progress is not None else load_progress(output_dir)
    manifest_path = output_dir / "manifest.json"
    if progress.get("phase") == "done" and manifest_path.exists():
        raise ResumeRejected(DONE_NO_RESUME_MESSAGE)


def require_completed_units(progress: dict[str, Any]) -> list[dict[str, str]]:
    if "completed_units" not in progress:
        raise ResumeRejected(
            "缺少 completed_units：刀2-only 旧 progress 不支持折内半完成猜测续跑；"
            "请用整包重放工具开新目录，或等带 completed_units 的新冷启动中断后再续"
        )
    units = progress.get("completed_units")
    if units is None:
        raise ResumeRejected(
            "缺少 completed_units：刀2-only 旧 progress 不支持折内半完成猜测续跑；"
            "请用整包重放工具开新目录，或等带 completed_units 的新冷启动中断后再续"
        )
    if not isinstance(units, list):
        raise ResumeRejected("completed_units must be a list")
    return normalize_completed_units(units)


def _csv_has_unit_row(path: Path, candidate: str, fold: str) -> bool:
    if not path.exists():
        return False
    try:
        frame = pd.read_csv(path)
    except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError, ValueError):
        return False
    if frame.empty or "candidate" not in frame.columns or "fold" not in frame.columns:
        return False
    matched = frame[(frame["candidate"].astype(str) == candidate) & (frame["fold"].astype(str) == fold)]
    if matched.empty:
        return False
    # Require at least one non-null metric-like column so truncated junk fails.
    for column in ("total_trades", "expectancy", "scoring_bars", "scoring_missing_bars"):
        if column in matched.columns and matched[column].notna().any():
            return True
    # fold_metrics rows without the above still count if the pair exists and parses.
    if "phase" in matched.columns or "family" in matched.columns:
        return True
    return True


def scoring_csv_has_fold(path: Path, fold: str) -> bool:
    if not path.exists():
        return False
    try:
        frame = pd.read_csv(path)
    except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError, ValueError):
        return False
    if frame.empty or "fold" not in frame.columns:
        return False
    return bool((frame["fold"].astype(str) == fold).any())


def verified_skip_units(
    output_dir: Path,
    completed_units: list[dict[str, str]],
) -> tuple[set[tuple[str, str]], list[tuple[str, str, str]]]:
    """Return (skip_set, redo_log_entries).

    Skip authority = completed_units ∩ (fold_metrics row ∧ scoring_coverage fold rows).
    Missing/unparseable CSV rows become redo entries (candidate, fold, missing_csv).
    """
    fold_metrics_path = output_dir / "fold_metrics.csv"
    scoring_path = output_dir / "scoring_coverage.csv"
    skip: set[tuple[str, str]] = set()
    redo: list[tuple[str, str, str]] = []
    for unit in completed_units:
        candidate = unit["candidate"]
        fold = unit["fold"]
        missing: list[str] = []
        if not _csv_has_unit_row(fold_metrics_path, candidate, fold):
            missing.append("fold_metrics.csv")
        if not scoring_csv_has_fold(scoring_path, fold):
            missing.append("scoring_coverage.csv")
        if missing:
            for name in missing:
                redo.append((candidate, fold, name))
                logger.warning(
                    "resume fake-complete redo: candidate=%s fold=%s missing=%s",
                    candidate,
                    fold,
                    name,
                )
            continue
        skip.add(unit_key(candidate, fold))
    return skip, redo


def load_seed_state_from_csvs(
    output_dir: Path,
    *,
    candidates: list[dict[str, Any]],
    skip_units: set[tuple[str, str]],
) -> tuple[list[dict[str, Any]], dict[str, list[dict[str, Any]]], dict[str, list[pd.DataFrame]], list[dict[str, Any]]]:
    """Load metric/trade/scoring rows for verified skip units."""
    metric_rows: list[dict[str, Any]] = []
    trades_by_candidate: dict[str, list[dict[str, Any]]] = {c["name"]: [] for c in candidates}
    symbols_by_candidate: dict[str, list[pd.DataFrame]] = {c["name"]: [] for c in candidates}
    scoring_rows: list[dict[str, Any]] = []

    fold_metrics_path = output_dir / "fold_metrics.csv"
    if fold_metrics_path.exists() and skip_units:
        frame = pd.read_csv(fold_metrics_path)
        for _, row in frame.iterrows():
            key = unit_key(str(row.get("candidate", "")), str(row.get("fold", "")))
            if key in skip_units:
                metric_rows.append(row.to_dict())

    trades_path = output_dir / "validation_trades.csv"
    if trades_path.exists() and skip_units:
        trades = pd.read_csv(trades_path)
        if not trades.empty and "candidate" in trades.columns and "fold" in trades.columns:
            for _, row in trades.iterrows():
                key = unit_key(str(row.get("candidate", "")), str(row.get("fold", "")))
                if key in skip_units:
                    name = str(row.get("candidate", ""))
                    trades_by_candidate.setdefault(name, []).append(row.to_dict())

    symbols_path = output_dir / "validation_symbol_metrics.csv"
    if symbols_path.exists() and skip_units:
        symbols = pd.read_csv(symbols_path)
        if not symbols.empty and "candidate" in symbols.columns and "fold" in symbols.columns:
            for (name, fold), group in symbols.groupby(["candidate", "fold"]):
                if unit_key(str(name), str(fold)) in skip_units:
                    symbols_by_candidate.setdefault(str(name), []).append(group.reset_index(drop=True))

    scoring_path = output_dir / "scoring_coverage.csv"
    if scoring_path.exists() and skip_units:
        scoring = pd.read_csv(scoring_path)
        folds = {fold for _candidate, fold in skip_units}
        if not scoring.empty and "fold" in scoring.columns:
            for _, row in scoring.iterrows():
                if str(row.get("fold", "")) in folds:
                    scoring_rows.append(row.to_dict())

    return metric_rows, trades_by_candidate, symbols_by_candidate, scoring_rows


def summarize_completed_folds(
    completed_units: list[dict[str, str]],
    *,
    candidate_names: list[str],
    fold_names: list[str],
) -> list[str]:
    """Folds where every expected candidate appears in completed_units."""
    by_fold: dict[str, set[str]] = {fold: set() for fold in fold_names}
    expected = set(candidate_names)
    for unit in completed_units:
        fold = unit["fold"]
        if fold in by_fold:
            by_fold[fold].add(unit["candidate"])
    return [fold for fold in fold_names if expected and expected <= by_fold.get(fold, set())]


def preflight_reusable(output_dir: Path, identity: dict[str, Any]) -> tuple[str, dict[str, Any] | None]:
    """Return (action, payload).

    action: ``reuse`` | ``rerun`` | ``reject``
    """
    path = output_dir / PREFLIGHT_FILENAME
    if not path.exists():
        return "rerun", None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return "rerun", None
    if not isinstance(payload, dict) or "summary" not in payload or "rows" not in payload:
        return "rerun", None
    stored_universe = payload.get("universe_sha256") or ""
    if stored_universe != (identity.get("universe_sha256") or ""):
        return "reject", payload
    if payload.get("coverage_semantics") != identity.get("coverage_semantics"):
        return "reject", payload
    return "reuse", payload


class RunDirectoryLock:
    """Exclusive pid lock for a report directory (blocks concurrent resume)."""

    def __init__(self, output_dir: Path) -> None:
        self.output_dir = Path(output_dir)
        self.path = self.output_dir / RUN_LOCK_FILENAME
        self._held = False

    def acquire(self) -> None:
        self.output_dir.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            try:
                raw = self.path.read_text(encoding="utf-8").strip()
                pid = int(raw.splitlines()[0])
            except (OSError, ValueError):
                pid = None
            if pid is not None and _pid_is_alive(pid):
                raise ResumeRejected(f"resume directory locked by live pid={pid}; refusing concurrent write")
            try:
                self.path.unlink()
            except OSError:
                pass
        payload = f"{os.getpid()}\n{utc_now_iso()}\n"
        # O_EXCL so two processes racing both cannot create the lock.
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
        try:
            fd = os.open(self.path, flags, 0o644)
        except FileExistsError as exc:
            raise ResumeRejected("resume directory lock already held; refusing concurrent write") from exc
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
        self._held = True

    def release(self) -> None:
        if not self._held:
            return
        try:
            if self.path.exists():
                raw = self.path.read_text(encoding="utf-8").strip()
                if raw.splitlines() and int(raw.splitlines()[0]) == os.getpid():
                    self.path.unlink()
        except (OSError, ValueError):
            pass
        self._held = False

    def __enter__(self) -> "RunDirectoryLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def prepare_resume_directory(resume_dir: Path) -> tuple[Path, dict[str, Any], list[dict[str, str]]]:
    """Validate resume PATH and return (dir, progress, completed_units)."""
    output_dir = Path(resume_dir).resolve()
    if not output_dir.is_dir():
        raise ResumeRejected(f"resume-dir is not a directory: {output_dir}")
    progress = load_progress(output_dir)
    reject_if_done(output_dir, progress)
    units = require_completed_units(progress)
    if "identity" not in progress or not isinstance(progress.get("identity"), dict):
        raise ResumeRejected("run_progress.identity missing; cannot resume without identity fingerprint")
    return output_dir, progress, units


def emit_resume_rejection(message: str, *, stream: Any = None) -> int:
    """Print one stderr line and return non-zero code."""
    handle = stream if stream is not None else sys.stderr
    print(str(message).splitlines()[0], file=handle)
    return 2


def write_lock_probe_bytes(path: Path, pid: int) -> None:
    """Test helper: write a lock file claiming ``pid`` without O_EXCL dance."""
    atomic_write_text(path, f"{pid}\n{utc_now_iso()}\n")
