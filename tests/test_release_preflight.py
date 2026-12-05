"""Offline deployment precondition checks for the crypto-project release path.

These tests drive ``scripts/release_preflight.py`` against temporary fixtures
only. Nothing here contacts a host, a registry, Docker or a notification
channel; the checker itself is required to stay offline and read-only.
"""

import hashlib
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from scripts.release_preflight import (
    ALLOWED_COMPOSE_PROJECT,
    ALLOWED_COMPOSE_SERVICE,
    MANIFEST_EVIDENCE_FIELDS,
    PreflightReport,
    run_preflight,
)

BASE_COMPOSE = """
services:
  crypto-project:
    build: .
    container_name: crypto-project
    restart: unless-stopped
    volumes:
      - ./.env:/app/.env:ro
      - ./runtime:/app/runtime
      - ./reports:/app/reports
"""

OVERRIDE_COMPOSE = """
services:
  crypto-project:
    image: crypto-project:candidate
"""

COLLECTOR_COMPOSE = """
services:
  jindan-collector:
    image: jindan-observer:1.0-20261029
    volumes:
      - /opt/crypto-project/runtime/jindan-v1:/state
"""

STALE_HOST_REVISION = {
    "commit": "76a11693c24544e20fff3ce5ec4b5963db1e8cd9",
    "tree": "c0b51031ba3fbe54503d107772c3a252184a365a",
    "image": "sha256:d3a88178870bc3af410eeef8842c8d33b12fe027b6dbcc2bcb803a218604df63",
    "source_files_checked": 251,
    "runtime_data_synced": False,
}

BASELINE_IMAGE = "sha256:" + "1e" * 32
CANDIDATE_IMAGE = "sha256:" + "2c" * 32
BASELINE_FINGERPRINT = "710415e47faec72b"

# Tracked build inputs of the candidate repository fixture.
TRACKED_FILES = {
    "README.md": "fixture\n",
    "app.py": "# fixture app\n",
    "jindan_web.py": "# fixture web\n",
    "Dockerfile": "FROM python:3.11-slim\n",
    "sites/lianqi/package.json": "{}\n",
    "sites/lianqi/pnpm-lock.yaml": "lockfileVersion: '9.0'\n",
    "docker-compose.yml": BASE_COMPOSE,
    "deploy/jindan-v1/web-override.yml": OVERRIDE_COMPOSE,
    "deploy/jindan-v1/compose.yml": COLLECTOR_COMPOSE,
    "locks/runtime-py311-linux-x86_64.txt": "aiohttp==3.9.5\n",
}


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


class ReleasePreflightTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self._git("init", "-q", ".")
        for relative, body in TRACKED_FILES.items():
            target = self.repo / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(body)
        self._git("add", "-A")
        self._git("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                  "-c", "commit.gpgsign=false", "commit", "-q", "-m", "fixture")
        self.source_commit = self._git("rev-parse", "HEAD").strip()

        # The default build context is a clean git checkout of the candidate commit
        # plus one declared generated product.
        self.context = self.root / "context"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(self.context)],
                       check=True, capture_output=True)
        subprocess.run(["git", "-C", str(self.context), "checkout", "-q", self.source_commit],
                       check=True, capture_output=True)
        self.generated = self.context / "public" / "site"
        self.generated.mkdir(parents=True)
        (self.generated / "index.html").write_text("<html></html>\n")

        self.lock = self.context / "locks" / "runtime-py311-linux-x86_64.txt"
        self.override = self.context / "deploy" / "jindan-v1" / "web-override.yml"
        self.revision = self.context / ".codex-source-revision.json"

    def _git(self, *args):
        result = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def _git_in_context(self, *args):
        result = subprocess.run(["git", "-C", str(self.context), *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def provenance(self, **overrides):
        index = self.generated / "index.html"
        files = {"index.html": sha256_file(index)} if index.is_file() else {}
        payload = {
            "kind": "git_checkout",
            "generated": [{"path": "public/site", "policy": "hashed", "files": files}],
        }
        payload.update(overrides)
        return payload

    def intent(self, **overrides):
        payload = {
            "schema_version": 1,
            "source_commit": self.source_commit,
            "dependency_lock": {"path": "locks/runtime-py311-linux-x86_64.txt",
                                "sha256": sha256_file(self.lock)},
            "override": {"path": "deploy/jindan-v1/web-override.yml",
                         "sha256": sha256_file(self.override)},
            "compose": {
                "project": ALLOWED_COMPOSE_PROJECT,
                "service": ALLOWED_COMPOSE_SERVICE,
                "files": ["docker-compose.yml", "deploy/jindan-v1/web-override.yml"],
                "expected_volumes": ["./.env:/app/.env:ro", "./runtime:/app/runtime", "./reports:/app/reports"],
            },
            "expected_baseline": {"image_id": BASELINE_IMAGE, "code_fingerprint": BASELINE_FINGERPRINT},
            "observed_baseline": {"image_id": BASELINE_IMAGE, "code_fingerprint": BASELINE_FINGERPRINT},
            "candidate": {"image_id": CANDIDATE_IMAGE},
        }
        if "build_context" not in overrides:
            payload["build_context"] = self.build_context()
        for key, value in overrides.items():
            if value is None:
                payload.pop(key, None)
            else:
                payload[key] = value
        return payload

    def run_check(self, **overrides):
        return run_preflight(self.intent(**overrides), repo_root=self.repo)

    def codes(self, report: PreflightReport):
        return {failure.code for failure in report.failures}

    def build_context(self, **overrides):
        payload = {"path": str(self.context), "mode": "incremental_web"}
        if "provenance" not in overrides:
            payload["provenance"] = self.provenance()
        payload.update(overrides)
        return payload

    # --- valid path -------------------------------------------------------

    def test_matching_intent_passes_with_no_failures(self):
        report = self.run_check()
        self.assertTrue(report.ok, report.render())
        self.assertEqual(report.failures, [])

    def test_baseline_may_be_declared_by_fingerprint_only(self):
        report = self.run_check(
            expected_baseline={"code_fingerprint": BASELINE_FINGERPRINT},
            observed_baseline={"code_fingerprint": BASELINE_FINGERPRINT},
        )
        self.assertTrue(report.ok, report.render())

    def test_full_build_mode_does_not_require_a_built_public_site(self):
        shutil.rmtree(self.generated)
        (self.context / ".dockerignore").write_text("public/site/\n")
        report = self.run_check(build_context=self.build_context(
            mode="full",
            provenance={
                "kind": "git_checkout",
                "generated": [],
                "declared_files": {".dockerignore": sha256_file(self.context / ".dockerignore")},
            },
        ))
        self.assertTrue(report.ok, report.render())

    def test_preflight_is_read_only_and_writes_nothing_into_the_context(self):
        before = {path: path.stat().st_mtime_ns for path in self.context.rglob("*") if path.is_file()}
        report = self.run_check()
        self.assertTrue(report.ok, report.render())
        after = {path: path.stat().st_mtime_ns for path in self.context.rglob("*") if path.is_file()}
        self.assertEqual(before, after)

    def test_report_separates_content_verified_paths_from_generated_paths(self):
        report = self.run_check()
        self.assertTrue(report.ok, report.render())
        self.assertIn("app.py", report.verified_paths)
        self.assertIn("locks/runtime-py311-linux-x86_64.txt", report.verified_paths)
        self.assertIn("public/site", report.generated_paths)
        self.assertNotIn("public/site", report.verified_paths)
        rendered = report.render()
        self.assertIn("content-verified", rendered)
        self.assertIn("generated/excluded", rendered)
        self.assertIn("not release authorization", rendered)
        self.assertIn("deploy_vps.sh", rendered)

    # --- mismatches -------------------------------------------------------

    def test_abbreviated_source_sha_is_rejected(self):
        report = self.run_check(source_commit=self.source_commit[:7])
        self.assertFalse(report.ok)
        self.assertIn("source_commit_not_full_sha", self.codes(report))

    def test_source_sha_absent_from_the_candidate_repository_is_rejected(self):
        report = self.run_check(source_commit="0" * 40)
        self.assertFalse(report.ok)
        self.assertIn("source_commit_not_in_repo", self.codes(report))

    def test_observed_baseline_image_drift_is_rejected(self):
        report = self.run_check(observed_baseline={"image_id": "sha256:" + "9f" * 32,
                                                   "code_fingerprint": BASELINE_FINGERPRINT})
        self.assertFalse(report.ok)
        self.assertIn("baseline_mismatch", self.codes(report))
        self.assertTrue(any("image_id" in failure.message for failure in report.failures))

    def test_observed_baseline_fingerprint_drift_is_rejected(self):
        report = self.run_check(observed_baseline={"image_id": BASELINE_IMAGE,
                                                   "code_fingerprint": "0000000000000000"})
        self.assertFalse(report.ok)
        self.assertIn("baseline_mismatch", self.codes(report))
        self.assertTrue(any("code_fingerprint" in failure.message for failure in report.failures))

    def test_dependency_lock_hash_drift_is_rejected(self):
        report = self.run_check(dependency_lock={"path": "locks/runtime-py311-linux-x86_64.txt",
                                                 "sha256": "0" * 64})
        self.assertFalse(report.ok)
        self.assertIn("dependency_lock_sha256_mismatch", self.codes(report))

    def test_override_hash_drift_is_rejected(self):
        report = self.run_check(override={"path": "deploy/jindan-v1/web-override.yml",
                                          "sha256": "0" * 64})
        self.assertFalse(report.ok)
        self.assertIn("override_sha256_mismatch", self.codes(report))

    def test_dockerignore_excluding_the_built_site_is_rejected_for_incremental_web(self):
        (self.context / ".dockerignore").write_text("node_modules/\npublic/site/\n")
        report = self.run_check(build_context=self.build_context(
            provenance=self.provenance(
                declared_files={".dockerignore": sha256_file(self.context / ".dockerignore")},
            ),
        ))
        self.assertFalse(report.ok)
        self.assertIn("build_context_dockerignore_excludes_required_entry", self.codes(report))

    def test_candidate_image_equal_to_the_running_baseline_is_rejected(self):
        report = self.run_check(candidate={"image_id": BASELINE_IMAGE})
        self.assertFalse(report.ok)
        self.assertIn("candidate_equals_baseline", self.codes(report))

    def test_source_mounted_into_the_container_is_rejected(self):
        (self.context / "docker-compose.yml").write_text(BASE_COMPOSE + "      - ./app.py:/app/app.py\n")
        report = self.run_check()
        self.assertFalse(report.ok)
        self.assertIn("compose_source_mount_forbidden", self.codes(report))

    def test_unexpected_volume_set_is_rejected(self):
        report = self.run_check(compose={
            "project": ALLOWED_COMPOSE_PROJECT,
            "service": ALLOWED_COMPOSE_SERVICE,
            "files": ["docker-compose.yml", "deploy/jindan-v1/web-override.yml"],
            "expected_volumes": ["./.env:/app/.env:ro", "./runtime:/app/runtime"],
        })
        self.assertFalse(report.ok)
        self.assertIn("compose_volumes_mismatch", self.codes(report))

    # --- provenance: git checkout contract --------------------------------

    def test_git_checkout_with_unstaged_modification_is_rejected(self):
        (self.context / "app.py").write_text("# tampered\n")
        report = self.run_check()
        self.assertFalse(report.ok)
        self.assertIn("build_context_dirty", self.codes(report))
        self.assertIn("build_context_content_mismatch", self.codes(report))
        self.assertTrue(any("app.py" in failure.message for failure in report.failures))

    def test_git_checkout_with_staged_modification_is_rejected(self):
        (self.context / "app.py").write_text("# tampered\n")
        self._git_in_context("add", "app.py")
        report = self.run_check()
        self.assertFalse(report.ok)
        self.assertIn("build_context_dirty", self.codes(report))
        self.assertIn("build_context_content_mismatch", self.codes(report))

    def test_git_checkout_with_undeclared_untracked_input_is_rejected(self):
        (self.context / "extra-input.py").write_text("# undeclared\n")
        report = self.run_check()
        self.assertFalse(report.ok)
        self.assertIn("build_context_dirty", self.codes(report))
        self.assertTrue(any("extra-input.py" in failure.message for failure in report.failures))

    def test_git_checkout_untracked_input_is_accepted_only_when_declared_and_hashed(self):
        extra = self.context / "extra-input.py"
        extra.write_text("# declared\n")
        report = self.run_check(build_context=self.build_context(
            provenance=self.provenance(declared_files={"extra-input.py": sha256_file(extra)}),
        ))
        self.assertTrue(report.ok, report.render())
        report = self.run_check(build_context=self.build_context(
            provenance=self.provenance(declared_files={"extra-input.py": "0" * 64}),
        ))
        self.assertFalse(report.ok)
        self.assertIn("build_context_declared_file_mismatch", self.codes(report))

    def test_git_checkout_at_another_commit_is_rejected(self):
        (self.context / "README.md").write_text("moved\n")
        self._git_in_context("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                             "-c", "commit.gpgsign=false", "commit", "-q", "-am", "moved")
        report = self.run_check()
        self.assertFalse(report.ok)
        self.assertIn("build_context_revision_mismatch", self.codes(report))

    def test_git_checkout_kind_on_a_non_git_directory_is_rejected(self):
        export = self.root / "export"
        shutil.copytree(self.context, export, ignore=shutil.ignore_patterns(".git"))
        report = self.run_check(build_context={"path": str(export), "mode": "incremental_web",
                                               "provenance": self.provenance()})
        self.assertFalse(report.ok)
        self.assertIn("build_context_provenance_unverified", self.codes(report))

    # --- provenance: export directory contract ----------------------------

    def export_context(self):
        export = self.root / "export"
        if export.exists():
            shutil.rmtree(export)
        shutil.copytree(self.context, export, ignore=shutil.ignore_patterns(".git"))
        return export

    def content_manifest(self, export, **overrides):
        files = {}
        for relative in ("app.py", "jindan_web.py", "docker-compose.yml",
                         "deploy/jindan-v1/web-override.yml", "locks/runtime-py311-linux-x86_64.txt"):
            files[relative] = sha256_file(export / relative)
        payload = {"source_commit": self.source_commit, "files": files}
        payload.update(overrides)
        return payload

    def export_intent(self, export, manifest_payload=None, **provenance_overrides):
        generated = [{"path": "public/site", "policy": "hashed",
                      "files": {path.name: sha256_file(path)
                                for path in sorted((export / "public" / "site").rglob("*")) if path.is_file()}}]
        provenance = {"kind": "export_directory", "generated": generated}
        if manifest_payload is not None:
            manifest_path = export / "build-inputs.json"
            manifest_path.write_text(json.dumps(manifest_payload))
            provenance["content_manifest"] = {"path": "build-inputs.json"}
        provenance.update(provenance_overrides)
        return self.build_context(path=str(export), provenance=provenance)

    def test_export_directory_with_a_verified_content_manifest_passes(self):
        export = self.export_context()
        report = self.run_check(build_context=self.export_intent(export, self.content_manifest(export)))
        self.assertTrue(report.ok, report.render())

    def test_export_directory_revision_declaration_alone_is_refused(self):
        export = self.export_context()
        (export / ".codex-source-revision.json").write_text(json.dumps({"commit": self.source_commit}))
        report = self.run_check(build_context=self.export_intent(export, None))
        self.assertFalse(report.ok)
        self.assertIn("missing_field", self.codes(report))
        self.assertTrue(any("build_context.provenance.content_manifest" in failure.message
                            for failure in report.failures))

    def test_forged_revision_declaration_with_a_modified_file_is_rejected(self):
        export = self.export_context()
        manifest = self.content_manifest(export)
        (export / ".codex-source-revision.json").write_text(json.dumps({"commit": self.source_commit}))
        (export / "app.py").write_text("# tampered after the manifest was written\n")
        report = self.run_check(build_context=self.export_intent(export, manifest))
        self.assertFalse(report.ok)
        self.assertIn("build_context_content_manifest_mismatch", self.codes(report))
        self.assertTrue(any("app.py" in failure.message for failure in report.failures))

    def test_export_directory_content_manifest_hash_mismatch_is_rejected(self):
        export = self.export_context()
        manifest = self.content_manifest(export)
        manifest["files"]["app.py"] = "0" * 64
        report = self.run_check(build_context=self.export_intent(export, manifest))
        self.assertFalse(report.ok)
        self.assertIn("build_context_content_manifest_mismatch", self.codes(report))

    def test_export_directory_content_manifest_must_cover_every_build_input(self):
        export = self.export_context()
        manifest = self.content_manifest(export)
        manifest["files"].pop("jindan_web.py")
        report = self.run_check(build_context=self.export_intent(export, manifest))
        self.assertFalse(report.ok)
        self.assertIn("build_context_content_manifest_incomplete", self.codes(report))
        self.assertTrue(any("jindan_web.py" in failure.message for failure in report.failures))

    def test_export_directory_content_manifest_source_must_match_the_intent(self):
        export = self.export_context()
        manifest = self.content_manifest(export, source_commit="0" * 40)
        report = self.run_check(build_context=self.export_intent(export, manifest))
        self.assertFalse(report.ok)
        self.assertIn("build_context_content_manifest_source_mismatch", self.codes(report))

    def test_export_directory_content_manifest_must_be_valid(self):
        export = self.export_context()
        for payload, code in (({"source_commit": self.source_commit, "files": {}},
                               "build_context_content_manifest_invalid"),
                              ({"source_commit": self.source_commit, "files": {"app.py": "nope"}},
                               "build_context_content_manifest_invalid")):
            with self.subTest(payload=payload):
                report = self.run_check(build_context=self.export_intent(export, payload))
                self.assertFalse(report.ok)
                self.assertIn(code, self.codes(report))

    def test_content_manifest_symlink_escape_is_rejected(self):
        export = self.export_context()
        outside = self.root / "outside-manifest.json"
        outside.write_text(json.dumps(self.content_manifest(export)))
        (export / "build-inputs.json").symlink_to(outside)
        report = self.run_check(build_context=self.export_intent(
            export, None, content_manifest={"path": "build-inputs.json"}))
        self.assertFalse(report.ok)
        self.assertIn("build_context_content_manifest_symlink_forbidden", self.codes(report))

    # --- export directory: source-commit proof (D1) -----------------------

    def test_dirty_file_with_self_hash_and_self_declared_commit_is_rejected(self):
        """The manifest records the tampered file's own hash, so only a git-tree comparison can catch it."""
        export = self.export_context()
        manifest = self.content_manifest(export)
        (export / "app.py").write_text("# tampered, then re-hashed into the manifest\n")
        manifest["files"]["app.py"] = sha256_file(export / "app.py")
        (export / ".codex-source-revision.json").write_text(json.dumps({"commit": self.source_commit}))
        report = self.run_check(build_context=self.export_intent(export, manifest))
        self.assertFalse(report.ok, report.render())
        self.assertIn("build_context_content_mismatch", self.codes(report))
        self.assertTrue(any("app.py" in failure.message for failure in report.failures))
        self.assertNotIn("app.py", report.verified_paths)

    def test_export_file_absent_from_the_source_commit_tree_is_rejected(self):
        export = self.export_context()
        manifest = self.content_manifest(export)
        extra = export / "extra-input.py"
        extra.write_text("# not in the source commit\n")
        manifest["files"]["extra-input.py"] = sha256_file(extra)
        report = self.run_check(build_context=self.export_intent(export, manifest))
        self.assertFalse(report.ok, report.render())
        self.assertIn("build_context_content_not_in_source_commit", self.codes(report))
        self.assertTrue(any("extra-input.py" in failure.message for failure in report.failures))

    def test_export_source_commit_object_must_be_available_in_repo_root(self):
        export = self.export_context()
        plain = self.root / "not-a-repo"
        plain.mkdir()
        (plain / "README.md").write_text("no git here\n")
        intent = self.intent(build_context=self.export_intent(export, self.content_manifest(export)))
        report = run_preflight(intent, repo_root=plain)
        self.assertFalse(report.ok, report.render())
        self.assertIn("build_context_source_commit_unavailable", self.codes(report))
        self.assertEqual(report.verified_paths, [])
        self.assertNotIn("build context provenance verified", report.render())

    def test_export_report_states_the_compared_commit_and_the_scope(self):
        export = self.export_context()
        report = self.run_check(build_context=self.export_intent(export, self.content_manifest(export)))
        self.assertTrue(report.ok, report.render())
        self.assertEqual(report.verified_against, self.source_commit)
        self.assertIn("app.py", report.verified_paths)
        self.assertIn("public/site", report.generated_paths)
        self.assertNotIn("public/site", report.verified_paths)
        rendered = report.render()
        self.assertIn(self.source_commit, rendered)
        self.assertIn("content-verified", rendered)
        self.assertIn("generated/excluded", rendered)
        self.assertIn("not a proof that every build input is verified", rendered)

    def test_export_verified_set_still_requires_manifest_coverage(self):
        export = self.export_context()
        manifest = self.content_manifest(export)
        manifest["files"].pop("jindan_web.py")
        report = self.run_check(build_context=self.export_intent(export, manifest))
        self.assertFalse(report.ok)
        self.assertIn("build_context_content_manifest_incomplete", self.codes(report))

    # --- provenance: declaration and kind --------------------------------

    def test_stale_host_source_copy_cannot_be_used_as_a_verified_context(self):
        self.revision.write_text(json.dumps(STALE_HOST_REVISION))
        report = self.run_check()
        self.assertFalse(report.ok)
        self.assertIn("build_context_revision_mismatch", self.codes(report))
        message = " ".join(failure.message for failure in report.failures)
        self.assertIn(STALE_HOST_REVISION["commit"], message)
        self.assertIn(self.source_commit, message)

    def test_provenance_declaration_is_required(self):
        report = self.run_check(build_context={"path": str(self.context), "mode": "incremental_web"})
        self.assertFalse(report.ok)
        self.assertIn("missing_field", self.codes(report))
        self.assertTrue(any("build_context.provenance" in failure.message for failure in report.failures))

    def test_provenance_kind_must_be_supported(self):
        report = self.run_check(build_context=self.build_context(
            provenance=self.provenance(kind="trust_me")))
        self.assertFalse(report.ok)
        self.assertIn("build_context_provenance_kind_unsupported", self.codes(report))

    # --- generated products ----------------------------------------------

    def test_generated_product_change_must_be_declared_or_explicitly_excluded(self):
        intent = self.intent()
        (self.generated / "index.html").write_text("<html>changed</html>\n")
        report = run_preflight(intent, repo_root=self.repo)
        self.assertFalse(report.ok)
        self.assertIn("build_context_generated_sha256_mismatch", self.codes(report))

    def test_generated_product_extra_file_must_be_declared(self):
        (self.generated / "app.js").write_text("console.log(1)\n")
        report = self.run_check()
        self.assertFalse(report.ok)
        self.assertIn("build_context_generated_undeclared_file", self.codes(report))
        self.assertTrue(any("app.js" in failure.message for failure in report.failures))

    def test_generated_product_hashed_policy_requires_files(self):
        report = self.run_check(build_context=self.build_context(
            provenance=self.provenance(generated=[{"path": "public/site", "policy": "hashed"}])))
        self.assertFalse(report.ok)
        self.assertIn("build_context_generated_invalid", self.codes(report))

    def test_generated_product_rebuilt_policy_requires_command_and_unverified_statement(self):
        report = self.run_check(build_context=self.build_context(
            provenance=self.provenance(generated=[{"path": "public/site",
                                                   "policy": "rebuilt_from_verified_source"}])))
        self.assertFalse(report.ok)
        self.assertIn("build_context_generated_invalid", self.codes(report))

        report = self.run_check(build_context=self.build_context(
            provenance=self.provenance(generated=[{
                "path": "public/site", "policy": "rebuilt_from_verified_source",
                "build_command": "pnpm run build:vps",
                "unverified": "every byte under public/site",
            }])))
        self.assertTrue(report.ok, report.render())
        self.assertIn("public/site", report.generated_paths)
        self.assertNotIn("public/site", report.verified_paths)

    def test_generated_product_absence_does_not_fail_the_full_build_mode(self):
        shutil.rmtree(self.generated)
        report = self.run_check(build_context=self.build_context(
            mode="full",
            provenance={"kind": "git_checkout",
                        "generated": [{"path": "sites/lianqi/dist", "policy": "hashed", "files": {}}]},
        ))
        codes = self.codes(report)
        # A declared product that was never built must not be reported as missing or undeclared.
        self.assertNotIn("build_context_missing_entry", codes)
        self.assertNotIn("build_context_generated_undeclared_file", codes)
        self.assertNotIn("build_context_generated_missing_file", codes)
        self.assertNotIn("build_context_dirty", codes)

    def test_generated_policy_must_be_supported(self):
        report = self.run_check(build_context=self.build_context(
            provenance=self.provenance(generated=[{"path": "public/site", "policy": "whatever",
                                                   "files": {"index.html": "0" * 64}}])))
        self.assertFalse(report.ok)
        self.assertIn("build_context_generated_invalid", self.codes(report))

    # --- collector isolation ---------------------------------------------

    def test_collector_compose_project_is_rejected(self):
        report = self.run_check(compose={
            "project": "jindan-v1",
            "service": ALLOWED_COMPOSE_SERVICE,
            "files": ["docker-compose.yml", "deploy/jindan-v1/web-override.yml"],
            "expected_volumes": ["./.env:/app/.env:ro", "./runtime:/app/runtime", "./reports:/app/reports"],
        })
        self.assertFalse(report.ok)
        self.assertIn("compose_project_not_allowed", self.codes(report))

    def test_collector_service_is_rejected(self):
        report = self.run_check(compose={
            "project": ALLOWED_COMPOSE_PROJECT,
            "service": "jindan-collector",
            "files": ["docker-compose.yml", "deploy/jindan-v1/web-override.yml"],
            "expected_volumes": ["./.env:/app/.env:ro", "./runtime:/app/runtime", "./reports:/app/reports"],
        })
        self.assertFalse(report.ok)
        self.assertIn("compose_service_not_allowed", self.codes(report))

    def test_collector_compose_file_is_rejected_even_for_the_website_project(self):
        report = self.run_check(compose={
            "project": ALLOWED_COMPOSE_PROJECT,
            "service": ALLOWED_COMPOSE_SERVICE,
            "files": ["docker-compose.yml", "deploy/jindan-v1/web-override.yml",
                      "deploy/jindan-v1/compose.yml"],
            "expected_volumes": ["./.env:/app/.env:ro", "./runtime:/app/runtime", "./reports:/app/reports"],
        })
        self.assertFalse(report.ok)
        self.assertIn("compose_file_forbidden", self.codes(report))

    # --- compose declaration strictness -----------------------------------

    def compose_payload(self, **overrides):
        payload = {
            "project": ALLOWED_COMPOSE_PROJECT,
            "service": ALLOWED_COMPOSE_SERVICE,
            "files": ["docker-compose.yml", "deploy/jindan-v1/web-override.yml"],
            "expected_volumes": ["./.env:/app/.env:ro", "./runtime:/app/runtime", "./reports:/app/reports"],
        }
        payload.update(overrides)
        return payload

    def test_compose_files_must_be_a_non_empty_list_of_strings(self):
        for value, code in (
            ("docker-compose.yml", "compose_files_not_a_list"),
            ({"files": ["docker-compose.yml"]}, "compose_files_not_a_list"),
            (None, "compose_files_not_a_list"),
            (7, "compose_files_not_a_list"),
            ([], "compose_files_empty"),
            (["docker-compose.yml", 7], "compose_files_entry_not_string"),
            (["docker-compose.yml", ""], "compose_files_entry_not_string"),
        ):
            with self.subTest(files=value):
                report = self.run_check(compose=self.compose_payload(files=value))
                self.assertFalse(report.ok)
                self.assertIn(code, self.codes(report))
                self.assertTrue(any("compose.files" in failure.message for failure in report.failures))

    def test_compose_expected_volumes_is_required_and_must_be_a_non_empty_list_of_strings(self):
        for overrides, code in (
            ({"expected_volumes": None}, "compose_expected_volumes_missing"),
            ({"expected_volumes": "./.env:/app/.env:ro"}, "compose_expected_volumes_not_a_list"),
            ({"expected_volumes": {"a": "b"}}, "compose_expected_volumes_not_a_list"),
            ({"expected_volumes": []}, "compose_expected_volumes_empty"),
            ({"expected_volumes": ["./.env:/app/.env:ro", 7]}, "compose_expected_volumes_entry_not_string"),
        ):
            with self.subTest(overrides=overrides):
                compose = self.compose_payload()
                if overrides["expected_volumes"] is None:
                    compose.pop("expected_volumes")
                else:
                    compose.update(overrides)
                report = self.run_check(compose=compose)
                self.assertFalse(report.ok)
                self.assertIn(code, self.codes(report))
                self.assertTrue(any("compose.expected_volumes" in failure.message
                                    for failure in report.failures))

    def test_compose_files_type_error_does_not_skip_volume_or_source_mount_checks(self):
        (self.context / "docker-compose.yml").write_text(BASE_COMPOSE + "      - ./app.py:/app/app.py\n")
        for value in ("docker-compose.yml", {"a": "docker-compose.yml"}, ["docker-compose.yml", 7]):
            with self.subTest(files=value):
                report = self.run_check(compose=self.compose_payload(files=value))
                codes = self.codes(report)
                self.assertFalse(report.ok)
                self.assertTrue({"compose_files_not_a_list", "compose_files_entry_not_string"} & codes, codes)
                self.assertIn("compose_source_mount_forbidden", codes)
                self.assertIn("compose_volumes_mismatch", codes)

    def test_compose_service_and_project_checks_still_run_when_files_are_invalid(self):
        report = self.run_check(compose={
            "project": "jindan-v1",
            "service": "jindan-collector",
            "files": "deploy/jindan-v1/compose.yml",
            "expected_volumes": [],
        })
        codes = self.codes(report)
        self.assertFalse(report.ok)
        self.assertIn("compose_project_not_allowed", codes)
        self.assertIn("compose_service_not_allowed", codes)
        self.assertIn("compose_files_not_a_list", codes)
        self.assertIn("compose_expected_volumes_empty", codes)
        self.assertIn("compose_file_forbidden", codes)

    # --- hashed-file symlink containment ---------------------------------

    def hashed_targets(self):
        return (("dependency_lock", self.lock, "locks/runtime-py311-linux-x86_64.txt"),
                ("override", self.override, "deploy/jindan-v1/web-override.yml"))

    def test_hashed_file_leaf_symlink_is_rejected_even_when_the_hash_matches(self):
        outside = self.root / "outside"
        outside.mkdir()
        for label, target, relative in self.hashed_targets():
            with self.subTest(label=label):
                real = outside / f"{label}.real"
                real.write_text(target.read_text())
                target.unlink()
                target.symlink_to(real)
                declared = {"path": relative, "sha256": sha256_file(real)}
                report = self.run_check(**{label: declared})
                self.assertFalse(report.ok)
                self.assertIn(f"{label}_symlink_forbidden", self.codes(report))
                target.unlink()
                target.write_text(real.read_text())

    def test_hashed_file_parent_directory_symlink_escape_is_rejected(self):
        outside = self.root / "outside-dir"
        outside.mkdir()
        for label, target, relative in self.hashed_targets():
            with self.subTest(label=label):
                parent = target.parent
                shutil.rmtree(parent)
                escaped = outside / f"{label}-dir"
                escaped.mkdir()
                (escaped / target.name).write_text("escaped\n")
                parent.symlink_to(escaped, target_is_directory=True)
                declared = {"path": relative, "sha256": sha256_file(escaped / target.name)}
                report = self.run_check(**{label: declared})
                self.assertFalse(report.ok)
                self.assertIn(f"{label}_outside_build_context", self.codes(report))
                parent.unlink()
                parent.mkdir(parents=True)
                target.write_text("aiohttp==3.9.5\n" if label == "dependency_lock" else OVERRIDE_COMPOSE)

    def test_hashed_file_relative_parent_escape_is_rejected(self):
        outside = self.root / "outside-lock.txt"
        outside.write_text("aiohttp==3.9.5\n")
        report = self.run_check(dependency_lock={"path": "../outside-lock.txt",
                                                 "sha256": sha256_file(outside)})
        self.assertFalse(report.ok)
        self.assertIn("dependency_lock_outside_build_context", self.codes(report))

    def test_hashed_file_absolute_outside_path_is_rejected(self):
        outside = self.root / "outside-override.yml"
        outside.write_text(OVERRIDE_COMPOSE)
        report = self.run_check(override={"path": str(outside), "sha256": sha256_file(outside)})
        self.assertFalse(report.ok)
        self.assertIn("override_outside_build_context", self.codes(report))

    def test_regular_files_inside_the_context_still_pass(self):
        report = self.run_check()
        self.assertTrue(report.ok, report.render())

    # --- missing fields ---------------------------------------------------

    def test_missing_required_fields_are_reported_individually(self):
        for field in ("source_commit", "build_context", "dependency_lock", "override",
                      "compose", "expected_baseline", "observed_baseline", "candidate"):
            with self.subTest(field=field):
                report = self.run_check(**{field: None})
                self.assertFalse(report.ok)
                self.assertIn("missing_field", self.codes(report))
                self.assertTrue(any(field in failure.message for failure in report.failures))

    def test_missing_nested_fields_are_reported(self):
        for path, overrides in (
            ("build_context.path", {"build_context": {"mode": "incremental_web"}}),
            ("build_context.mode", {"build_context": {"path": str(self.context)}}),
            ("dependency_lock.sha256", {"dependency_lock": {"path": "locks/runtime-py311-linux-x86_64.txt"}}),
            ("override.sha256", {"override": {"path": "deploy/jindan-v1/web-override.yml"}}),
            ("compose.files", {"compose": {"project": ALLOWED_COMPOSE_PROJECT,
                                           "service": ALLOWED_COMPOSE_SERVICE}}),
            ("candidate.image_id", {"candidate": {}}),
        ):
            with self.subTest(path=path):
                report = self.run_check(**overrides)
                self.assertFalse(report.ok)
                self.assertIn("missing_field", self.codes(report))
                self.assertTrue(any(path in failure.message for failure in report.failures))

    def test_empty_baseline_declaration_is_rejected(self):
        report = self.run_check(expected_baseline={}, observed_baseline={})
        self.assertFalse(report.ok)
        self.assertIn("baseline_missing", self.codes(report))

    def test_unsupported_schema_version_is_rejected(self):
        report = self.run_check(schema_version=2)
        self.assertFalse(report.ok)
        self.assertIn("schema_version_unsupported", self.codes(report))

    # --- manifest cross-check --------------------------------------------

    def manifest_payload(self, **overrides):
        payload = {
            "schema_version": 1,
            "record_status": "CANDIDATE_OBSERVED",
            "source_commit": self.source_commit,
            "image_id": CANDIDATE_IMAGE,
            "image_created": "2026-12-05T00:00:00+00:00",
            "code_fingerprint": BASELINE_FINGERPRINT,
            "dependency_lock_path": "locks/runtime-py311-linux-x86_64.txt",
            "dependency_lock_sha256": sha256_file(self.lock),
            "compose_project": ALLOWED_COMPOSE_PROJECT,
            "compose_service": ALLOWED_COMPOSE_SERVICE,
            "compose_config_hash": "b" * 64,
            "override_path": "deploy/jindan-v1/web-override.yml",
            "override_sha256": sha256_file(self.override),
            "current_baseline": {"image_id": BASELINE_IMAGE, "code_fingerprint": BASELINE_FINGERPRINT},
        }
        payload.update(overrides)
        return payload

    def write_manifest(self, payload):
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps(payload))
        return manifest

    def test_matching_manifest_passes(self):
        manifest = self.write_manifest(self.manifest_payload())
        report = self.run_check(manifest={"path": str(manifest)})
        self.assertTrue(report.ok, report.render())

    def test_manifest_baseline_disagreement_is_rejected(self):
        manifest = self.write_manifest(self.manifest_payload(
            current_baseline={"image_id": "sha256:" + "ab" * 32, "code_fingerprint": BASELINE_FINGERPRINT}))
        report = self.run_check(manifest={"path": str(manifest)})
        self.assertFalse(report.ok)
        self.assertIn("manifest_baseline_mismatch", self.codes(report))

    def test_manifest_source_disagreement_is_rejected(self):
        manifest = self.write_manifest(self.manifest_payload(source_commit="0" * 40))
        report = self.run_check(manifest={"path": str(manifest)})
        self.assertFalse(report.ok)
        self.assertIn("manifest_source_mismatch", self.codes(report))

    def test_unfilled_template_manifest_is_refused_as_evidence(self):
        template = Path(__file__).resolve().parents[1] / "deploy" / "release-manifest.template.json"
        report = self.run_check(manifest={"path": str(template)})
        self.assertFalse(report.ok)
        self.assertIn("manifest_template_not_evidence", self.codes(report))
        self.assertIn("manifest_required_field_null", self.codes(report))

    def test_manifest_record_status_template_values_are_refused(self):
        for status in ("TEMPLATE_UNFILLED", "TEMPLATE", "PLACEHOLDER"):
            with self.subTest(status=status):
                manifest = self.write_manifest(self.manifest_payload(record_status=status))
                report = self.run_check(manifest={"path": str(manifest)})
                self.assertFalse(report.ok)
                self.assertIn("manifest_template_not_evidence", self.codes(report))

    def test_manifest_record_status_is_required(self):
        payload = self.manifest_payload()
        payload.pop("record_status")
        manifest = self.write_manifest(payload)
        report = self.run_check(manifest={"path": str(manifest)})
        self.assertFalse(report.ok)
        self.assertIn("manifest_record_status_missing", self.codes(report))

    def test_manifest_required_field_null_is_refused_field_by_field(self):
        for field in MANIFEST_EVIDENCE_FIELDS:
            with self.subTest(field=field):
                manifest = self.write_manifest(self.manifest_payload(**{field: None}))
                report = self.run_check(manifest={"path": str(manifest)})
                self.assertFalse(report.ok)
                self.assertIn("manifest_required_field_null", self.codes(report))
                self.assertTrue(any(field in failure.message for failure in report.failures))

    def test_passing_preflight_is_not_release_authorization(self):
        report = self.run_check()
        self.assertTrue(report.ok, report.render())
        rendered = report.render()
        self.assertIn("not release authorization", rendered)
        self.assertIn("deploy_vps.sh", rendered)
        self.assertIn("no built-in gate", rendered)

    # --- template ---------------------------------------------------------

    def test_shipped_manifest_template_keeps_unprovable_values_empty(self):
        template = Path(__file__).resolve().parents[1] / "deploy" / "release-manifest.template.json"
        payload = json.loads(template.read_text(encoding="utf-8"))
        self.assertEqual(payload["schema_version"], 1)
        for field in ("source_commit", "image_id", "image_created", "dependency_lock_sha256",
                      "override_sha256", "compose_config_hash"):
            self.assertIsNone(payload[field], field)
        self.assertTrue(payload["unverified_scope"])
        self.assertTrue(payload["history"])
        for record in payload["history"]:
            self.assertIn("recorded_at", record)
            self.assertIn("note", record)

    def test_shipped_manifest_template_is_valid_json_and_yaml_free(self):
        template = Path(__file__).resolve().parents[1] / "deploy" / "release-manifest.template.json"
        payload = json.loads(template.read_text(encoding="utf-8"))
        self.assertNotIn("services", payload)
        self.assertIsInstance(payload["key_file_sha256"], dict)

    def test_shipped_manifest_template_is_not_usable_as_evidence(self):
        template = Path(__file__).resolve().parents[1] / "deploy" / "release-manifest.template.json"
        payload = json.loads(template.read_text(encoding="utf-8"))
        self.assertEqual(payload["record_status"], "TEMPLATE_UNFILLED")
        for field in MANIFEST_EVIDENCE_FIELDS:
            self.assertIsNone(payload[field], field)


if __name__ == "__main__":
    unittest.main()
