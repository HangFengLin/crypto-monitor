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

PROVENANCE_KINDS = ("git_checkout", "export_directory")
GENERATED_POLICIES = ("hashed", "rebuilt_from_verified_source")
TEMPLATE_RECORD_STATUSES = ("TEMPLATE_UNFILLED", "TEMPLATE", "PLACEHOLDER")
# Top-level fields a manifest must actually carry before it can be used as evidence.
MANIFEST_EVIDENCE_FIELDS = (
    "source_commit",
    "image_id",
    "image_created",
    "code_fingerprint",
    "dependency_lock_path",
    "dependency_lock_sha256",
    "compose_project",
    "compose_service",
    "compose_config_hash",
    "override_path",
    "override_sha256",
)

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
    verified_paths: list[str] = field(default_factory=list)
    generated_paths: list[str] = field(default_factory=list)
    verified_against: str | None = None

    @property
    def ok(self) -> bool:
        return not self.failures

    def fail(self, code: str, message: str) -> None:
        self.failures.append(Failure(code=code, message=message))

    def _scope_lines(self) -> list[str]:
        against = self.verified_against or "no verified source commit"
        lines = [f"  content-verified paths (byte-compared with {against}): {sorted(set(self.verified_paths))}"]
        lines.append(f"  generated/excluded paths (NOT content-verified): {sorted(set(self.generated_paths))}")
        lines.append("  NOTE: the compared set is not a proof that every build input is verified;")
        lines.append("        generated/excluded paths are outside the compared set.")
        lines.append("  NOTE: a passing preflight is not release authorization; deploy_vps.sh has no built-in gate,")
        lines.append("        so the release gate is still procedural and remains a release blocker.")
        return lines

    def render(self) -> str:
        if self.ok:
            return ("release preflight: OK\n"
                    + "".join(f"  checked: {item}\n" for item in self.checks)
                    + "\n".join(self._scope_lines()) + "\n")
        lines = ["release preflight: FAILED (stop; do not rebuild or overwrite source)"]
        for failure in self.failures:
            lines.append(f"  [{failure.code}] {failure.message}")
        lines.extend(self._scope_lines())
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


def _git_bytes(repo: Path, *args: str) -> tuple[int, bytes]:
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    return result.returncode, result.stdout


def _relative_to_context(context: Path, raw: str) -> str | None:
    path = Path(raw)
    if not path.is_absolute():
        return path.as_posix()
    try:
        return path.resolve().relative_to(context.resolve()).as_posix()
    except ValueError:
        return None


def _under_any(relative: str, prefixes) -> bool:
    return any(relative == prefix or relative.startswith(prefix + "/") for prefix in prefixes)


def _declared_input_paths(intent: dict[str, Any], mode: str, generated: set[str]) -> list[str]:
    """Every build input that must be content-verified, excluding declared generated products."""
    raw: list[str] = list(REQUIRED_ENTRIES.get(mode, ()))
    for label in ("dependency_lock", "override"):
        declared = _mapping(intent.get(label)).get("path")
        if isinstance(declared, str) and declared.strip():
            raw.append(declared)
    raw.extend(_recover_file_entries(_mapping(intent.get("compose")).get("files")))
    context = intent.get("build_context")
    ordered: list[str] = []
    for item in raw:
        relative = _relative_to_context(Path(str(_mapping(context).get("path", "."))), item)
        if relative is None or _under_any(relative, generated) or relative in ordered:
            continue
        ordered.append(relative)
    return ordered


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
    return context


