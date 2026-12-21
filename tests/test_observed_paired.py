"""Integration: holdout evidence binds to actual backend scores, not retyped values."""
import unittest
from dataclasses import replace
from pathlib import Path

from fusionflow.evaluation import PredictionEvidence, assess_paired
from fusionflow.executor import PandasBackend, RunStatus, load_plan
from fusionflow.executor.plan import SplitOp
from fusionflow.interpreter import Interpreter
from fusionflow.ir_export import build_temporal_ir
from fusionflow.lexer import Lexer
from fusionflow.parser import Parser
from fusionflow.runtime import Runtime

FIXTURES = Path(__file__).parent / "fixtures"


class ObservedPairedTests(unittest.TestCase):
    def setUp(self):
        rt = Runtime()
        src = (FIXTURES / "regression.ff").read_text(encoding="utf-8")
        Interpreter(rt).execute(Parser(Lexer(src).tokenize()).parse())
        self.plan = load_plan(build_temporal_ir(rt), "regression_baseline")
        self.backend = PandasBackend(data_root=FIXTURES)

    def evidence(self, plan):
        result, manifest, evidence = self.backend.execute_with_evidence(plan, protocol_id="fixture-v1")
        self.assertEqual(result.status, RunStatus.SUCCESS, result.detail)
        self.assertIsNotNone(manifest)
        self.assertEqual(set(evidence), {"rmse", "mae"})
        self.assertEqual(evidence["mae"].provenance, "manifest_bound")
        self.assertEqual(evidence["rmse"].provenance, "manifest_bound")
        self.assertEqual(result.to_json(), self.backend.execute(plan).to_json())
        return manifest, evidence

    def test_manifest_binds_predictions_without_raw_vectors(self):
        manifest, evidence = self.evidence(self.plan)
        self.assertIn("mae", manifest.payload["configuration"]["prediction_fingerprints"])
        for name in ("y_true", "y_pred", "test_positions"):
            self.assertNotIn('"'+name+'"', manifest.to_json())
        ev = evidence["mae"]
        # Reflect predictions over labels: same absolute errors, different predictions.
        with self.assertRaisesRegex(ValueError, "manifest-bound fingerprint"):
            PredictionEvidence(manifest, metric="mae", test_positions=ev.test_positions,
                               y_true=ev.y_true, y_pred=[2*y-p for y,p in zip(ev.y_true,ev.y_pred)],
                               protocol_id="fixture-v1")

    def test_compare_same_holdout_and_abstain_small_sample(self):
        _, a = self.evidence(self.plan)
        plan = replace(self.plan, model=replace(self.plan.model, params={"fit_intercept": False}))
        _, b = self.evidence(plan)
        result = assess_paired(a["mae"], b["mae"], independent_holdout=True)
        self.assertEqual(result.status, "insufficient_evidence")
        self.assertIn("too_few_observations", result.reasons)
        self.assertEqual(result.provenance, ("manifest_bound", "manifest_bound"))

    def test_different_split_is_rejected(self):
        _, a = self.evidence(self.plan)
        _, b = self.evidence(replace(self.plan, extension_ops=(SplitOp(0.8),)))
        result = assess_paired(a["mae"], b["mae"], independent_holdout=True)
        self.assertEqual(result.status, "not_comparable")
        self.assertIn("split_mismatch", result.reasons)

    def test_failed_execution_no_evidence(self):
        invalid = replace(self.plan, pipeline=replace(self.plan.pipeline, ops=()))
        result, manifest, evidence = self.backend.execute_with_evidence(invalid, protocol_id="fixture-v1")
        self.assertEqual(result.status, RunStatus.FAILED)
        self.assertIsNone(manifest)
        self.assertEqual(evidence, {})


if __name__ == "__main__":
    unittest.main()
