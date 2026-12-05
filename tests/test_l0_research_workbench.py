"""L0 research workbench guardrails: smoke and promotion layers never mix."""

import json
import tempfile
import unittest
from pathlib import Path

import pandas as pd

import strategy_validation as validation
import vectorbt_research as vbt


class ResearchOutputGuardTest(unittest.TestCase):
    def test_smoke_output_rejects_promotion_directory(self):
        with self.assertRaises(RuntimeError):
            validation.ensure_research_output_dir(
                Path("reports/strategy_validation_20261206T010000Z"), smoke=True
            )

    def test_formal_output_rejects_smoke_directory(self):
        with self.assertRaises(RuntimeError):
            validation.ensure_research_output_dir(
                Path("reports/research_smoke_20261206T010000Z"), smoke=False
            )

    def test_layers_accept_their_own_directory_shapes(self):
        validation.ensure_research_output_dir(
            Path("reports/research_smoke_20261206T010000Z"), smoke=True
        )
        validation.ensure_research_output_dir(
            Path("reports/strategy_validation_20261206T010000Z"), smoke=False
        )


class VectorbtResearchOnlyTest(unittest.TestCase):
    def _metrics(self):
        return pd.DataFrame([{"candidate": "baseline", "total_trades": 0, "expectancy": 0.0, "total_return": 0.0}])

    def test_artifacts_are_marked_research_only(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "reports" / "vectorbt_poc_BTCUSDT_1"
            vbt.write_research_artifacts(
                output,
                metrics=self._metrics(),
                trades_by_candidate={},
                manifest={"minimum_ranking_trades": 30, "parity": {"passed": True}},
            )
            manifest = json.loads((output / "manifest.json").read_text())
            self.assertEqual(manifest["status"], "RESEARCH_ONLY")
            self.assertEqual(manifest["authority"], "RESEARCH_ONLY")
            self.assertFalse((output / "candidate_strategy.yaml").exists())

    def test_artifacts_reject_promotion_directory(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory) / "reports" / "strategy_validation_20261206T010000Z"
            with self.assertRaises(ValueError):
                vbt.write_research_artifacts(
                    output,
                    metrics=self._metrics(),
                    trades_by_candidate={},
                    manifest={"minimum_ranking_trades": 30, "parity": {"passed": True}},
                )
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