def _check_generated(provenance: dict[str, Any], context: Path, report: PreflightReport) -> set[str]:
    """Validate the generated-product allowlist and return the declared prefixes."""
    prefixes: set[str] = set()
    declared = provenance.get("generated")
    if declared is None:
        return prefixes
    if not isinstance(declared, list):
        report.fail("build_context_generated_invalid",
                    f"build_context.provenance.generated must be a list, got {type(declared).__name__}")
        return prefixes
    for item in declared:
        if not isinstance(item, dict):
            report.fail("build_context_generated_invalid", f"generated entry must be an object, got {item!r}")
            continue
        raw_path = item.get("path")
        if not isinstance(raw_path, str) or not raw_path.strip():
            report.fail("build_context_generated_invalid",
                        f"generated entry needs a non-empty path, got {raw_path!r}")
            continue
        prefix = Path(raw_path.strip()).as_posix()
        policy = item.get("policy")
        if policy not in GENERATED_POLICIES:
            report.fail("build_context_generated_invalid",
                        f"generated {prefix!r} policy must be one of {list(GENERATED_POLICIES)}, got {policy!r}")
            continue
        prefixes.add(prefix)
        target = context / prefix
        if not target.exists():
            # A declared product that was not built must not fail; only its declaration shape matters.
            continue
        if not target.is_dir():
            report.fail("build_context_generated_invalid",
                        f"generated {prefix!r} must be a directory, got {target}")
            continue
        files = item.get("files")
        if policy == "hashed" and (not isinstance(files, dict) or not files):
            report.fail("build_context_generated_invalid",
                        f"generated {prefix!r} with policy 'hashed' requires a non-empty files map")
            continue
        if policy == "rebuilt_from_verified_source":
            for name in ("build_command", "unverified"):
                value = item.get(name)
                if not isinstance(value, str) or not value.strip():
                    report.fail("build_context_generated_invalid",
                                f"generated {prefix!r} with policy 'rebuilt_from_verified_source' requires a "
                                f"non-empty {name}")
            if files is not None and not isinstance(files, dict):
                report.fail("build_context_generated_invalid",
                            f"generated {prefix!r} files must be an object when present")
                continue
            if files is None:
                continue
        actual = sorted(path.relative_to(target).as_posix() for path in target.rglob("*") if path.is_file())
        declared_map: dict[str, str] = {}
        for key, value in files.items():
            if (not isinstance(key, str) or not key.strip()
                    or not isinstance(value, str) or not SHA256_HEX.match(value)):
                report.fail("build_context_generated_invalid",
                            f"generated {prefix!r} files entries must map a path to a 64-character sha256, "
                            f"got {key!r}: {value!r}")
                continue
            declared_map[Path(key).as_posix()] = value
        missing = sorted(set(declared_map) - set(actual))
        if missing:
            report.fail("build_context_generated_missing_file",
                        f"generated {prefix!r} declares files that are absent: {missing}")
        undeclared = sorted(set(actual) - set(declared_map))
        if undeclared:
            report.fail("build_context_generated_undeclared_file",
                        f"generated {prefix!r} contains undeclared files: {undeclared}")
        for key in sorted(set(declared_map) & set(actual)):
            digest = _sha256_file(target / key)
            if digest != declared_map[key]:
                report.fail("build_context_generated_sha256_mismatch",
                            f"generated {prefix}/{key} has sha256 {digest} but the intent declares "
                            f"{declared_map[key]}")
    return prefixes


def _check_declared_files(provenance: dict[str, Any], context: Path, report: PreflightReport) -> set[str]:
    declared = provenance.get("declared_files")
    if declared is None:
        return set()
    if not isinstance(declared, dict):
        report.fail("build_context_declared_files_invalid",
                    f"build_context.provenance.declared_files must be an object, got {type(declared).__name__}")
        return set()
    names: set[str] = set()
    for key, value in declared.items():
        if (not isinstance(key, str) or not key.strip()
                or not isinstance(value, str) or not SHA256_HEX.match(value)):
            report.fail("build_context_declared_files_invalid",
                        f"declared_files entries must map a path to a 64-character sha256, got {key!r}: {value!r}")
            continue
        relative = Path(key).as_posix()
        names.add(relative)
        target = context / relative
        if not target.is_file():
            report.fail("build_context_declared_file_mismatch",
                        f"declared_files declares {relative!r} which is not a regular file in the build context")
            continue
        digest = _sha256_file(target)
        if digest != value:
            report.fail("build_context_declared_file_mismatch",
                        f"declared file {relative!r} has sha256 {digest} but the intent declares {value}")
    return names


