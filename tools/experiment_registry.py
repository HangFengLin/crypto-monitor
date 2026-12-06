"""Append-only experiment registry (JSONL) helpers for P1 validation runs."""

from __future__ import annotations

import hashlib
import json
import secrets
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

AUTHORITY_L0 = "research_only"
AUTHORITY_L1_DEFAULT = "not_publishable"
AUTHORITY_PROMOTION = "promotion_candidate"
VALID_STATUSES = frozenset({"pending", "running", "succeeded", "failed", "aborted"})
VALID_LAYERS = frozenset({"L0", "L1"})
VALID_REGISTRATION_MODES = frozenset({"normal", "backfill"})
FAILURE_REASON_CODES = frozenset(
    {
        "preflight_would_reject",
        "coverage_incomplete",
        "funding_incomplete",
        "oom_or_killed",
        "evaluation_error",
        "registry_rejected",
        "unknown",
    }
)


class RegistryRejected(ValueError):
    """Raised when a registry write or authority choice is refused."""


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def utc_compact() -> str:
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def generate_experiment_id(*, short: str | None = None) -> str:
    token = short or secrets.token_hex(2)
    return f"exp_{utc_compact()}_{token}"


def funding_evidence_digest(contract: dict[str, Any] | None) -> str:
    """Digest of contract funding_evidence bindings.

    Algorithm (fixed): collect path+sha256 bindings, sort by ``(exchange, symbol)``,
    concatenate UTF-8 lines ``exchange\\tsymbol\\tsha256\\n``, then sha256 the body.
    Empty when there are no bindings.
    """
    if not contract:
        return ""
    evidence = contract.get("funding_evidence")
    if not isinstance(evidence, dict) or not evidence:
        return ""
    rows: list[tuple[str, str, str]] = []
    for exchange, bindings in evidence.items():
        if not isinstance(bindings, dict):
            continue
        for symbol, binding in bindings.items():
            if not isinstance(binding, dict):
                continue
            sha = binding.get("sha256")
            if not sha:
                continue
            rows.append((str(exchange), str(symbol), str(sha)))
    if not rows:
        return ""
    rows.sort(key=lambda item: (item[0], item[1]))
    body = "".join(f"{exchange}\t{symbol}\t{sha}\n" for exchange, symbol, sha in rows)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def validate_authority(
    *,
    layer: str,
    authority: str,
    prior_exposure_note: str | None = None,
) -> None:
    if layer not in VALID_LAYERS:
        raise RegistryRejected(f"unsupported layer: {layer}")
    if layer == "L0":
        if authority != AUTHORITY_L0:
            raise RegistryRejected("L0 authority must be research_only")
        return
    if authority == AUTHORITY_L0:
        raise RegistryRejected("L1 authority must not be research_only")
    if authority == AUTHORITY_PROMOTION:
        if not (prior_exposure_note or "").strip():
            raise RegistryRejected("promotion_candidate requires non-empty prior_exposure_note")
        return
    if authority != AUTHORITY_L1_DEFAULT:
        raise RegistryRejected(f"unsupported L1 authority: {authority}")


def default_authority(layer: str) -> str:
    if layer == "L0":
        return AUTHORITY_L0
    return AUTHORITY_L1_DEFAULT


