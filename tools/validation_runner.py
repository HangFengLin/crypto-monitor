"""Unified local validation runner with experiment registry bookkeeping.

Does not replace strategy_validation.py semantics. Non-smoke L1 runs require a
registry id before launch (B1). Runner never auto-writes promotion_candidate (B2).
Stage-2 backfill defaults to append-only without mutating manifest bytes (B3).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from tools import experiment_registry as registry

DEFAULT_DATA_WORKERS = 4
DEFAULT_EVALUATION_WORKERS = 4
MIN_AVAILABLE_MEMORY_GB = 6.0
MIN_FREE_DISK_GB = 30.0
MANIFEST_MUTATE_WHITELIST = frozenset({"experiment_registry_id", "registry_backfill"})


@dataclass
class InvokeResult:
    returncode: int
    report_dir: Path | None
    stdout: str
    stderr: str


@dataclass
class RunnerResult:
    exit_code: int
    experiment_id: str | None
    conclusion: str
    report_dir: Path | None = None


def generate_experiment_id() -> str | None:
    return registry.generate_experiment_id()


def build_strategy_validation_command(
    *,
    project_root: Path,
    experiment_registry_id: str,
    universe_snapshot: Path | None,
    account_contract: Path | None,
    start: str | None,
    end: str | None,
    seed: int | None,
    bootstrap_iterations: int | None,
    data_workers: int,
    evaluation_workers: int,
    data_executor: str,
    cache_dir: str,
    reports_dir: str,
    smoke: bool,
    extra_args: list[str],
    resume_dir: Path | str | None = None,
) -> list[str]:
    cmd = ["python3", "strategy_validation.py"]
    if universe_snapshot is not None:
        cmd.extend(["--universe-snapshot", str(universe_snapshot)])
    if account_contract is not None:
        cmd.extend(["--account-contract", str(account_contract)])
    if start:
        cmd.extend(["--start", start])
    if end:
        cmd.extend(["--end", end])
    if seed is not None:
        cmd.extend(["--seed", str(seed)])
    if bootstrap_iterations is not None:
        cmd.extend(["--bootstrap-iterations", str(bootstrap_iterations)])
    cmd.extend(
        [
            "--data-workers",
            str(data_workers),
            "--evaluation-workers",
            str(evaluation_workers),
            "--data-executor",
            data_executor,
            "--cache-dir",
            cache_dir,
            "--reports-dir",
            reports_dir,
            "--experiment-registry-id",
            experiment_registry_id,
        ]
    )
    if resume_dir:
        # Knife3 same-directory resume; not the whole-package replay tool.
        cmd.extend(["--resume-dir", str(resume_dir)])
    if smoke:
        cmd.append("--smoke")
    cmd.extend(extra_args)
    return cmd


def available_memory_gb() -> float | None:
    try:
        if sys.platform == "darwin":
            page_size = int(subprocess.check_output(["pagesize"], text=True).strip())
            vm = subprocess.check_output(["vm_stat"], text=True)
            free_pages = 0
            for line in vm.splitlines():
                if line.startswith("Pages free:") or line.startswith("Pages speculative:"):
                    free_pages += int(line.split(":")[1].strip().rstrip("."))
            return free_pages * page_size / (1024**3)
        meminfo = Path("/proc/meminfo")
        if meminfo.exists():
            data = meminfo.read_text(encoding="utf-8")
            for line in data.splitlines():
                if line.startswith("MemAvailable:"):
                    kb = int(line.split()[1])
                    return kb / (1024**2)
    except (OSError, ValueError, subprocess.CalledProcessError):
        return None
    return None


def free_disk_gb(path: Path) -> float | None:
    try:
        usage = shutil.disk_usage(path)
        return usage.free / (1024**3)
    except OSError:
        return None


def check_local_resources(project_root: Path) -> tuple[bool, str]:
    """Return (ok, message). Below suggested floors → reject for L1 runner."""
    mem = available_memory_gb()
    disk = free_disk_gb(project_root)
    problems: list[str] = []
    if mem is not None and mem < MIN_AVAILABLE_MEMORY_GB:
        problems.append(f"available memory {mem:.2f}GB < {MIN_AVAILABLE_MEMORY_GB}GB")
    if disk is not None and disk < MIN_FREE_DISK_GB:
        problems.append(f"free disk {disk:.2f}GB < {MIN_FREE_DISK_GB}GB")
    if problems:
        return False, "preflight_would_reject: " + "; ".join(problems)
    notes = []
    if mem is None:
        notes.append("memory probe unavailable")
    else:
        notes.append(f"available memory {mem:.2f}GB")
    if disk is None:
        notes.append("disk probe unavailable")
    else:
        notes.append(f"free disk {disk:.2f}GB")
    return True, "; ".join(notes)


def detect_overlap(reports_dir: Path, *, process_cmdline_probe: Callable[[], list[str]] | None = None) -> bool:
    """True when a non-smoke strategy_validation appears active or a write lock exists.

    Pure L0 / vectorbt_research command lines are ignored. Tests inject probes;
    production uses /proc or ``ps`` plus reports lock/pid files.
    """
    reports_dir = Path(reports_dir)
    for pattern in (
        "strategy_validation_*/.runner.lock",
        "strategy_validation_*/runner.pid",
        ".runner_lock_*/runner.pid",
    ):
        if any(reports_dir.glob(pattern)):
            return True
    lines = process_cmdline_probe() if process_cmdline_probe is not None else _default_process_cmdlines()
    for line in lines:
        if "strategy_validation" not in line:
            continue
        if "vectorbt_research" in line:
            continue
        if re.search(r"(^|\s)--smoke(\s|$)", line):
            continue
        return True
    return False


def _default_process_cmdlines() -> list[str]:
    lines: list[str] = []
    try:
        completed = subprocess.run(["ps", "-ax", "-o", "command="], check=False, capture_output=True, text=True)
        if completed.returncode == 0:
            lines.extend(completed.stdout.splitlines())
    except OSError:
        pass
    return lines


def classify_failure(returncode: int, stdout: str, stderr: str) -> str:
    blob = f"{stdout}\n{stderr}".lower()
    if "preflight" in blob:
        return "preflight_would_reject"
    if "coverage" in blob and ("incomplete" in blob or "reject" in blob):
        return "coverage_incomplete"
    if "funding" in blob:
        return "funding_incomplete"
    if returncode in {-9, 137} or "killed" in blob or "memoryerror" in blob or "oom" in blob:
        return "oom_or_killed"
    if returncode != 0:
        return "evaluation_error"
    return "unknown"


def archive_failure(
    *,
    project_root: Path,
    experiment_id: str,
    report_dir: Path | None,
    runner_excerpt: str,
    final_record: dict[str, Any],
) -> Path:
    if report_dir is not None and report_dir.exists():
        dest = report_dir
    else:
        dest = Path(project_root) / "reports" / "_failed" / experiment_id
        dest.mkdir(parents=True, exist_ok=True)
    (dest / "runner_excerpt.txt").write_text(runner_excerpt, encoding="utf-8")
    (dest / "registry_final.json").write_text(
        json.dumps(final_record, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return dest


def find_newest_report_dir(reports_dir: Path, *, smoke: bool) -> Path | None:
    prefix = "research_smoke_" if smoke else "strategy_validation_"
    if not reports_dir.exists():
        return None
    candidates = [path for path in reports_dir.iterdir() if path.is_dir() and path.name.startswith(prefix)]
    if not candidates:
        return None
    return max(candidates, key=lambda path: path.stat().st_mtime)


def invoke_strategy_validation(
    cmd: list[str],
    *,
    project_root: Path,
    reports_dir: Path,
    smoke: bool,
    heartbeat_path: Path | None = None,
) -> InvokeResult:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(project_root) + (os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else "")
    process = subprocess.Popen(
        cmd,
        cwd=str(project_root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    stdout_chunks: list[str] = []
    stderr_chunks: list[str] = []
    assert process.stdout is not None
    assert process.stderr is not None
    while True:
        out = process.stdout.readline()
        err = process.stderr.readline()
        if out:
            stdout_chunks.append(out)
        if err:
            stderr_chunks.append(err)
        if heartbeat_path is not None:
            report_dir = find_newest_report_dir(reports_dir, smoke=smoke)
            progress = None
            if report_dir is not None:
                progress_path = report_dir / "run_progress.json"
                if progress_path.exists():
                    progress = str(progress_path)
            heartbeat_path.parent.mkdir(parents=True, exist_ok=True)
            with heartbeat_path.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "ts": registry.utc_now_iso(),
                            "pid": process.pid,
                            "report_dir": str(report_dir) if report_dir else None,
                            "run_progress": progress,
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
        if process.poll() is not None and not out and not err:
            break
        time.sleep(0.05)
    remaining_out, remaining_err = process.communicate()
    if remaining_out:
        stdout_chunks.append(remaining_out)
    if remaining_err:
        stderr_chunks.append(remaining_err)
    stdout = "".join(stdout_chunks)
    stderr = "".join(stderr_chunks)
    report_dir = find_newest_report_dir(reports_dir, smoke=smoke)
    return InvokeResult(returncode=process.returncode or 0, report_dir=report_dir, stdout=stdout, stderr=stderr)


def _base_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Local validation runner with experiment registry")
    parser.add_argument("--universe-snapshot", default=None)
    parser.add_argument("--account-contract", default=None)
    parser.add_argument("--hypothesis", required=True, help="One-line hypothesis")
    parser.add_argument("--layer", choices=["L0", "L1"], required=True)
    parser.add_argument("--registry", default="experiments/registry/experiment_registry.jsonl")
    parser.add_argument("--project-root", default=None)
    parser.add_argument("--expect-universe-sha256", default=None)
    parser.add_argument("--expect-contract-sha256", default=None)
    parser.add_argument("--start", default=None)
    parser.add_argument("--end", default=None)
    parser.add_argument("--seed", type=int, default=20260620)
    parser.add_argument("--bootstrap-iterations", type=int, default=2000)
    parser.add_argument("--data-workers", type=int, default=DEFAULT_DATA_WORKERS)
    parser.add_argument("--evaluation-workers", type=int, default=DEFAULT_EVALUATION_WORKERS)
    parser.add_argument("--data-executor", choices=["process", "thread"], default="process")
    parser.add_argument("--cache-dir", default="runtime/backtest-data")
    parser.add_argument("--reports-dir", default="reports")
    parser.add_argument("--smoke", action="store_true")
    parser.add_argument("--attempt-index", type=int, default=1)
    parser.add_argument("--prior-exposure-note", default="")
    parser.add_argument("--parent-id", default=None)
    parser.add_argument(
        "--authority",
        default=None,
        help="Optional authority override; L0 must be research_only; L1 defaults to not_publishable",
    )
    parser.add_argument("--skip-resource-check", action="store_true")
    parser.add_argument("--allow-overlap", action="store_true")
    parser.add_argument("--overlap-detector", default="default", help="default|inject (tests)")
    parser.add_argument(
        "--resume-dir",
        default=None,
        help=(
            "Pass through to strategy_validation --resume-dir (knife3 same-directory unit resume). "
            "Does not create a new experiment_registry_id; reuses identity.experiment_registry_id. "
            "Not resume_strategy_validation.py (whole-package replay into a new directory)."
        ),
    )
    parser.add_argument("extra", nargs=argparse.REMAINDER, help="Extra args after -- passed through")
    return parser


def run_validation_local(
    argv: list[str] | None = None,
    *,
    overlap_detector: Callable[[Path], bool] | None = None,
) -> RunnerResult:
    parser = _base_parser()
    args = parser.parse_args(argv)
    project_root = Path(args.project_root).resolve() if args.project_root else Path.cwd().resolve()
    registry_path = Path(args.registry)
    if not registry_path.is_absolute():
        registry_path = project_root / registry_path
    reports_dir = Path(args.reports_dir)
    if not reports_dir.is_absolute():
        reports_dir = project_root / reports_dir
    universe_snapshot = Path(args.universe_snapshot) if args.universe_snapshot else None
    if universe_snapshot is not None and not universe_snapshot.is_absolute():
        universe_snapshot = project_root / universe_snapshot
    account_contract = Path(args.account_contract) if args.account_contract else None
    if account_contract is not None and not account_contract.is_absolute():
        account_contract = project_root / account_contract

    layer = args.layer
    smoke = bool(args.smoke)
    authority = args.authority or registry.default_authority(layer)

    # B2: the runner never writes a promotion row, whatever the gate fields say.
    # Checked before validate_authority so the reason stays unambiguous.
    if authority == registry.AUTHORITY_PROMOTION:
        return RunnerResult(
            exit_code=2,
            experiment_id=None,
            conclusion="registry_rejected: runner must not auto-write promotion_candidate",
        )

    try:
        registry.validate_authority(
            layer=layer,
            authority=authority,
            prior_exposure_note=args.prior_exposure_note,
        )
    except registry.RegistryRejected as exc:
        return RunnerResult(exit_code=2, experiment_id=None, conclusion=f"registry_rejected: {exc}")

    # B1: non-smoke L1 must obtain a registry id before launch.
    # Knife3 resume must reuse the original id — never mint a new registry row id.
    needs_hard_registry = layer == "L1" and not smoke
    resume_dir = Path(args.resume_dir) if getattr(args, "resume_dir", None) else None
    if resume_dir is not None and not resume_dir.is_absolute():
        resume_dir = project_root / resume_dir
    if resume_dir is not None:
        progress_path = resume_dir / "run_progress.json"
        if not progress_path.exists():
            return RunnerResult(
                exit_code=2,
                experiment_id=None,
                conclusion="resume rejected: missing run_progress.json",
            )
        try:
            progress_payload = json.loads(progress_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            return RunnerResult(
                exit_code=2,
                experiment_id=None,
                conclusion=f"resume rejected: unreadable run_progress.json: {exc}",
            )
        stored_identity = progress_payload.get("identity") if isinstance(progress_payload, dict) else None
        stored_id = None
        if isinstance(stored_identity, dict):
            stored_id = stored_identity.get("experiment_registry_id")
        if needs_hard_registry and not stored_id:
            return RunnerResult(
                exit_code=2,
                experiment_id=None,
                conclusion="resume rejected: L1 resume requires identity.experiment_registry_id",
            )
        experiment_id = str(stored_id) if stored_id else generate_experiment_id()
    else:
        experiment_id = generate_experiment_id() if needs_hard_registry or layer == "L0" else generate_experiment_id()
    if needs_hard_registry and not experiment_id:
        pending_fail = registry.make_record(
            experiment_id="exp_registry_rejected",
            hypothesis_one_liner=args.hypothesis,
            layer=layer,
            status="failed",
            authority=authority,
            conclusion="registry_rejected",
            prior_exposure_note=args.prior_exposure_note,
            attempt_index=args.attempt_index,
            parent_id=args.parent_id,
        )
        # Do not append a synthetic id unless generation failed after a real attempt.
        archive_failure(
            project_root=project_root,
            experiment_id="registry_rejected",
            report_dir=None,
            runner_excerpt="registry id generation failed",
            final_record=pending_fail,
        )
        return RunnerResult(exit_code=2, experiment_id=None, conclusion="registry_rejected")

    universe_sha = registry.sha256_file(universe_snapshot) if universe_snapshot and universe_snapshot.exists() else ""
    contract_payload: dict[str, Any] = {}
    contract_sha = ""
    if account_contract is not None and account_contract.exists():
        contract_sha = registry.sha256_file(account_contract)
        contract_payload = registry.load_json(account_contract)
    funding_digest = registry.funding_evidence_digest(contract_payload)

    print(f"universe_sha256={universe_sha}")
    print(f"contract_sha256={contract_sha}")
    print(f"funding_evidence_digest={funding_digest}")

    if args.expect_universe_sha256 and args.expect_universe_sha256 != universe_sha:
        return RunnerResult(
            exit_code=2,
            experiment_id=experiment_id,
            conclusion=f"universe sha mismatch: expected {args.expect_universe_sha256} got {universe_sha}",
        )
    if args.expect_contract_sha256 and args.expect_contract_sha256 != contract_sha:
        return RunnerResult(
            exit_code=2,
            experiment_id=experiment_id,
            conclusion=f"contract sha mismatch: expected {args.expect_contract_sha256} got {contract_sha}",
        )

    if needs_hard_registry and not account_contract:
        return RunnerResult(
            exit_code=2,
            experiment_id=experiment_id,
            conclusion="registry_rejected: L1 requires --account-contract",
        )

    if not args.skip_resource_check and needs_hard_registry:
        ok, message = check_local_resources(project_root)
        if not ok:
            return RunnerResult(exit_code=2, experiment_id=experiment_id, conclusion=message)

    if needs_hard_registry and not args.allow_overlap:
        detector = overlap_detector
        if detector is None:
            if args.overlap_detector == "inject":

                def _no_overlap(_path: Path) -> bool:
                    return False

                detector = _no_overlap
            else:
                detector = detect_overlap
        if detector(reports_dir):
            return RunnerResult(
                exit_code=2,
                experiment_id=experiment_id,
                conclusion="overlap: non-smoke strategy_validation already active",
            )

    cmd = build_strategy_validation_command(
        project_root=project_root,
        experiment_registry_id=experiment_id,
        universe_snapshot=universe_snapshot,
        account_contract=account_contract,
        start=args.start,
        end=args.end,
        seed=args.seed,
        bootstrap_iterations=args.bootstrap_iterations,
        data_workers=args.data_workers,
        evaluation_workers=args.evaluation_workers,
        data_executor=args.data_executor,
        cache_dir=args.cache_dir,
        reports_dir=str(Path(args.reports_dir)),
        smoke=smoke,
        extra_args=[item for item in (args.extra or []) if item != "--"],
        resume_dir=resume_dir,
    )
    command_text = " ".join(cmd)
    tree_sha = registry.code_tree_sha(project_root)

    pending = registry.make_record(
        experiment_id=experiment_id,
        hypothesis_one_liner=args.hypothesis,
        layer=layer,
        status="pending",
        authority=authority,
        code_tree_sha=tree_sha,
        universe_sha256=universe_sha,
        contract_sha256=contract_sha,
        funding_evidence_digest_value=funding_digest,
        command=command_text,
        start=args.start,
        end=args.end,
        seed=args.seed,
        bootstrap_iterations=args.bootstrap_iterations,
        data_workers=args.data_workers,
        evaluation_workers=args.evaluation_workers,
        data_executor=args.data_executor,
        attempt_index=args.attempt_index,
        prior_exposure_note=args.prior_exposure_note,
        parent_id=args.parent_id,
        registration_mode="normal",
    )
    if needs_hard_registry or True:
        # Always register when we have an id (L0 strongly recommended; L1 required).
        registry.append_record(registry_path, pending)

    running = {**pending, "status": "running", "recorded_at": registry.utc_now_iso()}
    registry.append_record(registry_path, running)

    lock_dir = reports_dir / f".runner_lock_{experiment_id}"
    lock_dir.mkdir(parents=True, exist_ok=True)
    (lock_dir / "runner.pid").write_text(str(os.getpid()), encoding="utf-8")
    heartbeat_buffer = lock_dir / "runner_heartbeat.log"
    heartbeat_text = ""

    try:
        invoke = invoke_strategy_validation(
            cmd,
            project_root=project_root,
            reports_dir=reports_dir,
            smoke=smoke,
            heartbeat_path=heartbeat_buffer,
        )
        if heartbeat_buffer.exists():
            heartbeat_text = heartbeat_buffer.read_text(encoding="utf-8")
    finally:
        shutil.rmtree(lock_dir, ignore_errors=True)

    report_dir = invoke.report_dir
    if report_dir is not None and heartbeat_text:
        dest_heartbeat = report_dir / "runner_heartbeat.log"
        dest_heartbeat.write_text(heartbeat_text, encoding="utf-8")

    if invoke.returncode != 0:
        reason = classify_failure(invoke.returncode, invoke.stdout, invoke.stderr)
        failed = {
            **running,
            "status": "failed",
            "recorded_at": registry.utc_now_iso(),
            "conclusion": reason,
            "report_dir": str(report_dir) if report_dir else None,
        }
        registry.append_record(registry_path, failed)
        if report_dir is not None:
            registry.write_sidecar(report_dir, failed)
        archive_failure(
            project_root=project_root,
            experiment_id=experiment_id,
            report_dir=report_dir,
            runner_excerpt=(invoke.stdout + "\n" + invoke.stderr)[-8000:],
            final_record=failed,
        )
        return RunnerResult(exit_code=invoke.returncode or 1, experiment_id=experiment_id, conclusion=reason, report_dir=report_dir)

    manifest_path = report_dir / "manifest.json" if report_dir else None
    if report_dir is None or manifest_path is None or not manifest_path.exists():
        reason = "evaluation_error"
        failed = {
            **running,
            "status": "failed",
            "recorded_at": registry.utc_now_iso(),
            "conclusion": reason,
            "report_dir": str(report_dir) if report_dir else None,
        }
        registry.append_record(registry_path, failed)
        return RunnerResult(exit_code=1, experiment_id=experiment_id, conclusion=reason, report_dir=report_dir)

    if report_dir is not None:
        hb = report_dir / "runner_heartbeat.log"
        if not hb.exists():
            hb.write_text(f"completed {registry.utc_now_iso()}\n", encoding="utf-8")

    succeeded = {
        **running,
        "status": "succeeded",
        "recorded_at": registry.utc_now_iso(),
        "conclusion": "ok",
        "report_dir": str(report_dir),
        "manifest_path": str(manifest_path),
        "authority": authority,
    }
    registry.append_record(registry_path, succeeded)
    registry.write_sidecar(report_dir, succeeded)
    return RunnerResult(exit_code=0, experiment_id=experiment_id, conclusion="ok", report_dir=report_dir)


def backfill_registry(
    *,
    report_dir: Path,
    registry_path: Path,
    hypothesis_one_liner: str,
    attempt_index: int,
    prior_exposure_note: str,
    universe_snapshot: Path | None = None,
    account_contract: Path | None = None,
    mutate_manifest: bool = False,
    experiment_id: str | None = None,
    start: str | None = None,
    end: str | None = None,
    seed: int | None = None,
    bootstrap_iterations: int | None = None,
    code_tree_sha: str = "",
) -> dict[str, Any]:
    """Stage-2 backfill. Default: append JSONL + sidecar only; do not mutate manifest.

    ``--mutate-manifest`` requires explicit owner authorization; only whitelist fields
    may be added to manifest.json.
    """
    report_dir = Path(report_dir)
    manifest_path = report_dir / "manifest.json"
    if not manifest_path.exists():
        raise FileNotFoundError(f"manifest missing: {manifest_path}")
    before_sha = registry.sha256_file(manifest_path)
    manifest = registry.load_json(manifest_path)

    universe_sha = ""
    contract_sha = ""
    funding_digest = ""
    if universe_snapshot and Path(universe_snapshot).exists():
        universe_sha = registry.sha256_file(universe_snapshot)
    contract_payload: dict[str, Any] = {}
    if account_contract and Path(account_contract).exists():
        contract_sha = registry.sha256_file(account_contract)
        contract_payload = registry.load_json(account_contract)
        funding_digest = registry.funding_evidence_digest(contract_payload)

    exp_id = experiment_id or registry.generate_experiment_id()
    after_sha = before_sha
    mutated = False
    if mutate_manifest:
        # Owner-authorized path only: add whitelist fields, nothing else.
        updated = dict(manifest)
        updated["experiment_registry_id"] = exp_id
        updated["registry_backfill"] = True
        extra = set(updated) - set(manifest)
        if not extra <= MANIFEST_MUTATE_WHITELIST:
            raise registry.RegistryRejected(f"manifest mutate whitelist violated: {extra}")
        for key in list(updated):
            if key in manifest and updated[key] != manifest[key] and key not in MANIFEST_MUTATE_WHITELIST:
                raise registry.RegistryRejected(f"refusing to change existing field: {key}")
        manifest_path.write_text(
            json.dumps(updated, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        after_sha = registry.sha256_file(manifest_path)
        mutated = True

    record = registry.make_record(
        experiment_id=exp_id,
        hypothesis_one_liner=hypothesis_one_liner,
        layer="L1",
        status="succeeded",
        authority=registry.AUTHORITY_L1_DEFAULT,
        code_tree_sha=code_tree_sha,
        universe_sha256=universe_sha,
        contract_sha256=contract_sha,
        funding_evidence_digest_value=funding_digest,
        command="backfill",
        start=start or str(manifest.get("start") or ""),
        end=end or str(manifest.get("end") or ""),
        seed=seed if seed is not None else manifest.get("bootstrap_seed"),
        bootstrap_iterations=(
            bootstrap_iterations
            if bootstrap_iterations is not None
            else manifest.get("bootstrap_iterations")
        ),
        report_dir=str(report_dir),
        conclusion="backfill sample; not strategy validity proof",
        attempt_index=attempt_index,
        prior_exposure_note=prior_exposure_note,
        manifest_path=str(manifest_path),
        registration_mode="backfill",
        manifest_sha256=before_sha,
        manifest_mutated=mutated,
        manifest_sha256_before=before_sha if mutated else None,
        manifest_sha256_after=after_sha if mutated else None,
    )
    registry.append_record(registry_path, record)
    registry.write_sidecar(report_dir, record)
    return record


def _backfill_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Backfill experiment registry for an existing L1 report. "
            "Default does not mutate manifest bytes. "
            "--mutate-manifest requires explicit owner authorization."
        )
    )
    parser.add_argument("--report-dir", required=True)
    parser.add_argument("--registry", default="experiments/registry/experiment_registry.jsonl")
    parser.add_argument("--hypothesis", required=True)
    parser.add_argument("--attempt-index", type=int, required=True)
    parser.add_argument("--prior-exposure-note", required=True)
    parser.add_argument("--universe-snapshot", default=None)
    parser.add_argument("--account-contract", default=None)
    parser.add_argument(
        "--mutate-manifest",
        action="store_true",
        help="Owner-authorized only: add experiment_registry_id (+ optional registry_backfill) to manifest",
    )
    parser.add_argument("--project-root", default=None)
    args = parser.parse_args(argv)
    project_root = Path(args.project_root).resolve() if args.project_root else Path.cwd().resolve()
    registry_path = Path(args.registry)
    if not registry_path.is_absolute():
        registry_path = project_root / registry_path
    universe = Path(args.universe_snapshot) if args.universe_snapshot else None
    if universe is not None and not universe.is_absolute():
        universe = project_root / universe
    contract = Path(args.account_contract) if args.account_contract else None
    if contract is not None and not contract.is_absolute():
        contract = project_root / contract
    record = backfill_registry(
        report_dir=Path(args.report_dir),
        registry_path=registry_path,
        hypothesis_one_liner=args.hypothesis,
        attempt_index=args.attempt_index,
        prior_exposure_note=args.prior_exposure_note,
        universe_snapshot=universe,
        account_contract=contract,
        mutate_manifest=bool(args.mutate_manifest),
        code_tree_sha=registry.code_tree_sha(project_root),
    )
    print(json.dumps({"id": record["id"], "manifest_mutated": record["manifest_mutated"]}, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "backfill":
        return _backfill_main(argv[1:])
    result = run_validation_local(argv)
    if result.experiment_id:
        print(f"experiment_registry_id={result.experiment_id}")
    print(f"conclusion={result.conclusion}")
    return result.exit_code


if __name__ == "__main__":
    raise SystemExit(main())