def _check_git_checkout(context: Path, repo_root: Path, source_commit: str, inputs: list[str],
                        generated: set[str], declared_files: set[str], report: PreflightReport) -> None:
    code, inside = _git(context, "rev-parse", "--is-inside-work-tree")
    if code != 0 or inside != "true":
        report.fail("build_context_provenance_unverified",
                    f"build context {context} is not inside a git work tree, so a git_checkout provenance "
                    "cannot be verified offline")
        return
    code, head = _git(context, "rev-parse", "HEAD")
    if code != 0 or head != source_commit:
        report.fail("build_context_revision_mismatch",
                    f"build context {context} is a git checkout at {head!r} but the release intent requires "
                    f"{source_commit!r}")
        return
    report.verified_against = source_commit
    # --no-optional-locks keeps the check read-only: git must not refresh the index.
    result = subprocess.run(["git", "--no-optional-locks", "-C", str(context), "status", "--porcelain", "-uall"],
                           capture_output=True, text=True)
    code, status = result.returncode, (result.stdout or result.stderr).strip()
    if code != 0:
        report.fail("build_context_status_unreadable",
                    f"build context {context} git status could not be read: {status}")
    else:
        offenders: set[str] = set()
        for line in status.splitlines():
            entry = line[3:] if len(line) > 3 else line
            entry = entry.split(" -> ")[-1].strip().strip('"').rstrip("/")
            if not entry or _under_any(entry, generated) or entry in declared_files:
                continue
            offenders.add(entry)
        if offenders:
            report.fail("build_context_dirty",
                        f"build context {context} has uncommitted or undeclared paths: {sorted(offenders)}; "
                        "a clean HEAD is not proof that every build input is verified")
    for relative in inputs:
        path = context / relative
        if not path.is_file():
            report.fail("build_context_undeclared_input",
                        f"build input {relative!r} is not a regular file in the build context; declare it as a "
                        "generated product or remove it")
            continue
        code, _ = _git(repo_root, "cat-file", "-e", f"{source_commit}:{relative}")
        if code != 0:
            report.fail("build_context_undeclared_input",
                        f"build input {relative!r} is not present in source_commit {source_commit}; declare it "
                        "as a generated product or remove it")
            continue
        code, blob = _git_bytes(repo_root, "show", f"{source_commit}:{relative}")
        if code != 0:
            report.fail("build_context_content_unreadable",
                        f"build input {relative!r} could not be read from source_commit {source_commit}")
            continue
        if blob != path.read_bytes():
            report.fail("build_context_content_mismatch",
                        f"build input {relative!r} in {context} differs from {source_commit}:{relative}")
            continue
        report.verified_paths.append(relative)