def make_record(
    *,
    experiment_id: str,
    hypothesis_one_liner: str,
    layer: str,
    status: str,
    authority: str | None = None,
    code_tree_sha: str = "",
    universe_sha256: str = "",
    contract_sha256: str = "",
    funding_evidence_digest_value: str = "",
    command: str = "",
    start: str | None = None,
    end: str | None = None,
    seed: int | None = None,
    bootstrap_iterations: int | None = None,
    data_workers: int | None = None,
    evaluation_workers: int | None = None,
    data_executor: str | None = None,
    report_dir: str | None = None,
    conclusion: str = "",
    attempt_index: int = 1,
    prior_exposure_note: str = "",
    manifest_path: str | None = None,
    parent_id: str | None = None,
    registration_mode: str = "normal",
    manifest_sha256: str | None = None,
    manifest_mutated: bool = False,
    manifest_sha256_before: str | None = None,
    manifest_sha256_after: str | None = None,
    created_at: str | None = None,
    recorded_at: str | None = None,
) -> dict[str, Any]:
    if status not in VALID_STATUSES:
        raise RegistryRejected(f"unsupported status: {status}")
    if registration_mode not in VALID_REGISTRATION_MODES:
        raise RegistryRejected(f"unsupported registration_mode: {registration_mode}")
    resolved_authority = authority if authority is not None else default_authority(layer)
    validate_authority(
        layer=layer,
        authority=resolved_authority,
        prior_exposure_note=prior_exposure_note,
    )
    now = recorded_at or utc_now_iso()
    return {
        "id": experiment_id,
        "created_at": created_at or now,
        "recorded_at": now,
        "hypothesis_one_liner": hypothesis_one_liner,
        "layer": layer,
        "code_tree_sha": code_tree_sha,
        "universe_sha256": universe_sha256,
        "contract_sha256": contract_sha256,
        "funding_evidence_digest": funding_evidence_digest_value,
        "command": command,
        "start": start,
        "end": end,
        "seed": seed,
        "bootstrap_iterations": bootstrap_iterations,
        "data_workers": data_workers,
        "evaluation_workers": evaluation_workers,
        "data_executor": data_executor,
        "report_dir": report_dir,
        "status": status,
        "conclusion": conclusion,
        "attempt_index": attempt_index,
        "prior_exposure_note": prior_exposure_note,
        "authority": resolved_authority,
        "manifest_path": manifest_path,
        "parent_id": parent_id,
        "registration_mode": registration_mode,
        "manifest_sha256": manifest_sha256,
        "manifest_mutated": bool(manifest_mutated),
        "manifest_sha256_before": manifest_sha256_before,
        "manifest_sha256_after": manifest_sha256_after,
    }


def append_record(registry_path: Path, record: dict[str, Any]) -> None:
    """Append one JSONL row. Never rewrite historical lines."""
    registry_path = Path(registry_path)
    registry_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, sort_keys=True)
    with registry_path.open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def iter_records(registry_path: Path) -> list[dict[str, Any]]:
    path = Path(registry_path)
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rows.append(json.loads(line))
    return rows


def latest_record(registry_path: Path, experiment_id: str) -> dict[str, Any] | None:
    latest: dict[str, Any] | None = None
    for row in iter_records(registry_path):
        if row.get("id") == experiment_id:
            latest = row
    return latest


def write_sidecar(report_dir: Path, record: dict[str, Any]) -> Path:
    report_dir = Path(report_dir)
    report_dir.mkdir(parents=True, exist_ok=True)
    path = report_dir / "registry_record.json"
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def is_formal_conclusion(
    *,
    experiment_registry_id: str | None,
    registry_path: Path,
    registry_missing: bool | None,
) -> bool:
    """Formal conclusion iff id present, latest status succeeded, and not registry_missing."""
    if not experiment_registry_id:
        return False
    if registry_missing is True:
        return False
    latest = latest_record(registry_path, experiment_registry_id)
    if latest is None:
        return False
    return latest.get("status") == "succeeded"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_json(path: Path) -> dict[str, Any]:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def code_tree_sha(project_root: Path) -> str:
    """Best-effort HEAD sha; empty string when unavailable."""
    git_head = Path(project_root) / ".git" / "HEAD"
    try:
        import subprocess

        completed = subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=str(project_root),
            check=False,
            capture_output=True,
            text=True,
        )
        if completed.returncode == 0:
            return completed.stdout.strip()
    except OSError:
        pass
    if git_head.exists():
        return git_head.read_text(encoding="utf-8").strip()
    return ""
