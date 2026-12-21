"""Manifest primitives and Python-first interoperability, no training dependencies required."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from fusionflow.reproducibility import (
    RunManifest, capture_external, compare_manifests, fingerprint_bytes,
    fingerprint_file, fingerprint_split,
)


class ManifestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "private-name.csv"
        self.path.write_bytes(b"x,y\n1,2\n3,4\n5,6\n7,8\n")

    def capture(self, **overrides):
        args = dict(experiment="baseline", dataset_path=self.path, row_count=4,
                    train_indices=[0, 1], test_indices=[2, 3],
                    model={"type": "linear", "params": {"fit_intercept": True}},
                    seed=42, metrics={"mae": 1.0})
        args.update(overrides)
        return capture_external(**args)

    def test_exact_file_hash_and_size(self):
        raw = self.path.read_bytes()
        self.assertEqual(fingerprint_file(self.path), fingerprint_bytes(raw))
        self.assertEqual(fingerprint_file(self.path)["sha256"], hashlib.sha256(raw).hexdigest())

    def test_roundtrip_immutable_and_no_local_path(self):
        a = self.capture()
        loaded = RunManifest.from_json(a.to_json())
        self.assertEqual(loaded.manifest_id, a.manifest_id)
        self.assertEqual(loaded.to_json(), a.to_json())
        loaded.payload["metrics"]["mae"] = 99
        self.assertEqual(loaded.payload["metrics"]["mae"], 1)
        self.assertNotIn(str(self.path), a.to_json())
        self.assertEqual(a.payload["provenance"], "declared_external")

    def test_tampering_and_duplicate_keys_rejected(self):
        envelope = json.loads(self.capture().to_json())
        envelope["payload"]["metrics"]["mae"] = 9
        with self.assertRaisesRegex(ValueError, "checksum"):
            RunManifest.from_json(json.dumps(envelope))
        with self.assertRaisesRegex(ValueError, "Duplicate JSON key"):
            RunManifest.from_json('{"manifest_id":"a","manifest_id":"b","payload":{}}')

    def test_stable_identity_and_key_order(self):
        a = self.capture()
        b = self.capture(model={"params": {"fit_intercept": True}, "type": "linear"})
        self.assertEqual(a.manifest_id, b.manifest_id)
        self.assertTrue(compare_manifests(a, b).identical)

    def test_file_content_change_detected_even_with_same_path(self):
        a = self.capture()
        self.path.write_bytes(self.path.read_bytes().replace(b"1,2", b"9,2"))
        b = self.capture()
        diff = compare_manifests(a, b)
        self.assertIn("dataset", diff.changed_fields)
        self.assertFalse(diff.same_dataset)
        self.assertFalse(diff.same_split)

    def test_split_order_and_membership_identity(self):
        a = self.capture()
        b = self.capture(train_indices=[1, 0])
        c = self.capture(train_indices=[0, 2], test_indices=[1, 3])
        for candidate in (b, c):
            diff = compare_manifests(a, candidate)
            self.assertTrue(diff.same_dataset)
            self.assertFalse(diff.same_split)
            self.assertIn("split", diff.changed_fields)

    def test_split_invalid_values_and_filtered_cohort(self):
        for train, test in (([0], [0]), ([0, 0], [1]), ([], [1]), ([0], [4]), ([True], [1]), ([0.1], [1])):
            with self.subTest(train=train, test=test), self.assertRaises(ValueError):
                fingerprint_split(train, test, row_count=4)
        filtered = fingerprint_split([0], [2], row_count=4)
        self.assertEqual(filtered["train_count"] + filtered["test_count"], 2)

    def test_nonfinite_or_non_json_rejected(self):
        for value in (float("nan"), float("inf"), True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                self.capture(metrics={"mae": value})
        with self.assertRaises(ValueError):
            self.capture(model={"estimator": object()})

    def test_changed_code_and_hyperparameters_detected(self):
        code = Path(self.tmp.name) / "train.py"
        code.write_text("seed = 42\n", encoding="utf-8")
        a = self.capture(code_path=code)
        code.write_text("seed = 99\n", encoding="utf-8")
        b = self.capture(code_path=code, model={"type": "linear", "params": {"fit_intercept": False}})
        self.assertEqual(compare_manifests(a, b).changed_fields, ("configuration", "model"))


if __name__ == "__main__":
    unittest.main()
