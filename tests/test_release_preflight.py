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
        (self.repo / "README.md").write_text("fixture\n")
        self._git("add", "README.md")
        self._git("-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid",
                  "-c", "commit.gpgsign=false", "commit", "-q", "-m", "fixture")
        self.source_commit = self._git("rev-parse", "HEAD").strip()

        self.context = self.root / "context"
        (self.context / "public" / "site").mkdir(parents=True)
        (self.context / "deploy" / "jindan-v1").mkdir(parents=True)
        (self.context / "locks").mkdir(parents=True)
        (self.context / "app.py").write_text("# fixture\n")
        (self.context / "jindan_web.py").write_text("# fixture\n")
        (self.context / "public" / "site" / "index.html").write_text("<html></html>\n")
        (self.context / "docker-compose.yml").write_text(BASE_COMPOSE)
        (self.context / "deploy" / "jindan-v1" / "web-override.yml").write_text(OVERRIDE_COMPOSE)
        (self.context / "deploy" / "jindan-v1" / "compose.yml").write_text(COLLECTOR_COMPOSE)
        self.lock = self.context / "locks" / "runtime-py311-linux-x86_64.txt"
        self.lock.write_text("aiohttp==3.9.5\n")
        self.override = self.context / "deploy" / "jindan-v1" / "web-override.yml"
        self.revision = self.context / ".codex-source-revision.json"
        self.revision.write_text(json.dumps({"commit": self.source_commit}))

    def _git(self, *args):
        result = subprocess.run(["git", "-C", str(self.repo), *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def intent(self, **overrides):
        payload = {
            "schema_version": 1,
            "source_commit": self.source_commit,
            "build_context": {"path": str(self.context), "mode": "incremental_web"},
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
        (self.context / "Dockerfile").write_text("FROM python:3.11-slim\n")
        (self.context / "sites" / "lianqi").mkdir(parents=True)
        (self.context / "sites" / "lianqi" / "package.json").write_text("{}\n")
        (self.context / "sites" / "lianqi" / "pnpm-lock.yaml").write_text("lockfileVersion: '9.0'\n")
        (self.context / ".dockerignore").write_text("public/site/\n")
        report = self.run_check(build_context={"path": str(self.context), "mode": "full"})
        self.assertTrue(report.ok, report.render())

    def test_preflight_is_read_only_and_writes_nothing_into_the_context(self):
        before = {path: path.stat().st_mtime_ns for path in self.context.rglob("*") if path.is_file()}
        report = self.run_check()
        self.assertTrue(report.ok, report.render())
        after = {path: path.stat().st_mtime_ns for path in self.context.rglob("*") if path.is_file()}
        self.assertEqual(before, after)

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
        report = self.run_check()
        self.assertFalse(report.ok)
        self.assertIn("build_context_dockerignore_excludes_required_entry", self.codes(report))

    def test_candidate_image_equal_to_the_running_baseline_is_rejected(self):
        report = self.run_check(candidate={"image_id": BASELINE_IMAGE})
        self.assertFalse(report.ok)
        self.assertIn("candidate_equals_baseline", self.codes(report))

    def test_source_mounted_into_the_container_is_rejected(self):
        (self.context / "docker-compose.yml").write_text(
            BASE_COMPOSE + "      - ./app.py:/app/app.py\n")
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

    # --- stale host copy --------------------------------------------------

    def test_stale_host_source_copy_cannot_be_used_as_a_verified_context(self):
        self.revision.write_text(json.dumps(STALE_HOST_REVISION))
        report = self.run_check()
        self.assertFalse(report.ok)
        self.assertIn("build_context_revision_mismatch", self.codes(report))
        message = " ".join(failure.message for failure in report.failures)
        self.assertIn(STALE_HOST_REVISION["commit"], message)
        self.assertIn(self.source_commit, message)

    def test_context_without_any_provenance_evidence_is_rejected(self):
        self.revision.unlink()
        report = self.run_check()
        self.assertFalse(report.ok)
        self.assertIn("build_context_provenance_unverified", self.codes(report))

    def test_git_checkout_at_the_candidate_commit_is_accepted_as_provenance(self):
        self.revision.unlink()
        shutil.copytree(self.repo / ".git", self.context / ".git")
        self._git_in_context("update-ref", "refs/heads/main", self.source_commit)
        report = self.run_check()
        self.assertTrue(report.ok, report.render())

    def _git_in_context(self, *args):
        result = subprocess.run(["git", "-C", str(self.context), *args], capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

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

    def test_manifest_baseline_disagreement_is_rejected(self):
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps({
            "schema_version": 1,
            "source_commit": self.source_commit,
            "current_baseline": {"image_id": "sha256:" + "ab" * 32, "code_fingerprint": BASELINE_FINGERPRINT},
        }))
        report = self.run_check(manifest={"path": str(manifest)})
        self.assertFalse(report.ok)
        self.assertIn("manifest_baseline_mismatch", self.codes(report))

    def test_manifest_source_disagreement_is_rejected(self):
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps({
            "schema_version": 1,
            "source_commit": "0" * 40,
            "current_baseline": {"image_id": BASELINE_IMAGE, "code_fingerprint": BASELINE_FINGERPRINT},
        }))
        report = self.run_check(manifest={"path": str(manifest)})
        self.assertFalse(report.ok)
        self.assertIn("manifest_source_mismatch", self.codes(report))

    def test_matching_manifest_passes(self):
        manifest = self.root / "manifest.json"
        manifest.write_text(json.dumps({
            "schema_version": 1,
            "source_commit": self.source_commit,
            "current_baseline": {"image_id": BASELINE_IMAGE, "code_fingerprint": BASELINE_FINGERPRINT},
        }))
        report = self.run_check(manifest={"path": str(manifest)})
        self.assertTrue(report.ok, report.render())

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


if __name__ == "__main__":
    unittest.main()
