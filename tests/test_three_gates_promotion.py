"""三道门 promotion gate acceptance: fail-closed on the four P1 gate fields.

Covers the documented pass path, every per-field rejection class (missing /
null / blank / wrong type / wrong structure / non-passing value), bypass
attempts against the real write path, and the requirement that non-promotion
history stays readable.
"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any

from tools import experiment_registry as registry
from tools import three_gates

PRIOR_EXPOSURE_NOTE = "relative to 2024-06-20→2026-06-20 permanently exposed"
_MISSING_KEY = object()


def _valid_gate_fields() -> dict[str, Any]:
    return {
        "gate1_verdict": "pass",
        "gate2_path_evidence_ref": {
            "path": "reports/path_evidence/mfe_mae_attribution.json",
            "sha256": "a" * 64,
        },
        "gate3_oos_window": {"start": "2026-06-21", "end": "2026-12-31"},
        "drawdown_hard_caps": {
            "per_trade": {"value": 0.02, "basis": "账户净值%"},
            "intraday": {"value": 0.05, "basis": "账户净值%，UTC 切日"},
            "portfolio": {"value": 0.15, "basis": "峰谷 MDD"},
        },
    }


def _promotion_record(**overrides: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "id": "exp_20261214T000000Z_gate",
        "layer": "L1",
        "status": "succeeded",
        "authority": "promotion_candidate",
        "prior_exposure_note": PRIOR_EXPOSURE_NOTE,
        **_valid_gate_fields(),
    }
    record.update(overrides)
    return record


def _without(record: dict[str, Any], field: str) -> dict[str, Any]:
    trimmed = dict(record)
    trimmed.pop(field, None)
    return trimmed


def _mutated(field: str, value: Any) -> dict[str, Any]:
    fields = _valid_gate_fields()
    fields[field] = value
    return fields


class ValidGateFieldsTest(unittest.TestCase):
    def test_collect_returns_no_errors_for_documented_shape(self):
        self.assertEqual(three_gates.collect_gate_field_errors(_valid_gate_fields()), [])
        three_gates.validate_promotion_gate_fields(_valid_gate_fields())

    def test_valid_window_before_the_exposed_window_is_accepted(self):
        fields = _mutated("gate3_oos_window", {"start": "2023-01-01", "end": "2024-06-19"})
        self.assertEqual(three_gates.collect_gate_field_errors(fields), [])

    def test_valid_promotion_passes_authority_record_and_append(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            registry.validate_authority(
                layer="L1",
                authority="promotion_candidate",
                prior_exposure_note=PRIOR_EXPOSURE_NOTE,
                **_valid_gate_fields(),
            )
            record = registry.make_record(
                experiment_id="exp_20261214T000000Z_ok",
                hypothesis_one_liner="three gates green",
                layer="L1",
                status="succeeded",
                authority="promotion_candidate",
                prior_exposure_note=PRIOR_EXPOSURE_NOTE,
                **_valid_gate_fields(),
            )
            self.assertEqual(record["gate1_verdict"], "pass")
            self.assertEqual(record["authority"], "promotion_candidate")
            registry.append_record(path, record)
            rows = registry.iter_records(path)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["gate3_oos_window"], {"start": "2026-06-21", "end": "2026-12-31"})

    def test_direct_append_of_fully_gated_promotion_row_is_accepted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            registry.append_record(path, _promotion_record())
            rows = registry.iter_records(path)
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["authority"], "promotion_candidate")
            self.assertEqual(registry.promotion_gate_errors(rows[0]), [])

    def test_non_promotion_paths_are_unchanged_and_need_no_gate_fields(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            l0 = registry.make_record(
                experiment_id="exp_20261214T000000Z_l0",
                hypothesis_one_liner="l0 diagnostic",
                layer="L0",
                status="pending",
            )
            l1 = registry.make_record(
                experiment_id="exp_20261214T000000Z_l1",
                hypothesis_one_liner="l1 default",
                layer="L1",
                status="pending",
            )
            registry.append_record(path, l0)
            registry.append_record(path, l1)
            rows = registry.iter_records(path)
            self.assertEqual([row["authority"] for row in rows], ["research_only", "not_publishable"])


class Gate1VerdictTest(unittest.TestCase):
    def test_missing_null_blank_and_non_passing_are_rejected(self):
        cases: list[tuple[str, dict[str, Any], Any]] = [
            ("missing", {k: v for k, v in _valid_gate_fields().items() if k != "gate1_verdict"}, _MISSING_KEY),
            ("null", _mutated("gate1_verdict", None), None),
            ("empty", _mutated("gate1_verdict", ""), ""),
            ("blank", _mutated("gate1_verdict", "   "), "   "),
            ("wrong type int", _mutated("gate1_verdict", 1), 1),
            ("wrong type bool", _mutated("gate1_verdict", True), True),
            ("wrong type dict", _mutated("gate1_verdict", {"verdict": "pass"}), {"verdict": "pass"}),
            ("wrong type list", _mutated("gate1_verdict", ["pass"]), ["pass"]),
            ("not passing", _mutated("gate1_verdict", "fail"), "fail"),
            ("not passing", _mutated("gate1_verdict", "blocked"), "blocked"),
            ("not passing", _mutated("gate1_verdict", "not_run"), "not_run"),
            ("not passing", _mutated("gate1_verdict", "pass?"), "pass?"),
        ]
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            for label, fields, raw in cases:
                with self.subTest(label):
                    errors = three_gates.collect_gate_field_errors(fields)
                    self.assertTrue(any("gate1_verdict" in error for error in errors), errors)
                    with self.assertRaises(registry.RegistryRejected) as caught:
                        registry.validate_authority(
                            layer="L1",
                            authority="promotion_candidate",
                            prior_exposure_note=PRIOR_EXPOSURE_NOTE,
                            **fields,
                        )
                    self.assertIn("gate1_verdict", str(caught.exception))
                    record = _promotion_record()
                    if raw is _MISSING_KEY:
                        record.pop("gate1_verdict")
                    else:
                        record["gate1_verdict"] = raw
                    with self.assertRaises(registry.RegistryRejected):
                        registry.append_record(path, record)
                    self.assertFalse(path.exists())


class Gate2PathEvidenceTest(unittest.TestCase):
    def test_missing_null_empty_and_malformed_references_are_rejected(self):
        cases: list[tuple[str, Any]] = [
            ("null", None),
            ("empty string", ""),
            ("blank string", "   "),
            ("string reference", "reports/path_evidence.json"),
            ("empty object", {}),
            ("list", ["reports/path_evidence.json"]),
            ("missing path", {"sha256": "a" * 64}),
            ("missing sha256", {"path": "reports/path_evidence.json"}),
            ("blank path", {"path": "  ", "sha256": "a" * 64}),
            ("path wrong type", {"path": 12, "sha256": "a" * 64}),
            ("sha wrong type", {"path": "p.json", "sha256": 123}),
            ("sha too short", {"path": "p.json", "sha256": "a" * 63}),
            ("sha not hex", {"path": "p.json", "sha256": "z" * 64}),
            ("unknown key", {"path": "p.json", "sha256": "a" * 64, "note": "x"}),
        ]
        for label, value in cases:
            with self.subTest(label):
                fields = _mutated("gate2_path_evidence_ref", value)
                errors = three_gates.collect_gate_field_errors(fields)
                self.assertTrue(any("gate2_path_evidence_ref" in error for error in errors), errors)
                with self.assertRaises(registry.RegistryRejected) as caught:
                    registry.validate_authority(
                        layer="L1",
                        authority="promotion_candidate",
                        prior_exposure_note=PRIOR_EXPOSURE_NOTE,
                        **fields,
                    )
                self.assertIn("gate2_path_evidence_ref", str(caught.exception))

        missing = {k: v for k, v in _valid_gate_fields().items() if k != "gate2_path_evidence_ref"}
        errors = three_gates.collect_gate_field_errors(missing)
        self.assertTrue(any("gate2_path_evidence_ref: missing" in error for error in errors), errors)


class Gate3OosWindowTest(unittest.TestCase):
    def test_missing_null_empty_and_malformed_windows_are_rejected(self):
        cases: list[tuple[str, Any]] = [
            ("null", None),
            ("empty string", ""),
            ("empty object", {}),
            ("list", ["2026-06-21", "2026-12-31"]),
            ("missing start", {"end": "2026-12-31"}),
            ("missing end", {"start": "2026-06-21"}),
            ("blank start", {"start": "  ", "end": "2026-12-31"}),
            ("start wrong type", {"start": 20260621, "end": "2026-12-31"}),
            ("unparseable", {"start": "2026-13-45", "end": "2026-12-31"}),
            ("reversed", {"start": "2026-12-31", "end": "2026-06-21"}),
            ("zero length", {"start": "2026-06-21", "end": "2026-06-21"}),
            ("unknown key", {"start": "2026-06-21", "end": "2026-12-31", "seed": 1}),
        ]
        for label, value in cases:
            with self.subTest(label):
                fields = _mutated("gate3_oos_window", value)
                errors = three_gates.collect_gate_field_errors(fields)
                self.assertTrue(any("gate3_oos_window" in error for error in errors), errors)

        missing = {k: v for k, v in _valid_gate_fields().items() if k != "gate3_oos_window"}
        errors = three_gates.collect_gate_field_errors(missing)
        self.assertTrue(any("gate3_oos_window: missing" in error for error in errors), errors)

    def test_windows_touching_or_inside_the_permanently_exposed_window_are_rejected(self):
        cases: list[tuple[str, dict[str, str]]] = [
            ("inside", {"start": "2025-01-01", "end": "2025-12-31"}),
            ("whole exposed window", {"start": "2024-06-20", "end": "2026-06-20"}),
            ("holdout inside exposed window", {"start": "2025-06-20", "end": "2026-06-20"}),
            ("overlapping the start", {"start": "2024-01-01", "end": "2024-07-01"}),
            ("overlapping the end", {"start": "2026-06-01", "end": "2026-07-01"}),
            ("touching the start", {"start": "2024-01-01", "end": "2024-06-20"}),
            ("touching the end", {"start": "2026-06-20", "end": "2026-12-31"}),
            ("enclosing", {"start": "2020-01-01", "end": "2030-01-01"}),
        ]
        for label, window in cases:
            with self.subTest(label):
                fields = _mutated("gate3_oos_window", window)
                errors = three_gates.collect_gate_field_errors(fields)
                self.assertTrue(any("permanently exposed window" in error for error in errors), errors)
                with self.assertRaises(registry.RegistryRejected):
                    registry.validate_authority(
                        layer="L1",
                        authority="promotion_candidate",
                        prior_exposure_note=PRIOR_EXPOSURE_NOTE,
                        **fields,
                    )


class DrawdownHardCapsTest(unittest.TestCase):
    def test_missing_null_empty_and_malformed_caps_are_rejected(self):
        cases: list[tuple[str, Any]] = [
            ("null", None),
            ("empty string", ""),
            ("empty object", {}),
            ("list", [0.02, 0.05, 0.15]),
            ("missing per_trade", {"intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("missing intraday", {"per_trade": {"value": 0.02, "basis": "净值%"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("missing portfolio", {"per_trade": {"value": 0.02, "basis": "净值%"}, "intraday": {"value": 0.05, "basis": "UTC"}}),
            ("cap not an object", {"per_trade": 0.02, "intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("cap empty object", {"per_trade": {}, "intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("nested value missing", {"per_trade": {"basis": "净值%"}, "intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("nested basis missing", {"per_trade": {"value": 0.02}, "intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("blank basis", {"per_trade": {"value": 0.02, "basis": "  "}, "intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("basis wrong type", {"per_trade": {"value": 0.02, "basis": 1}, "intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("value is a string", {"per_trade": {"value": "2%", "basis": "净值%"}, "intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("value is a bool", {"per_trade": {"value": True, "basis": "净值%"}, "intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("value is null", {"per_trade": {"value": None, "basis": "净值%"}, "intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("value is zero", {"per_trade": {"value": 0, "basis": "净值%"}, "intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("value is negative", {"per_trade": {"value": -0.02, "basis": "净值%"}, "intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("value is nan", {"per_trade": {"value": float("nan"), "basis": "净值%"}, "intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("value is inf", {"per_trade": {"value": float("inf"), "basis": "净值%"}, "intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("intraday basis without timezone", {"per_trade": {"value": 0.02, "basis": "净值%"}, "intraday": {"value": 0.05, "basis": "账户净值%"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
            ("unknown cap key", {"per_trade": {"value": 0.02, "basis": "净值%"}, "intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}, "weekly": {"value": 0.3, "basis": "MDD"}}),
            ("unknown nested key", {"per_trade": {"value": 0.02, "basis": "净值%", "unit": "%"}, "intraday": {"value": 0.05, "basis": "UTC"}, "portfolio": {"value": 0.15, "basis": "MDD"}}),
        ]
        for label, value in cases:
            with self.subTest(label):
                fields = _mutated("drawdown_hard_caps", value)
                errors = three_gates.collect_gate_field_errors(fields)
                self.assertTrue(any("drawdown_hard_caps" in error for error in errors), errors)
                with self.assertRaises(registry.RegistryRejected):
                    registry.validate_authority(
                        layer="L1",
                        authority="promotion_candidate",
                        prior_exposure_note=PRIOR_EXPOSURE_NOTE,
                        **fields,
                    )

        missing = {k: v for k, v in _valid_gate_fields().items() if k != "drawdown_hard_caps"}
        errors = three_gates.collect_gate_field_errors(missing)
        self.assertTrue(any("drawdown_hard_caps: missing" in error for error in errors), errors)

    def test_intraday_basis_accepts_utc_plus_eight(self):
        fields = _mutated(
            "drawdown_hard_caps",
            {
                "per_trade": {"value": 0.02, "basis": "名义%"},
                "intraday": {"value": 0.05, "basis": "账户净值%，UTC+8 切日"},
                "portfolio": {"value": 0.15, "basis": "峰谷 MDD"},
            },
        )
        self.assertEqual(three_gates.collect_gate_field_errors(fields), [])


class BypassAttemptTest(unittest.TestCase):
    def test_direct_append_of_promotion_row_without_gates_is_refused_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            for field in registry.PROMOTION_GATE_FIELDS:
                with self.subTest(field):
                    with self.assertRaises(registry.RegistryRejected) as caught:
                        registry.append_record(path, _without(_promotion_record(), field))
                    self.assertIn(field, str(caught.exception))
                    self.assertFalse(path.exists())

    def test_direct_append_of_null_and_empty_gate_values_is_refused(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            for field in registry.PROMOTION_GATE_FIELDS:
                for value in (None, "", "   ", {}):
                    with self.subTest(field=field, value=value):
                        with self.assertRaises(registry.RegistryRejected):
                            registry.append_record(path, _promotion_record(**{field: value}))
                    self.assertFalse(path.exists())

    def test_direct_append_cannot_bypass_with_authority_spoofing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            for authority in ("Promotion_Candidate", "promotion", "promotion_candidate ", "", None, 1):
                with self.subTest(authority=authority):
                    record = _promotion_record()
                    record["authority"] = authority
                    with self.assertRaises(registry.RegistryRejected):
                        registry.append_record(path, record)
            self.assertFalse(path.exists())

    def test_direct_append_rejects_non_object_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            with self.assertRaises(registry.RegistryRejected):
                registry.append_record(path, [_promotion_record()])
            self.assertFalse(path.exists())

    def test_l0_row_cannot_claim_promotion(self):
        record = _promotion_record(layer="L0")
        with self.assertRaises(registry.RegistryRejected):
            registry.validate_record_for_append(record)
        with self.assertRaises(registry.RegistryRejected):
            registry.validate_authority(
                layer="L0",
                authority="promotion_candidate",
                prior_exposure_note=PRIOR_EXPOSURE_NOTE,
                **_valid_gate_fields(),
            )

    def test_promotion_still_requires_prior_exposure_note(self):
        with self.assertRaises(registry.RegistryRejected) as caught:
            registry.validate_authority(
                layer="L1",
                authority="promotion_candidate",
                prior_exposure_note="",
                **_valid_gate_fields(),
            )
        self.assertIn("prior_exposure_note", str(caught.exception))

    def test_make_record_promotion_without_gates_is_refused(self):
        with self.assertRaises(registry.RegistryRejected):
            registry.make_record(
                experiment_id="exp_20261214T000000Z_nogates",
                hypothesis_one_liner="no gates",
                layer="L1",
                status="succeeded",
                authority="promotion_candidate",
                prior_exposure_note=PRIOR_EXPOSURE_NOTE,
            )

    def test_all_four_fields_are_reported_together(self):
        errors = three_gates.collect_gate_field_errors({})
        self.assertEqual(len(errors), 4)
        for field in registry.PROMOTION_GATE_FIELDS:
            self.assertTrue(any(error.startswith(f"{field}: missing") for error in errors), errors)


class HistoricalReadTest(unittest.TestCase):
    def _write_history(self, path: Path) -> None:
        legacy_rows = [
            {
                "id": "exp_20260101T000000Z_old",
                "layer": "L1",
                "status": "succeeded",
                "authority": "not_publishable",
                "prior_exposure_note": "",
            },
            {
                "id": "exp_20260101T000000Z_oldpromo",
                "layer": "L1",
                "status": "succeeded",
                "authority": "promotion_candidate",
                "prior_exposure_note": "legacy row written before the three gates",
            },
        ]
        path.write_text(
            "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in legacy_rows),
            encoding="utf-8",
        )

    def test_reading_legacy_rows_without_gate_fields_does_not_reject(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            self._write_history(path)
            rows = registry.iter_records(path)
            self.assertEqual(len(rows), 2)
            self.assertEqual(registry.latest_record(path, "exp_20260101T000000Z_old")["status"], "succeeded")
            self.assertTrue(
                registry.is_formal_conclusion(
                    experiment_registry_id="exp_20260101T000000Z_old",
                    registry_path=path,
                    registry_missing=False,
                )
            )

    def test_legacy_rows_are_readable_but_cannot_be_promoted(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            self._write_history(path)
            legacy_promotion = registry.latest_record(path, "exp_20260101T000000Z_oldpromo")
            self.assertIsNotNone(legacy_promotion)
            errors = registry.promotion_gate_errors(legacy_promotion)
            self.assertEqual(len(errors), 4)
            with self.assertRaises(registry.RegistryRejected):
                registry.append_record(path, legacy_promotion)
            self.assertEqual(len(registry.iter_records(path)), 2)

    def test_non_promotion_append_is_untouched_by_the_gate(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            registry.append_record(
                path,
                {
                    "id": "exp_20261214T000000Z_plain",
                    "layer": "L1",
                    "status": "pending",
                    "authority": "not_publishable",
                    "prior_exposure_note": "",
                },
            )
            self.assertEqual(len(registry.iter_records(path)), 1)


class SidecarWriteGateTest(unittest.TestCase):
    """P1-1(a): the sidecar is a second on-disk path and must be gated too."""

    def test_sidecar_rejects_promotion_row_without_gates_and_creates_nothing(self):
        with tempfile.TemporaryDirectory() as directory:
            report_dir = Path(directory) / "report"
            for field in registry.PROMOTION_GATE_FIELDS:
                with self.subTest(field):
                    with self.assertRaises(registry.RegistryRejected) as caught:
                        registry.write_sidecar(report_dir, _without(_promotion_record(), field))
                    self.assertIn(field, str(caught.exception))
                    self.assertFalse(report_dir.exists())

    def test_sidecar_rejects_promotion_row_with_non_succeeded_status(self):
        with tempfile.TemporaryDirectory() as directory:
            report_dir = Path(directory) / "report"
            for status in ("failed", "aborted", "pending", "running"):
                with self.subTest(status):
                    with self.assertRaises(registry.RegistryRejected):
                        registry.write_sidecar(report_dir, _promotion_record(status=status))
                    self.assertFalse(report_dir.exists())

    def test_sidecar_accepts_fully_gated_promotion_row(self):
        with tempfile.TemporaryDirectory() as directory:
            report_dir = Path(directory) / "report"
            sidecar = registry.write_sidecar(report_dir, _promotion_record())
            self.assertTrue(sidecar.exists())
            payload = json.loads(sidecar.read_text(encoding="utf-8"))
            self.assertEqual(payload["authority"], "promotion_candidate")
            self.assertEqual(payload["status"], "succeeded")

    def test_sidecar_still_writes_non_promotion_rows(self):
        with tempfile.TemporaryDirectory() as directory:
            report_dir = Path(directory) / "report"
            sidecar = registry.write_sidecar(
                report_dir,
                {
                    "id": "exp_20261214T000000Z_plain",
                    "layer": "L1",
                    "status": "failed",
                    "authority": "not_publishable",
                    "prior_exposure_note": "",
                },
            )
            self.assertTrue(sidecar.exists())


class PromotionStatusTest(unittest.TestCase):
    """P1-1(b): only a succeeded experiment may enter promotion."""

    def test_make_record_rejects_promotion_with_non_succeeded_status(self):
        for status in ("failed", "aborted", "pending", "running"):
            with self.subTest(status):
                with self.assertRaises(registry.RegistryRejected) as caught:
                    registry.make_record(
                        experiment_id="exp_20261214T000000Z_status",
                        hypothesis_one_liner="status gate",
                        layer="L1",
                        status=status,
                        authority="promotion_candidate",
                        prior_exposure_note=PRIOR_EXPOSURE_NOTE,
                        **_valid_gate_fields(),
                    )
                self.assertIn("succeeded", str(caught.exception))

    def test_make_record_still_accepts_succeeded_promotion(self):
        record = registry.make_record(
            experiment_id="exp_20261214T000000Z_status_ok",
            hypothesis_one_liner="status gate",
            layer="L1",
            status="succeeded",
            authority="promotion_candidate",
            prior_exposure_note=PRIOR_EXPOSURE_NOTE,
            **_valid_gate_fields(),
        )
        self.assertEqual(record["status"], "succeeded")

    def test_direct_append_rejects_promotion_with_non_succeeded_or_missing_status(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            records = [_promotion_record(status=status) for status in ("failed", "aborted", "pending", "running")]
            records.append(_without(_promotion_record(), "status"))
            for record in records:
                with self.subTest(status=record.get("status", "<missing>")):
                    with self.assertRaises(registry.RegistryRejected):
                        registry.append_record(path, record)
                    self.assertFalse(path.exists())

    def test_direct_append_rejects_unknown_status_for_any_row(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            for status in ("done", "Succeeded", "", None, 1, ["succeeded"]):
                with self.subTest(status=status):
                    record = {
                        "id": "exp_20261214T000000Z_badstatus",
                        "layer": "L1",
                        "status": status,
                        "authority": "not_publishable",
                        "prior_exposure_note": "",
                    }
                    with self.assertRaises(registry.RegistryRejected):
                        registry.append_record(path, record)
                    self.assertFalse(path.exists())


class PriorExposureNoteTypeTest(unittest.TestCase):
    """P1-1(c): a non-string prior_exposure_note must be a rejection, not a crash."""

    def test_non_string_prior_exposure_note_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            for value in (123, True, 1.5, ["x"], {"a": 1}, object()):
                with self.subTest(value=type(value).__name__):
                    with self.assertRaises(registry.RegistryRejected) as caught:
                        registry.validate_authority(
                            layer="L1",
                            authority="promotion_candidate",
                            prior_exposure_note=value,
                            **_valid_gate_fields(),
                        )
                    self.assertIn("prior_exposure_note", str(caught.exception))
                    with self.assertRaises(registry.RegistryRejected):
                        registry.append_record(path, _promotion_record(prior_exposure_note=value))
                    self.assertFalse(path.exists())


class IntradayTimezoneTest(unittest.TestCase):
    """P1-2: the day-cut timezone must be a legal timezone token, not a word match."""

    def _caps(self, intraday_basis: str) -> dict[str, Any]:
        return _mutated(
            "drawdown_hard_caps",
            {
                "per_trade": {"value": 0.02, "basis": "账户净值%"},
                "intraday": {"value": 0.05, "basis": intraday_basis},
                "portfolio": {"value": 0.15, "basis": "峰谷 MDD"},
            },
        )

    def test_word_internal_and_illegal_offsets_are_rejected(self):
        for basis in (
            "outcome",
            "dutch",
            "UTC+99",
            "UTC+15",
            "UTC+8:99",
            "UTC+8am",
            "xUTC",
            "UTCX",
            "UTC+",
            "账户净值%",
        ):
            with self.subTest(basis):
                errors = three_gates.collect_gate_field_errors(self._caps(basis))
                self.assertTrue(any("timezone" in error for error in errors), errors)

    def test_legal_timezone_tokens_are_accepted(self):
        for basis in (
            "UTC",
            "utc",
            "UTC+8",
            "UTC-5",
            "UTC+14",
            "UTC+08:00",
            "UTC+05:30",
            "UTC+8:30",
            "UTC+14:00",
            "UTC 切日",
            "按UTC切日",
            "账户净值%，UTC+8切日",
        ):
            with self.subTest(basis):
                self.assertEqual(three_gates.collect_gate_field_errors(self._caps(basis)), [])


class ExposureWindowBoundaryTest(unittest.TestCase):
    """Both endpoints must stay clear of 2024-06-20 → 2026-06-20; outside is legal."""

    def test_every_endpoint_touching_the_exposed_window_is_rejected(self):
        cases: list[tuple[str, dict[str, str]]] = [
            ("start == exposure start", {"start": "2024-06-20", "end": "2025-01-01"}),
            ("end == exposure start", {"start": "2023-01-01", "end": "2024-06-20"}),
            ("start == exposure end", {"start": "2026-06-20", "end": "2026-12-31"}),
            ("end == exposure end", {"start": "2025-01-01", "end": "2026-06-20"}),
            ("both endpoints inside", {"start": "2024-06-20", "end": "2026-06-20"}),
            ("start inside, end after", {"start": "2026-06-19", "end": "2026-07-01"}),
            ("start before, end inside", {"start": "2024-06-19", "end": "2024-06-21"}),
        ]
        for label, window in cases:
            with self.subTest(label):
                fields = _mutated("gate3_oos_window", window)
                errors = three_gates.collect_gate_field_errors(fields)
                self.assertTrue(any("permanently exposed window" in error for error in errors), errors)
                with self.assertRaises(registry.RegistryRejected):
                    registry.validate_authority(
                        layer="L1",
                        authority="promotion_candidate",
                        prior_exposure_note=PRIOR_EXPOSURE_NOTE,
                        **fields,
                    )

    def test_windows_fully_outside_the_exposed_window_are_accepted(self):
        for label, window in (
            ("ends the day before exposure start", {"start": "2023-01-01", "end": "2024-06-19"}),
            ("starts the day after exposure end", {"start": "2026-06-21", "end": "2026-12-31"}),
            ("far before", {"start": "2020-01-01", "end": "2021-01-01"}),
            ("far after", {"start": "2027-01-01", "end": "2028-01-01"}),
        ):
            with self.subTest(label):
                fields = _mutated("gate3_oos_window", window)
                self.assertEqual(three_gates.collect_gate_field_errors(fields), [])


class NoWriteOnRejectionTest(unittest.TestCase):
    """A rejected row must leave every on-disk artefact untouched."""

    def _rejected_records(self) -> list[tuple[str, dict[str, Any]]]:
        return [
            ("missing gate field", _without(_promotion_record(), "gate1_verdict")),
            ("null gate field", _promotion_record(gate3_oos_window=None)),
            ("promotion status failed", _promotion_record(status="failed")),
            ("promotion status missing", _without(_promotion_record(), "status")),
            ("unknown status", _promotion_record(status="done")),
            ("non-string prior_exposure_note", _promotion_record(prior_exposure_note=123)),
            ("illegal intraday timezone", _promotion_record(drawdown_hard_caps={
                "per_trade": {"value": 0.02, "basis": "账户净值%"},
                "intraday": {"value": 0.05, "basis": "outcome"},
                "portfolio": {"value": 0.15, "basis": "峰谷 MDD"},
            })),
            ("window touching exposure", _promotion_record(gate3_oos_window={"start": "2026-06-20", "end": "2026-12-31"})),
        ]

    def test_rejected_append_creates_nothing_when_registry_is_absent(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            for label, record in self._rejected_records():
                with self.subTest(label):
                    with self.assertRaises(registry.RegistryRejected):
                        registry.append_record(path, record)
                    self.assertFalse(path.exists())

    def test_rejected_append_leaves_existing_registry_bytes_and_mtime_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registry.jsonl"
            registry.append_record(path, _promotion_record())
            before_bytes = path.read_bytes()
            before_mtime = path.stat().st_mtime_ns
            before_rows = len(registry.iter_records(path))
            for label, record in self._rejected_records():
                with self.subTest(label):
                    with self.assertRaises(registry.RegistryRejected):
                        registry.append_record(path, record)
            self.assertEqual(path.read_bytes(), before_bytes)
            self.assertEqual(path.stat().st_mtime_ns, before_mtime)
            self.assertEqual(len(registry.iter_records(path)), before_rows)

    def test_rejected_sidecar_creates_nothing_when_report_dir_is_absent(self):
        with tempfile.TemporaryDirectory() as directory:
            report_dir = Path(directory) / "report"
            for label, record in self._rejected_records():
                with self.subTest(label):
                    with self.assertRaises(registry.RegistryRejected):
                        registry.write_sidecar(report_dir, record)
                    self.assertFalse(report_dir.exists())

    def test_rejected_sidecar_leaves_existing_sidecar_bytes_and_mtime_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            report_dir = Path(directory) / "report"
            sidecar = registry.write_sidecar(report_dir, _promotion_record())
            before_bytes = sidecar.read_bytes()
            before_mtime = sidecar.stat().st_mtime_ns
            for label, record in self._rejected_records():
                with self.subTest(label):
                    with self.assertRaises(registry.RegistryRejected):
                        registry.write_sidecar(report_dir, record)
            self.assertEqual(sidecar.read_bytes(), before_bytes)
            self.assertEqual(sidecar.stat().st_mtime_ns, before_mtime)
            self.assertEqual(
                sorted(item.name for item in report_dir.iterdir()),
                ["registry_record.json"],
            )


class RunnerPromotionTest(unittest.TestCase):
    def test_runner_still_refuses_promotion_authority(self):
        from tools import validation_runner as runner

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            registry_path = root / "registry.jsonl"
            result = runner.run_validation_local(
                [
                    "--hypothesis",
                    "runner promotion attempt",
                    "--layer",
                    "L1",
                    "--authority",
                    "promotion_candidate",
                    "--prior-exposure-note",
                    PRIOR_EXPOSURE_NOTE,
                    "--registry",
                    str(registry_path),
                    "--project-root",
                    str(root),
                    "--skip-resource-check",
                    "--allow-overlap",
                ]
            )
            self.assertEqual(result.exit_code, 2)
            self.assertIn("registry_rejected", result.conclusion)
            # P2-2: the runner-specific reason is reported before any gate-field noise.
            self.assertIn("runner must not auto-write promotion_candidate", result.conclusion)
            self.assertFalse(registry_path.exists())


if __name__ == "__main__":
    unittest.main()