def _check_export_directory(context: Path, provenance: dict[str, Any], source_commit: str,
                            repo_root: Path, inputs: list[str], report: PreflightReport) -> None:
    """An export directory must prove itself against the source commit tree, not only against itself."""
    code, resolved = _git(repo_root, "rev-parse", "--verify", f"{source_commit}^{{commit}}")
    if code != 0 or resolved != source_commit:
        report.fail("build_context_source_commit_unavailable",
                    f"repo_root {repo_root} cannot verify source_commit {source_commit!r} as a commit object "
                    f"(git rev-parse --verify returned {resolved!r}); an export directory must never fall back "
                    "to a self-reported source")
        return
    manifest = _require_object(provenance, "content_manifest",
                               "build_context.provenance.content_manifest", report)
    if manifest is None:
        return
    raw_path = _require(manifest, "path", "build_context.provenance.content_manifest.path", report)
    if raw_path is None:
        return
    path = _resolve_inside_context(context, str(raw_path), "build_context_content_manifest", report)
    if path is None:
        return
    try:
        payload = _mapping(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        report.fail("build_context_content_manifest_unreadable",
                    f"content manifest {path} is not readable JSON")
        return
    if payload.get("source_commit") != source_commit:
        report.fail("build_context_content_manifest_source_mismatch",
                    f"content manifest {path} declares source_commit {payload.get('source_commit')!r} but the "
                    f"release intent requires {source_commit!r}")
    files = payload.get("files")
    if not isinstance(files, dict) or not files:
        report.fail("build_context_content_manifest_invalid",
                    f"content manifest {path} files must be a non-empty object of path to sha256")
        return
    declared: dict[str, str] = {}
    for key, value in files.items():
        if (not isinstance(key, str) or not key.strip()
                or not isinstance(value, str) or not SHA256_HEX.match(value)):
            report.fail("build_context_content_manifest_invalid",
                        f"content manifest {path} entries must map a path to a 64-character sha256, "
                        f"got {key!r}: {value!r}")
            continue
        declared[Path(key).as_posix()] = value
    missing = sorted(set(inputs) - set(declared))
    if missing:
        report.fail("build_context_content_manifest_incomplete",
                    f"content manifest {path} does not cover build inputs: {missing}")
    for relative in sorted(declared):
        target = context / relative
        if not target.is_file():
            report.fail("build_context_content_manifest_mismatch",
                        f"content manifest {path} declares {relative!r} which is not a regular file in the "
                        "build context")
            continue
        digest = _sha256_file(target)
        if digest != declared[relative]:
            report.fail("build_context_content_manifest_mismatch",
                        f"content manifest {path} declares {relative!r} sha256 {declared[relative]} but the "
                        f"build context has {digest}")
            continue
        # Export self-consistency (manifest vs disk) is a different conclusion from the
        # source-commit proof (disk vs git tree). Both are required.
        code, blob = _git_bytes(repo_root, "show", f"{source_commit}:{relative}")
        if code != 0:
            report.fail("build_context_content_not_in_source_commit",
                        f"export file {relative!r} is not present in source_commit {source_commit}; it cannot "
                        "be proven to come from the candidate source")
            continue
        if blob != target.read_bytes():
            report.fail("build_context_content_mismatch",
                        f"export file {relative!r} in {context} differs from {source_commit}:{relative}; a "
                        "self-consistent manifest cannot prove a tampered file")
            continue
        report.verified_paths.append(relative)
    report.verified_against = source_commit


def _check_provenance(intent: dict[str, Any], context: Path | None, repo_root: Path,
                      report: PreflightReport) -> None:
    build_context = _mapping(intent.get("build_context"))
    provenance = _require_object(build_context, "provenance", "build_context.provenance", report)
    if provenance is None or context is None:
        return
    kind = _require(provenance, "kind", "build_context.provenance.kind", report)
    if kind is None:
        return
    if kind not in PROVENANCE_KINDS:
        report.fail("build_context_provenance_kind_unsupported",
                    f"build_context.provenance.kind must be one of {list(PROVENANCE_KINDS)}, got {kind!r}")
        return
    source_commit = str(intent.get("source_commit", ""))
    revision_file = context / ".codex-source-revision.json"
    if revision_file.exists():
        try:
            declared = _mapping(json.loads(revision_file.read_text(encoding="utf-8"))).get("commit")
        except (OSError, ValueError):
            report.fail("build_context_revision_unreadable",
                        f"build context {context} has an unreadable .codex-source-revision.json")
        else:
            if declared != source_commit:
                report.fail("build_context_revision_mismatch",
                            f"build context {context} declares source revision {declared!r} but the release "
                            f"intent requires {source_commit!r}; this context is not a verified copy of the "
                            "candidate")

    generated = _check_generated(provenance, context, report)
    for prefix in sorted(generated):
        report.generated_paths.append(prefix)
    declared_files = _check_declared_files(provenance, context, report)
    mode = str(build_context.get("mode", ""))
    inputs = _declared_input_paths(intent, mode, generated)

    if kind == "git_checkout":
        _check_git_checkout(context, repo_root, source_commit, inputs, generated, declared_files, report)
    else:
        _check_export_directory(context, provenance, source_commit, repo_root, inputs, report)
    report.checks.append(f"build context provenance verified as {kind}")


def _resolve_inside_context(context: Path, raw_path: str, label: str, report: PreflightReport) -> Path | None:
    """Resolve a declared context-relative file without ever following a link out of the context."""
    path = Path(raw_path)
    if not path.is_absolute():
        path = context / path
    if path.is_symlink():
        report.fail(f"{label}_symlink_forbidden",
                    f"{label}.path is a symbolic link and is refused: {path}")
        return None
    if not path.exists():
        report.fail(f"{label}_missing", f"{label}.path is not a file in the build context: {path}")
        return None
    if not path.is_file():
        report.fail(f"{label}_missing", f"{label}.path is not a regular file in the build context: {path}")
        return None
    root = context.resolve()
    resolved = path.resolve()
    if resolved != root and root not in resolved.parents:
        report.fail(f"{label}_outside_build_context",
                    f"{label}.path resolves to {resolved}, which is outside the build context {root}")
        return None
    return path


def _check_hashed_file(container: Any, label: str, context: Path | None, report: PreflightReport) -> None:
    if container is None:
        return
    raw_path = _require(container, "path", f"{label}.path", report)
    declared = _require(container, "sha256", f"{label}.sha256", report)
    if raw_path is None or declared is None:
        return
    if context is None:
        return
    path = _resolve_inside_context(context, str(raw_path), label, report)
    if path is None:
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


def _recover_file_entries(files: Any) -> list[str]:
    """Recover every string entry a type-invalid ``compose.files`` still carries, for diagnostics only."""
    if isinstance(files, list):
        candidates: list[Any] = list(files)
    elif isinstance(files, str):
        candidates = [files]
    elif isinstance(files, dict):
        candidates = list(files.values())
    else:
        candidates = []
    return [item for item in candidates if isinstance(item, str) and item.strip()]


def _check_compose_files(compose: dict[str, Any], report: PreflightReport) -> list[str]:
    """Validate ``compose.files`` strictly and return the entries that can still be analysed."""
    if "files" not in compose:
        report.fail("missing_field", "missing required field: compose.files")
        return []
    files = compose["files"]
    if not isinstance(files, list):
        report.fail("compose_files_not_a_list",
                    f"compose.files must be a non-empty list[str], got {type(files).__name__}: {files!r}")
        return _recover_file_entries(files)
    if not files:
        report.fail("compose_files_empty", "compose.files must be a non-empty list[str], got an empty list")
        return []
    for item in files:
        if not isinstance(item, str) or not item.strip():
            report.fail("compose_files_entry_not_string",
                        f"compose.files entries must be non-empty strings, got {item!r}")
    return _recover_file_entries(files)


def _check_expected_volumes(compose: dict[str, Any], report: PreflightReport) -> list[str] | None:
    """Validate ``compose.expected_volumes`` strictly; return the normalised list or None when unusable."""
    if "expected_volumes" not in compose or compose["expected_volumes"] is None:
        report.fail("compose_expected_volumes_missing",
                    "compose.expected_volumes is required and must be a non-empty list[str]")
        return None
    expected = compose["expected_volumes"]
    if not isinstance(expected, list):
        report.fail("compose_expected_volumes_not_a_list",
                    f"compose.expected_volumes must be a non-empty list[str], got {type(expected).__name__}")
        return None
    if not expected:
        report.fail("compose_expected_volumes_empty",
                    "compose.expected_volumes must be a non-empty list[str], got an empty list")
        return None
    normalized: list[str] = []
    for item in expected:
        if not isinstance(item, str) or not item.strip():
            report.fail("compose_expected_volumes_entry_not_string",
                        f"compose.expected_volumes entries must be non-empty strings, got {item!r}")
            continue
        normalized.append(item.strip())
    return normalized


def _check_compose(intent: dict[str, Any], context: Path | None, report: PreflightReport) -> None:
    compose = _require_object(intent, "compose", "compose", report)
    if compose is None:
        return
    project = _require(compose, "project", "compose.project", report)
    service = _require(compose, "service", "compose.service", report)
    # Type errors must never short-circuit the remaining checks; collect everything and report together.
    entries = _check_compose_files(compose, report)
    expected_volumes = _check_expected_volumes(compose, report)
    if project is not None and project != ALLOWED_COMPOSE_PROJECT:
        report.fail("compose_project_not_allowed",
                    f"compose.project must be {ALLOWED_COMPOSE_PROJECT!r}; {project!r} is refused "
                    "(the jindan-v1 collector is a separate project and must not be touched)")
    if service is not None and service != ALLOWED_COMPOSE_SERVICE:
        report.fail("compose_service_not_allowed",
                    f"compose.service must be {ALLOWED_COMPOSE_SERVICE!r}; {service!r} is refused")
    if context is None:
        return

    loaded: list[dict[str, Any]] = []
    for raw in entries:
        relative = Path(raw).as_posix()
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

    if expected_volumes:
        if sorted(expected_volumes) != sorted(actual_volumes):
            report.fail("compose_volumes_mismatch",
                        f"compose service {service!r} declares volumes {sorted(actual_volumes)} but the intent "
                        f"expects {sorted(expected_volumes)}")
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
    status = payload.get("record_status")
    if not isinstance(status, str) or not status.strip():
        report.fail("manifest_record_status_missing",
                    f"manifest {path} must declare a non-empty record_status; a template or placeholder record "
                    "cannot be used as evidence")
    elif status.strip().upper() in TEMPLATE_RECORD_STATUSES:
        report.fail("manifest_template_not_evidence",
                    f"manifest {path} has record_status {status!r}; a template or placeholder record cannot be "
                    "used as evidence. Fill a candidate record with observed values instead.")
    empty = [name for name in MANIFEST_EVIDENCE_FIELDS if payload.get(name) in (None, "")]
    if empty:
        report.fail("manifest_required_field_null",
                    f"manifest {path} has null or empty evidence fields {empty}; fill them with observed values "
                    "or use a different record. Never invent a value for a field that cannot be proven.")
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
    _check_provenance(intent, context, root, report)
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
