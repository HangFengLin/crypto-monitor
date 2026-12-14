"""P1 experiment registry + unified validation runner acceptance (B1–B3)."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tools import experiment_registry as registry
from tools import validation_runner as runner


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _write_json(path: Path, payload: object) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    path.write_text(raw, encoding="utf-8")
    return hashlib.sha256(path.read_bytes()).hexdigest()


class FundingEvidenceDigestTest(unittest.TestCase):
    def test_digest_concatenation_order_is_exchange_symbol_sorted(self):
        contract = {
            "funding_evidence": {
                "okx": {
                    "ETH-USDT-SWAP": {"path": "e.json", "sha256": "sha_eth"},
                    "BTC-USDT-SWAP": {"path": "b.json", "sha256": "sha_btc"},
                },
                "binance": {
                    "ETHUSDT": {"path": "be.json", "sha256": "sha_beth"},
                    "BTCUSDT": {"path": "bb.json", "sha256": "sha_bbtc"},
                },
            }
        }
        digest = registry.funding_evidence_digest(contract)
        expected_body = (
            "binance\tBTCUSDT\tsha_bbtc\n"
            "binance\tETHUSDT\tsha_beth\n"
            "okx\tBTC-USDT-SWAP\tsha_btc\n"
            "okx\tETH-USDT-SWAP\tsha_eth\n"
        )
        self.assertEqual(digest, _sha256_text(expected_body))

    def test_digest_empty_when_no_bindings(self):
        self.assertEqual(registry.funding_evidence_digest({}), "")
        self.assertEqual(registry.funding_evidence_digest({"funding_evidence": {}}), "")


class RegistryAppendReadTest(unittest.TestCase):
    def test_append_and_latest_by_id(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "experiment_registry.jsonl"
            first = registry.make_record(
                experiment_id="exp_20260101T000000Z_abcd",
                hypothesis_one_liner="h1",
                layer="L1",
                status="pending",
                authority="not_publishable",
            )
            second = {**first, "status": "running", "recorded_at": "2026-01-01T00:00:01Z"}
            third = {**first, "status": "succeeded", "recorded_at": "2026-01-01T00:00:02Z"}
            registry.append_record(path, first)
            registry.append_record(path, second)
            registry.append_record(path, third)
            other = registry.make_record(
                experiment_id="exp_20260101T000000Z_zzzz",
                hypothesis_one_liner="other",
                layer="L0",
                status="pending",
                authority="research_only",
            )
            registry.append_record(path, other)
            latest = registry.latest_record(path, "exp_20260101T000000Z_abcd")
            self.assertEqual(latest["status"], "succeeded")
            self.assertEqual(registry.latest_record(path, "exp_20260101T000000Z_zzzz")["status"], "pending")

    def test_sidecar_written_for_runner_and_backfill_paths(self):
        with tempfile.TemporaryDirectory() as directory:
            report_dir = Path(directory) / "report"
            report_dir.mkdir()
            record = registry.make_record(
                experiment_id="exp_20260101T000000Z_side",
                hypothesis_one_liner="side",
                layer="L1",
                status="succeeded",
                authority="not_publishable",
                registration_mode="backfill",
            )
            sidecar = registry.write_sidecar(report_dir, record)
            self.assertTrue(sidecar.exists())
            self.assertEqual(json.loads(sidecar.read_text(encoding="utf-8"))["id"], record["id"])


class FormalConclusionTest(unittest.TestCase):
    def test_formal_conclusion_requires_three_conditions(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            exp_id = "exp_20260101T000000Z_form"
            registry.append_record(
                path,
                registry.make_record(
                    experiment_id=exp_id,
                    hypothesis_one_liner="h",
                    layer="L1",
                    status="succeeded",
                    authority="not_publishable",
                ),
            )
            self.assertTrue(
                registry.is_formal_conclusion(
                    experiment_registry_id=exp_id,
                    registry_path=path,
                    registry_missing=False,
                )
            )
            self.assertFalse(
                registry.is_formal_conclusion(
                    experiment_registry_id=None,
                    registry_path=path,
                    registry_missing=False,
                )
            )
            self.assertFalse(
                registry.is_formal_conclusion(
                    experiment_registry_id=exp_id,
                    registry_path=path,
                    registry_missing=True,
                )
            )
            registry.append_record(
                path,
                registry.make_record(
                    experiment_id=exp_id,
                    hypothesis_one_liner="h",
                    layer="L1",
                    status="failed",
                    authority="not_publishable",
                    conclusion="evaluation_error",
                ),
            )
            self.assertFalse(
                registry.is_formal_conclusion(
                    experiment_registry_id=exp_id,
                    registry_path=path,
                    registry_missing=False,
                )
            )


class AuthorityGateTest(unittest.TestCase):
    def test_l0_rejects_non_research_only(self):
        with self.assertRaises(registry.RegistryRejected):
            registry.validate_authority(layer="L0", authority="not_publishable")
        with self.assertRaises(registry.RegistryRejected):
            registry.validate_authority(layer="L0", authority="promotion_candidate")
        registry.validate_authority(layer="L0", authority="research_only")

    def test_l1_default_not_publishable_and_promotion_needs_note(self):
        registry.validate_authority(layer="L1", authority="not_publishable")
        with self.assertRaises(registry.RegistryRejected):
            registry.validate_authority(
                layer="L1",
                authority="promotion_candidate",
                prior_exposure_note="",
            )
        # A prior_exposure_note alone no longer opens promotion: the four
        # 三道门 gate fields are required (see tests/test_three_gates_promotion.py).
        with self.assertRaises(registry.RegistryRejected) as caught:
            registry.validate_authority(
                layer="L1",
                authority="promotion_candidate",
                prior_exposure_note="exposed relative to 20260621",
            )
        self.assertIn("three-gate fields", str(caught.exception))
        registry.validate_authority(
            layer="L1",
            authority="promotion_candidate",
            prior_exposure_note="exposed relative to 20260621",
            gate1_verdict="pass",
            gate2_path_evidence_ref={"path": "reports/path_evidence.json", "sha256": "a" * 64},
            gate3_oos_window={"start": "2026-06-21", "end": "2026-12-31"},
            drawdown_hard_caps={
                "per_trade": {"value": 0.02, "basis": "账户净值%"},
                "intraday": {"value": 0.05, "basis": "账户净值%，UTC 切日"},
                "portfolio": {"value": 0.15, "basis": "峰谷 MDD"},
            },
        )


class RunnerHardRejectTest(unittest.TestCase):
    def test_non_smoke_l1_without_registry_id_hard_rejects(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            universe = root / "universe_snapshot.json"
            contract = root / "account_contract.json"
            _write_json(universe, {"binance": ["BTCUSDT"], "okx": []})
            _write_json(
                contract,
                {
                    "schema_version": 1,
                    "research_only": True,
                    "funding_evidence": {},
                },
            )
            registry_path = root / "registry.jsonl"
            with patch.object(runner, "invoke_strategy_validation", side_effect=AssertionError("must not run")):
                with patch.object(runner, "generate_experiment_id", return_value=None):
                    result = runner.run_validation_local(
                        [
                            "--universe-snapshot",
                            str(universe),
                            "--account-contract",
                            str(contract),
                            "--hypothesis",
                            "must reject",
                            "--layer",
                            "L1",
                            "--registry",
                            str(registry_path),
                            "--project-root",
                            str(root),
                            "--skip-resource-check",
                        ]
                    )
            self.assertEqual(result.exit_code, 2)
            self.assertIn("registry_rejected", result.conclusion)
            self.assertFalse(hasattr(runner, "_ran"))

    def test_expect_sha_mismatch_fails_before_run(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            universe = root / "universe_snapshot.json"
            contract = root / "account_contract.json"
            universe_sha = _write_json(universe, {"binance": ["BTCUSDT"], "okx": []})
            contract_sha = _write_json(
                contract,
                {"schema_version": 1, "research_only": True, "funding_evidence": {}},
            )
            registry_path = root / "registry.jsonl"
            with patch.object(runner, "invoke_strategy_validation", side_effect=AssertionError("must not run")):
                result = runner.run_validation_local(
                    [
                        "--universe-snapshot",
                        str(universe),
                        "--account-contract",
                        str(contract),
                        "--hypothesis",
                        "sha mismatch",
                        "--layer",
                        "L1",
                        "--registry",
                        str(registry_path),
                        "--project-root",
                        str(root),
                        "--expect-universe-sha256",
                        "0" * 64,
                        "--expect-contract-sha256",
                        contract_sha,
                        "--skip-resource-check",
                        "--allow-overlap",
                    ]
                )
            self.assertNotEqual(result.exit_code, 0)
            self.assertIn("universe", result.conclusion.lower())
            result2 = runner.run_validation_local(
                [
                    "--universe-snapshot",
                    str(universe),
                    "--account-contract",
                    str(contract),
                    "--hypothesis",
                    "sha mismatch contract",
                    "--layer",
                    "L1",
                    "--registry",
                    str(registry_path),
                    "--project-root",
                    str(root),
                    "--expect-universe-sha256",
                    universe_sha,
                    "--expect-contract-sha256",
                    "1" * 64,
                    "--skip-resource-check",
                    "--allow-overlap",
                ]
            )
            self.assertNotEqual(result2.exit_code, 0)
            self.assertIn("contract", result2.conclusion.lower())

    def test_overlap_rejects_second_l1_runner(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            universe = root / "universe_snapshot.json"
            contract = root / "account_contract.json"
            _write_json(universe, {"binance": ["BTCUSDT"], "okx": []})
            _write_json(contract, {"schema_version": 1, "research_only": True, "funding_evidence": {}})
            registry_path = root / "registry.jsonl"

            def fake_overlap(_reports_dir: Path) -> bool:
                return True

            with patch.object(runner, "invoke_strategy_validation", side_effect=AssertionError("must not run")):
                result = runner.run_validation_local(
                    [
                        "--universe-snapshot",
                        str(universe),
                        "--account-contract",
                        str(contract),
                        "--hypothesis",
                        "overlap",
                        "--layer",
                        "L1",
                        "--registry",
                        str(registry_path),
                        "--project-root",
                        str(root),
                        "--skip-resource-check",
                        "--overlap-detector",
                        "inject",
                    ],
                    overlap_detector=fake_overlap,
                )
            self.assertNotEqual(result.exit_code, 0)
            self.assertIn("overlap", result.conclusion.lower())

    def test_runner_never_auto_writes_promotion_candidate(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            universe = root / "universe_snapshot.json"
            contract = root / "account_contract.json"
            _write_json(universe, {"binance": ["BTCUSDT"], "okx": []})
            _write_json(contract, {"schema_version": 1, "research_only": True, "funding_evidence": {}})
            registry_path = root / "registry.jsonl"
            report_dir = root / "reports" / "strategy_validation_fixture"
            report_dir.mkdir(parents=True)
            manifest_path = report_dir / "manifest.json"
            _write_json(manifest_path, {"ok": True})

            def fake_invoke(cmd, **kwargs):
                return runner.InvokeResult(returncode=0, report_dir=report_dir, stdout="", stderr="")

            with patch.object(runner, "invoke_strategy_validation", side_effect=fake_invoke):
                result = runner.run_validation_local(
                    [
                        "--universe-snapshot",
                        str(universe),
                        "--account-contract",
                        str(contract),
                        "--hypothesis",
                        "no promo",
                        "--layer",
                        "L1",
                        "--registry",
                        str(registry_path),
                        "--project-root",
                        str(root),
                        "--skip-resource-check",
                        "--allow-overlap",
                    ]
                )
            self.assertEqual(result.exit_code, 0)
            lines = [
                json.loads(line)
                for line in registry_path.read_text(encoding="utf-8").splitlines()
                if line.strip()
            ]
            self.assertTrue(lines)
            for row in lines:
                self.assertNotEqual(row.get("authority"), "promotion_candidate")
            self.assertEqual(lines[-1]["authority"], "not_publishable")

    def test_l0_authority_non_research_only_rejected_by_runner(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            universe = root / "universe_snapshot.json"
            _write_json(universe, {"binance": ["BTCUSDT"], "okx": []})
            registry_path = root / "registry.jsonl"
            result = runner.run_validation_local(
                [
                    "--universe-snapshot",
                    str(universe),
                    "--hypothesis",
                    "l0 bad authority",
                    "--layer",
                    "L0",
                    "--smoke",
                    "--authority",
                    "not_publishable",
                    "--registry",
                    str(registry_path),
                    "--project-root",
                    str(root),
                    "--skip-resource-check",
                    "--allow-overlap",
                ]
            )
            self.assertNotEqual(result.exit_code, 0)
            self.assertIn("registry_rejected", result.conclusion)


class RunnerCommandAssemblyTest(unittest.TestCase):
    def test_command_assembly_snapshot(self):
        cmd = runner.build_strategy_validation_command(
            project_root=Path("/proj"),
            experiment_registry_id="exp_20260101T000000Z_cmd",
            universe_snapshot=Path("/proj/experiments/universe_snapshot.json"),
            account_contract=Path("/proj/experiments/account_contract.json"),
            start="2024-06-20",
            end="2026-06-20",
            seed=20260620,
            bootstrap_iterations=2000,
            data_workers=4,
            evaluation_workers=4,
            data_executor="process",
            cache_dir="runtime/backtest-data",
            reports_dir="reports",
            smoke=False,
            extra_args=[],
        )
        self.assertEqual(
            cmd,
            [
                "python3",
                "strategy_validation.py",
                "--universe-snapshot",
                "/proj/experiments/universe_snapshot.json",
                "--account-contract",
                "/proj/experiments/account_contract.json",
                "--start",
                "2024-06-20",
                "--end",
                "2026-06-20",
                "--seed",
                "20260620",
                "--bootstrap-iterations",
                "2000",
                "--data-workers",
                "4",
                "--evaluation-workers",
                "4",
                "--data-executor",
                "process",
                "--cache-dir",
                "runtime/backtest-data",
                "--reports-dir",
                "reports",
                "--experiment-registry-id",
                "exp_20260101T000000Z_cmd",
            ],
        )


class BareStrategyValidationRegistryTest(unittest.TestCase):
    def test_bare_call_without_id_sets_registry_missing_and_no_authority_path(self):
        import strategy_validation as validation

        manifest = {}
        validation.apply_registry_manifest_fields(manifest, experiment_registry_id=None)
        self.assertTrue(manifest.get("registry_missing") is True)
        self.assertNotIn("experiment_registry_id", manifest)

        manifest2 = {}
        validation.apply_registry_manifest_fields(manifest2, experiment_registry_id="exp_x")
        self.assertEqual(manifest2.get("experiment_registry_id"), "exp_x")
        self.assertNotIn("registry_missing", manifest2)

        self.assertFalse(
            validation.allows_authoritative_candidate_path(experiment_registry_id=None, smoke=False)
        )
        self.assertTrue(
            validation.allows_authoritative_candidate_path(experiment_registry_id="exp_x", smoke=False)
        )
        text = validation.registry_degraded_summary_text()
        self.assertNotIn("晋级通过", text)
        self.assertNotIn("正式结论 / 晋级通过", text)
        self.assertIn("registry_missing=true", text)
        self.assertIn("不具备正式结论资格", text)

    def _render_candidate_passed_report(self, *, registry_missing: bool, experiment_registry_id: str | None):
        import pandas as pd

        import strategy_validation as validation

        with tempfile.TemporaryDirectory() as directory:
            output_dir = Path(directory) / "report"
            (output_dir / "account_replays").mkdir(parents=True)
            manifest = {
                "start": "2024-06-20T00:00:00+00:00",
                "end": "2026-06-20T00:00:00+00:00",
                "interval": "15m",
                "binance_symbols": 1,
                "okx_symbols_evaluated": 0,
                "bootstrap_iterations": 10,
                "bootstrap_seed": 1,
                "min_group_trades": 30,
                "execution_metadata": {},
                "coverage_gate": {},
                "sample_authority": "exposed_historical_diagnostic",
            }
            if registry_missing:
                validation.apply_registry_manifest_fields(manifest, experiment_registry_id=None)
            else:
                validation.apply_registry_manifest_fields(
                    manifest, experiment_registry_id=experiment_registry_id or "exp_registered"
                )
            test_summary = {"status": "candidate_passed", "selected_candidate": "microstructure_required"}
            path = validation.render_report(
                output_dir,
                manifest,
                pd.DataFrame(),
                pd.DataFrame(),
                test_summary,
                pd.DataFrame(),
            )
            html = path.read_text(encoding="utf-8")
            return html, manifest

    def test_render_report_degrades_when_registry_missing_and_candidate_passed(self):
        import strategy_validation as validation

        html, manifest = self._render_candidate_passed_report(
            registry_missing=True, experiment_registry_id=None
        )
        self.assertTrue(manifest.get("registry_missing") is True)
        self.assertIn(validation.registry_degraded_summary_text(), html)
        self.assertIn("registry_missing=true", html)
        self.assertIn(validation.registry_degraded_decision_label(), html)
        self.assertIn(validation.registry_degraded_findings_heading(), html)
        self.assertNotIn("已生成研究候选文件", html)
        self.assertNotIn("候选通过全部最终门槛", html)
        self.assertNotIn(">候选通过<", html)
        self.assertNotIn("正式通过", html)
        self.assertNotIn("晋级通过", html)
        self.assertFalse(
            validation.allows_authoritative_candidate_path(experiment_registry_id=None, smoke=False)
        )

    def test_render_report_keeps_formal_copy_when_registered(self):
        html, manifest = self._render_candidate_passed_report(
            registry_missing=False, experiment_registry_id="exp_registered"
        )
        self.assertEqual(manifest.get("experiment_registry_id"), "exp_registered")
        self.assertNotIn("registry_missing", manifest)
        self.assertIn("已生成研究候选文件", html)
        self.assertIn("候选通过全部最终门槛", html)
        self.assertIn("候选通过", html)
        self.assertNotIn("不具备正式结论资格", html)


class BackfillRegistryTest(unittest.TestCase):
    def test_default_backfill_preserves_manifest_bytes(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report_dir = root / "strategy_validation_20261205T171044Z"
            report_dir.mkdir()
            manifest_path = report_dir / "manifest.json"
            before = _write_json(
                manifest_path,
                {
                    "start": "2024-06-20T00:00:00+00:00",
                    "end": "2026-06-20T00:00:00+00:00",
                    "bootstrap_seed": 20260620,
                    "bootstrap_iterations": 2000,
                    "coverage_semantics": "keep-me",
                },
            )
            registry_path = root / "registry.jsonl"
            universe = root / "universe_snapshot.json"
            contract = root / "account_contract.json"
            universe_sha = _write_json(universe, {"binance": ["BTCUSDT"]})
            contract_sha = _write_json(contract, {"schema_version": 1, "funding_evidence": {}})
            record = runner.backfill_registry(
                report_dir=report_dir,
                registry_path=registry_path,
                hypothesis_one_liner="phase2 backfill sample",
                attempt_index=3,
                prior_exposure_note="relative to 20260621 already exposed; not strategy validity proof",
                universe_snapshot=universe,
                account_contract=contract,
                mutate_manifest=False,
            )
            after = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            self.assertEqual(before, after)
            self.assertFalse(record["manifest_mutated"])
            self.assertEqual(record["manifest_sha256"], before)
            self.assertEqual(record["registration_mode"], "backfill")
            self.assertEqual(record["layer"], "L1")
            self.assertEqual(record["authority"], "not_publishable")
            self.assertEqual(record["universe_sha256"], universe_sha)
            self.assertEqual(record["contract_sha256"], contract_sha)
            sidecar = report_dir / "registry_record.json"
            self.assertTrue(sidecar.exists())
            self.assertEqual(json.loads(sidecar.read_text(encoding="utf-8"))["id"], record["id"])

    def test_mutate_manifest_whitelist_and_before_after(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report_dir = root / "strategy_validation_fixture"
            report_dir.mkdir()
            manifest_path = report_dir / "manifest.json"
            original = {
                "coverage_semantics": "keep-me",
                "test_summary": {"status": "baseline_retained"},
                "gate": {"x": 1},
            }
            before = _write_json(manifest_path, original)
            registry_path = root / "registry.jsonl"
            universe = root / "universe_snapshot.json"
            contract = root / "account_contract.json"
            _write_json(universe, {"binance": ["BTCUSDT"]})
            _write_json(contract, {"schema_version": 1, "funding_evidence": {}})
            record = runner.backfill_registry(
                report_dir=report_dir,
                registry_path=registry_path,
                hypothesis_one_liner="authorized mutate",
                attempt_index=1,
                prior_exposure_note="relative to 20260621 already exposed",
                universe_snapshot=universe,
                account_contract=contract,
                mutate_manifest=True,
            )
            payload = json.loads(manifest_path.read_text(encoding="utf-8"))
            after = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
            self.assertTrue(record["manifest_mutated"])
            self.assertEqual(record["manifest_sha256_before"], before)
            self.assertEqual(record["manifest_sha256_after"], after)
            self.assertEqual(payload["experiment_registry_id"], record["id"])
            self.assertTrue(payload.get("registry_backfill") is True)
            self.assertEqual(payload["coverage_semantics"], "keep-me")
            self.assertEqual(payload["test_summary"], {"status": "baseline_retained"})
            self.assertEqual(payload["gate"], {"x": 1})
            allowed_new = {"experiment_registry_id", "registry_backfill"}
            self.assertTrue(set(payload) - set(original) <= allowed_new)


if __name__ == "__main__":
    unittest.main()
