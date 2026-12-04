"""Verify the archived evidence as bytes; do not execute or replay the study."""
import hashlib
import json
import unittest
from pathlib import Path

ARCHIVE = Path(__file__).resolve().parents[1] / "research_projects" / "chan3_v1"


class Chan3ArchiveIntegrityTests(unittest.TestCase):
    def test_original_manifests_and_all_archived_artifacts_match(self):
        def check(path, expected):
            with self.subTest(path=path):
                self.assertEqual(hashlib.sha256((ARCHIVE / path).read_bytes()).hexdigest(), expected)

        # Original files from research/chan3-v1 at c88c9bc, not newly generated receipts.
        check("FREEZE.json", "b16f98dab7b5a6782c3b1ac15042228614f7006fbbedb35a2a31024e8e7657f5")
        check("RUN_MANIFEST.json", "f351ee789610e3aa1e5806c768496f622e6fcef165bb8ccd3360edc583455bd3")
        freeze = json.loads((ARCHIVE / "FREEZE.json").read_text(encoding="utf-8"))
        run = json.loads((ARCHIVE / "RUN_MANIFEST.json").read_text(encoding="utf-8"))
        for name, digest in freeze["hashes"].items():
            check(name, digest)
        for name, digest in run["result_hashes"].items():
            check(Path("results") / name, digest)
        check("REPORT.md", run["report_sha256"])
        check("data_manifest.json", run["data_manifest_sha256"])
