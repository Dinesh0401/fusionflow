"""Paired comparison: compatibility, uncertainty, metric direction and abstention."""
from dataclasses import asdict
import tempfile
from pathlib import Path
import unittest

import numpy as np

from fusionflow.evaluation import PredictionEvidence, assess_paired
from fusionflow.reproducibility import capture_external


class PairedAssessmentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "data.csv"
        self.path.write_text("x,y\n" + "\n".join(f"{i},{i%2}" for i in range(100)) + "\n")
        self.positions = list(range(40, 100))
        self.truth = [i % 2 for i in self.positions]

    def evidence(self, pred, *, truth=None, metric="accuracy", positions=None, protocol="fixed-v1", score=None):
        positions = self.positions if positions is None else positions
        truth = self.truth[:len(positions)] if truth is None else truth
        if score is None:
            if metric == "accuracy":
                score = float(np.mean(np.asarray(truth) == np.asarray(pred)))
            elif metric == "mae":
                score = float(np.mean(np.abs(np.asarray(truth) - np.asarray(pred))))
            else:
                score = float(np.sqrt(np.mean(np.square(np.asarray(truth) - np.asarray(pred)))))
        manifest = capture_external(experiment="test", dataset_path=self.path, row_count=100,
                                    train_indices=sorted(set(range(100)) - set(positions)), test_indices=positions,
                                    model={"type": "synthetic"}, seed=42, metrics={metric: score})
        return PredictionEvidence(manifest, metric=metric, test_positions=positions,
                                  y_true=truth, y_pred=pred, protocol_id=protocol)

    def test_supports_large_accuracy_gain_deterministically(self):
        a = self.evidence([1-x for x in self.truth]); b = self.evidence(self.truth)
        kwargs = dict(independent_holdout=True, minimum_gain=0.1, resamples=1000, seed=19)
        decision = assess_paired(a, b, **kwargs)
        self.assertEqual(decision.status, "improvement_supported")
        self.assertEqual((decision.gain, decision.lower, decision.upper), (1., 1., 1.))
        self.assertEqual(asdict(decision), asdict(assess_paired(a, b, **kwargs)))
        self.assertEqual(decision.provenance, ("caller_supplied", "caller_supplied"))

    def test_identical_predictions_do_not_demonstrate_improvement(self):
        a = self.evidence(self.truth)
        result = assess_paired(a, a, independent_holdout=True, resamples=1000)
        self.assertEqual(result.status, "not_demonstrated")
        self.assertEqual((result.lower, result.upper), (0., 0.))

    def test_regression_metric_direction(self):
        truth = [float(x) for x in self.truth]
        for metric in ("mae", "rmse"):
            a = self.evidence([x+4 for x in truth], truth=truth, metric=metric)
            b = self.evidence([x+1 for x in truth], truth=truth, metric=metric)
            result = assess_paired(a, b, independent_holdout=True, minimum_gain=1., resamples=1000)
            self.assertEqual(result.status, "improvement_supported")
            self.assertEqual(result.gain, 3.)

    def test_mixed_accuracy_gain_uncertainty_is_nonzero(self):
        baseline = list(self.truth)
        candidate = list(self.truth)
        for i in range(12):
            baseline[i] = 1-baseline[i]
        for i in range(12, 18):
            candidate[i] = 1-candidate[i]
        result = assess_paired(self.evidence(baseline), self.evidence(candidate),
                               independent_holdout=True, resamples=2000)
        self.assertAlmostEqual(result.gain, 0.1)
        self.assertLess(result.lower, result.gain)
        self.assertGreater(result.upper, result.gain)
        self.assertEqual(result.status, "not_demonstrated")

    def test_abstains_without_independence_or_enough_rows(self):
        a = self.evidence(self.truth)
        result = assess_paired(a, a, resamples=1000, min_observations=61)
        self.assertEqual(result.status, "insufficient_evidence")
        self.assertIsNone(result.lower)
        self.assertIn("independent_fixed_holdout_not_confirmed", result.reasons)
        self.assertIn("too_few_observations", result.reasons)

    def test_rejects_changed_label_protocol_or_split(self):
        a = self.evidence(self.truth)
        b = self.evidence([1-x for x in self.truth], truth=[1-x for x in self.truth], protocol="other")
        result = assess_paired(a, b, independent_holdout=True)
        self.assertEqual(result.status, "not_comparable")
        self.assertIn("label_mismatch", result.reasons)
        self.assertIn("protocol_mismatch", result.reasons)
        b = self.evidence(self.truth, positions=list(reversed(self.positions)))
        self.assertIn("split_mismatch", assess_paired(a, b).reasons)

    def test_rejects_different_dataset_even_same_positions(self):
        a = self.evidence(self.truth)
        self.path.write_text(self.path.read_text().replace("0,0", "9,0", 1))
        b = self.evidence(self.truth)
        self.assertIn("dataset_mismatch", assess_paired(a, b).reasons)

    def test_evidence_rejects_mismatched_metrics_positions_and_nonfinite(self):
        with self.assertRaisesRegex(ValueError, "Recomputed score"):
            self.evidence(self.truth, score=0.5)
        a = self.evidence(self.truth)
        with self.assertRaisesRegex(ValueError, "Ordered test positions"):
            PredictionEvidence(a.manifest, metric="accuracy", test_positions=reversed(self.positions),
                               y_true=self.truth, y_pred=self.truth, protocol_id="fixed-v1")
        with self.assertRaises(ValueError):
            PredictionEvidence(a.manifest, metric="accuracy", test_positions=self.positions,
                               y_true=self.truth, y_pred=[float("nan")]*60, protocol_id="fixed-v1")

    def test_invalid_bootstrap_settings(self):
        a = self.evidence(self.truth)
        for kwargs in ({"resamples": 1}, {"minimum_gain": -1}, {"confidence": 1}, {"seed": -1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                assess_paired(a, a, **kwargs)


if __name__ == "__main__":
    unittest.main()
