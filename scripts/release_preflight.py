"""Offline, read-only deployment precondition check for the crypto-project release path.

This module never contacts a host, a registry, Docker or a notification channel,
and it never writes, rebuilds, repairs or overwrites anything. It validates a
declared release intent against local, offline-verifiable facts and reports
every mismatch as a diagnostic. A failed check is a stop condition: the operator
must resolve the cause, never "just rebuild".

Checks performed:

* the input source revision is a full 40-character SHA that exists in the
  candidate repository,
* the build context exists, carries the entries its build mode requires, is not
  stripped by its own ``.dockerignore``, and has provenance evidence tying it to
  that exact revision (a ``.codex-source-revision.json`` declaration or a git
  checkout at the revision),
* the dependency lock and the Compose override exist and match their declared
  SHA-256,
* the release is limited to Compose project ``crypto-project`` and service
  ``crypto-project``; the ``jindan-v1`` collector is a separate project and its
  Compose file is refused,
* the service's declared volumes are exactly the expected persistent state
  mounts and no repository source is mounted into the container,
* the observed running baseline matches the expected baseline, and the candidate
  image differs from it.

Run it as a dry run::

    python scripts/release_preflight.py --intent release-intent.json --repo-root .
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

SCHEMA_VERSION = 1
ALLOWED_COMPOSE_PROJECT = "crypto-project"
ALLOWED_COMPOSE_SERVICE = "crypto-project"
FORBIDDEN_COMPOSE_FILES = ("deploy/jindan-v1/compose.yml",)
COLLECTOR_SERVICE_NAMES = ("jindan-collector",)

REQUIRED_ENTRIES: dict[str, tuple[str, ...]] = {
    "incremental_web": ("app.py", "jindan_web.py", "public/site"),
    "full": ("Dockerfile", "sites/lianqi/package.json", "sites/lianqi/pnpm-lock.yaml"),
}
BASELINE_FIELDS = ("image_id", "code_fingerprint")

FULL_SHA = re.compile(r"^[0-9a-f]{40}$")
SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")
IMAGE_ID = re.compile(r"^sha256:[0-9a-f]{64}$")
FINGERPRINT = re.compile(r"^[0-9a-f]{16}$")

# Only durable state may be mounted into the application container. Anything
# else under /app would shadow image content with host source.
STATE_MOUNT_ROOTS = ("/app/.env", "/app/runtime", "/app/reports")


@dataclass(frozen=True)
class Failure:
    code: str
    message: str


@dataclass
class PreflightReport:
    failures: list[Failure] = field(default_factory=list)
    checks: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.failures

    def fail(self, code: str, message: str) -> None:
        self.failures.append(Failure(code=code, message=message))

    def render(self) -> str:
        if self.ok:
            return "release preflight: OK\n" + "".join(f"  checked: {item}\n" for item in self.checks)
        lines = ["release preflight: FAILED (stop; do not rebuild or overwrite source)"]
        for failure in self.failures:
            lines.append(f"  [{failure.code}] {failure.message}")
        return "\n".join(lines) + "\n"


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _require(container: Any, key: str, path: str, report: PreflightReport) -> Any:
    if not isinstance(container, dict) or key not in container or container[key] in (None, "", [], {}):
        report.fail("missing_field", f"missing required field: {path}")
        return None
    return container[key]


def _require_object(container: Any, key: str, path: str, report: PreflightReport) -> dict[str, Any] | None:
    """Require a declared object. An empty object is present, so inner checks can name the real gap."""
    if not isinstance(container, dict) or key not in container or container[key] is None:
        report.fail("missing_field", f"missing required field: {path}")
        return None
    value = container[key]
    if not isinstance(value, dict):
        report.fail("field_invalid", f"{path} must be an object, got {type(value).__name__}")
        return None
    return value


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _git(repo: Path, *args: str) -> tuple[int, str]:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return result.returncode, (result.stdout or result.stderr).strip()


def _dockerignore_matches(pattern: str, entry: str) -> bool:
    candidate = pattern.strip().rstrip("/")
    if not candidate:
        return False
    if candidate.startswith("/"):
        candidate = candidate[1:]
    if fnmatch.fnmatch(entry, candidate) or fnmatch.fnmatch(entry, candidate + "/*"):
        return True
    if entry == candidate or entry.startswith(candidate + "/"):
        return True
    if candidate.startswith("**/"):
        tail = candidate[3:]
        return (fnmatch.fnmatch(entry, tail) or entry.endswith("/" + tail)
                or fnmatch.fnmatch(Path(entry).name, tail))
    return False


def _dockerignore_excludes(context: Path, entry: str) -> bool:
    path = context / ".dockerignore"
    if not path.is_file():
        return False
    excluded = False
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        pattern = line[1:] if negated else line
        if _dockerignore_matches(pattern, entry):
            excluded = not negated
    return excluded


def _normalize_volume(entry: Any) -> str | None:
    if isinstance(entry, str):
        return entry.strip()
    if isinstance(entry, dict):
        source = entry.get("source")
        target = entry.get("target")
        if not isinstance(target, str):
            return None
        parts = [str(source)] if source else []
        parts.append(target)
        read_only = entry.get("read_only")
        if read_only:
            parts.append("ro")
        return ":".join(parts)
    return None


def _volume_target(normalized: str) -> str:
    parts = normalized.split(":")
    return parts[1] if len(parts) > 1 else ""


def _is_source_mount(normalized: str) -> bool:
    target = _volume_target(normalized).rstrip("/")
    if not target:
        return False
    if target == "/app":
        return True
    if any(target == root or target.startswith(root + "/") for root in STATE_MOUNT_ROOTS):
        return False
    return target.startswith("/app/")


def _load_compose(path: Path) -> dict[str, Any]:
    loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    return loaded if isinstance(loaded, dict) else {}


def _check_source_commit(intent: dict[str, Any], repo_root: Path, report: PreflightReport) -> None:
    source_commit = _require(intent, "source_commit", "source_commit", report)
    if source_commit is None:
        return
    if not isinstance(source_commit, str) or not FULL_SHA.match(source_commit):
        report.fail("source_commit_not_full_sha",
                    f"source_commit must be a full 40-character lowercase SHA, got {source_commit!r}")
        return
    code, _ = _git(repo_root, "cat-file", "-e", f"{source_commit}^{{commit}}")
    if code != 0:
        report.fail("source_commit_not_in_repo",
                    f"source_commit {source_commit} is not a commit in the candidate repository {repo_root}")
        return
    report.checks.append(f"source_commit {source_commit} present in the candidate repository")


def _check_build_context(intent: dict[str, Any], repo_root: Path, report: PreflightReport) -> Path | None:
    build_context = _require_object(intent, "build_context", "build_context", report)
    if build_context is None:
        return None
    raw_path = _require(build_context, "path", "build_context.path", report)
    mode = _require(build_context, "mode", "build_context.mode", report)
    if raw_path is None or mode is None:
        return None
    if mode not in REQUIRED_ENTRIES:
        report.fail("build_context_mode_unsupported",
                    f"build_context.mode must be one of {sorted(REQUIRED_ENTRIES)}, got {mode!r}")
        return None
    context = Path(str(raw_path))
    if not context.is_absolute():
        context = repo_root / context
    if not context.is_dir():
        report.fail("build_context_missing", f"build_context.path is not a directory: {context}")
        return None

    for entry in REQUIRED_ENTRIES[mode]:
        if not (context / entry).exists():
            report.fail("build_context_missing_entry",
                        f"build context {context} lacks required {mode} entry {entry!r}")
        elif _dockerignore_excludes(context, entry):
            report.fail("build_context_dockerignore_excludes_required_entry",
                        f"build context {context} .dockerignore excludes required entry {entry!r}")
    report.checks.append(f"build context {context} carries the {mode} entries")

    _check_provenance(context, str(intent.get("source_commit", "")), report)
    return context


def _check_provenance(context: Path, source_commit: str, report: PreflightReport) -> None:
    revision_file = context / ".codex-source-revision.json"
    if revision_file.exists():
        try:
            declared = _mapping(json.loads(revision_file.read_text(encoding="utf-8"))).get("commit")
        except (OSError, ValueError):
            report.fail("build_context_revision_unreadable",
                        f"build context {context} has an unreadable .codex-source-revision.json")
            return
        if declared != source_commit:
            report.fail("build_context_revision_mismatch",
                        f"build context {context} declares source revision {declared!r} but the release intent "
                        f"requires {source_commit!r}; this context is not a verified copy of the candidate")
            return
        report.checks.append("build context provenance matches the declared source revision")
        return
    if (context / ".git").exists():
        code, head = _git(context, "rev-parse", "HEAD")
        if code == 0 and head == source_commit:
            report.checks.append("build context git HEAD matches the declared source revision")
            return
        report.fail("build_context_revision_mismatch",
                    f"build context {context} is a git checkout at {head!r} but the release intent requires "
                    f"{source_commit!r}")
        return
    report.fail("build_context_provenance_unverified",
                f"build context {context} has no .codex-source-revision.json and no git checkout; its source "
                "revision cannot be verified offline")


def _check_hashed_file(container: Any, label: str, context: Path | None, report: PreflightReport) -> None:
    if container is None:
        return
    raw_path = _require(container, "path", f"{label}.path", report)
    declared = _require(container, "sha256", f"{label}.sha256", report)
    if raw_path is None or declared is None:
        return
    if context is None:
        return
    path = Path(str(raw_path))
    if not path.is_absolute():
        path = context / path
    if not path.is_file():
        report.fail(f"{label}_missing", f"{label}.path is not a file in the build context: {path}")
        return
    if not isinstance(declared, str) or not SHA256_HEX.match(declared):
        report.fail(f"{label}_sha256_invalid",
                    f"{label}.sha256 must be 64 lowercase hexadecimal characters, got {declared!r}")
        return
    actual = _sha256_file(path)
    if actual != declared:
        report.fail(f"{label}_sha256_mismatch",
                    f"{label} {path} has sha256 {actual} but the intent declares {declared}")
        return
    report.checks.append(f"{label} {path} matches its declared sha256")


def _check_compose(intent: dict[str, Any], context: Path | None, report: PreflightReport) -> None:
    compose = _require_object(intent, "compose", "compose", report)
    if compose is None:
        return
    project = _require(compose, "project", "compose.project", report)
    service = _require(compose, "service", "compose.service", report)
    files = _require(compose, "files", "compose.files", report)
    if project is not None and project != ALLOWED_COMPOSE_PROJECT:
        report.fail("compose_project_not_allowed",
                    f"compose.project must be {ALLOWED_COMPOSE_PROJECT!r}; {project!r} is refused "
                    "(the jindan-v1 collector is a separate project and must not be touched)")
    if service is not None and service != ALLOWED_COMPOSE_SERVICE:
        report.fail("compose_service_not_allowed",
                    f"compose.service must be {ALLOWED_COMPOSE_SERVICE!r}; {service!r} is refused")
    if project != ALLOWED_COMPOSE_PROJECT or service != ALLOWED_COMPOSE_SERVICE or context is None:
        return
    if not isinstance(files, list):
        return

    loaded: list[dict[str, Any]] = []
    for raw in files:
        relative = Path(str(raw)).as_posix()
        if relative in FORBIDDEN_COMPOSE_FILES or relative.endswith("jindan-v1/compose.yml"):
            report.fail("compose_file_forbidden",
                        f"compose.files must not include the collector project file {relative!r}")
            continue
        path = context / relative
        if not path.is_file():
            report.fail("compose_file_missing", f"compose file is missing from the build context: {path}")
            continue
        document = _load_compose(path)
        services = _mapping(document.get("services"))
        for name in COLLECTOR_SERVICE_NAMES:
            if name in services:
                report.fail("compose_collector_service_declared",
                            f"compose file {relative!r} declares the collector service {name!r}")
        loaded.append(document)

    merged: dict[str, Any] = {}
    for document in loaded:
        merged.update(_mapping(_mapping(document.get("services")).get(service)))
    if not merged:
        report.fail("compose_service_not_declared",
                    f"no listed compose file declares service {service!r}")
        return

    actual_volumes: list[str] = []
    for entry in merged.get("volumes") or []:
        normalized = _normalize_volume(entry)
        if normalized is None:
            report.fail("compose_volume_unreadable", f"compose service {service!r} has an unreadable volume {entry!r}")
            continue
        actual_volumes.append(normalized)
        if _is_source_mount(normalized):
            report.fail("compose_source_mount_forbidden",
                        f"compose service {service!r} mounts repository source into the container: {normalized!r}")

    expected_volumes = compose.get("expected_volumes")
    if expected_volumes is not None:
        if not isinstance(expected_volumes, list):
            report.fail("compose_expected_volumes_invalid", "compose.expected_volumes must be a list")
        elif sorted(str(item) for item in expected_volumes) != sorted(actual_volumes):
            report.fail("compose_volumes_mismatch",
                        f"compose service {service!r} declares volumes {sorted(actual_volumes)} but the intent "
                        f"expects {sorted(str(item) for item in expected_volumes)}")
    report.checks.append(f"compose project {project!r} service {service!r} verified offline")


def _check_baselines(intent: dict[str, Any], report: PreflightReport) -> None:
    expected = _require_object(intent, "expected_baseline", "expected_baseline", report)
    observed = _require_object(intent, "observed_baseline", "observed_baseline", report)
    if expected is None or observed is None:
        return
    if not isinstance(expected, dict) or not isinstance(observed, dict):
        report.fail("baseline_invalid", "expected_baseline and observed_baseline must be objects")
        return
    declared = {name: expected[name] for name in BASELINE_FIELDS if expected.get(name) not in (None, "")}
    if not declared:
        report.fail("baseline_missing",
                    f"expected_baseline must declare at least one of {list(BASELINE_FIELDS)}")
        return
    for name, value in declared.items():
        pattern = IMAGE_ID if name == "image_id" else FINGERPRINT
        if not isinstance(value, str) or not pattern.match(value):
            report.fail("baseline_field_invalid",
                        f"expected_baseline.{name} has an invalid format: {value!r}")
            continue
        seen = observed.get(name)
        if seen != value:
            report.fail("baseline_mismatch",
                        f"observed_baseline.{name} is {seen!r} but expected_baseline.{name} is {value!r}; "
                        "the running baseline drifted, so the release must stop")
    report.checks.append("observed running baseline matches the expected baseline")


def _check_candidate(intent: dict[str, Any], report: PreflightReport) -> None:
    candidate = _require_object(intent, "candidate", "candidate", report)
    if candidate is None:
        return
    image_id = _require(candidate, "image_id", "candidate.image_id", report)
    if image_id is None:
        return
    if not isinstance(image_id, str) or not IMAGE_ID.match(image_id):
        report.fail("candidate_image_id_invalid",
                    f"candidate.image_id must be sha256:<64 hex>, got {image_id!r}")
        return
    expected = _mapping(intent.get("expected_baseline")).get("image_id")
    if expected and image_id == expected:
        report.fail("candidate_equals_baseline",
                    f"candidate.image_id {image_id} is the running baseline; there is nothing to release")
        return
    report.checks.append(f"candidate image {image_id} differs from the running baseline")


def _check_manifest(intent: dict[str, Any], repo_root: Path, report: PreflightReport) -> None:
    manifest = intent.get("manifest")
    if manifest is None:
        return
    if not isinstance(manifest, dict):
        report.fail("manifest_invalid", "manifest must be an object with a path")
        return
    raw_path = _require(manifest, "path", "manifest.path", report)
    if raw_path is None:
        return
    path = Path(str(raw_path))
    if not path.is_absolute():
        path = repo_root / path
    if not path.is_file():
        report.fail("manifest_missing", f"manifest.path is not a file: {path}")
        return
    try:
        payload = _mapping(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        report.fail("manifest_unreadable", f"manifest {path} is not readable JSON")
        return
    if payload.get("source_commit") != intent.get("source_commit"):
        report.fail("manifest_source_mismatch",
                    f"manifest {path} records source_commit {payload.get('source_commit')!r} but the intent "
                    f"requires {intent.get('source_commit')!r}")
    recorded = _mapping(payload.get("current_baseline"))
    expected = _mapping(intent.get("expected_baseline"))
    for name in BASELINE_FIELDS:
        if expected.get(name) in (None, ""):
            continue
        if recorded.get(name) != expected.get(name):
            report.fail("manifest_baseline_mismatch",
                        f"manifest {path} records current_baseline.{name} {recorded.get(name)!r} but the intent "
                        f"expects {expected.get(name)!r}")
    report.checks.append(f"manifest {path} agrees with the release intent")


def run_preflight(intent: Any, *, repo_root: Path | str) -> PreflightReport:
    """Validate a declared release intent offline. Never writes and never contacts a host."""
    report = PreflightReport()
    if not isinstance(intent, dict):
        report.fail("intent_invalid", "the release intent must be a JSON object")
        return report
    root = Path(repo_root)
    schema_version = _require(intent, "schema_version", "schema_version", report)
    if schema_version is not None and schema_version != SCHEMA_VERSION:
        report.fail("schema_version_unsupported",
                    f"schema_version must be {SCHEMA_VERSION}, got {schema_version!r}")
        return report
    if not root.is_dir():
        report.fail("repo_root_missing", f"repo_root is not a directory: {root}")
        return report

    _check_source_commit(intent, root, report)
    context = _check_build_context(intent, root, report)
    _check_hashed_file(_require_object(intent, "dependency_lock", "dependency_lock", report),
                       "dependency_lock", context, report)
    _check_hashed_file(_require_object(intent, "override", "override", report),
                       "override", context, report)
    _check_compose(intent, context, report)
    _check_baselines(intent, report)
    _check_candidate(intent, report)
    _check_manifest(intent, root, report)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Offline crypto-project release precondition check (dry run).")
    parser.add_argument("--intent", required=True, help="path to the release intent JSON file")
    parser.add_argument("--repo-root", default=".", help="candidate repository root")
    arguments = parser.parse_args(argv)
    try:
        intent = json.loads(Path(arguments.intent).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"release preflight: FAILED (stop; do not rebuild or overwrite source)\n  [intent_unreadable] {error}")
        return 1
    report = run_preflight(intent, repo_root=arguments.repo_root)
    print(report.render(), end="")
    return 0 if report.ok else 1


if __name__ == "__main__":
    sys.exit(main())
