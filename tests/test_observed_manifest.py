"""Observe the actual bytes, row membership, effective model and CLI artifacts."""
from contextlib import redirect_stdout, redirect_stderr
from dataclasses import replace
from io import StringIO
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd
from sklearn.model_selection import train_test_split

from fusionflow.__main__ import main
from fusionflow.executor import PandasBackend, RunStatus, load_plan
from fusionflow.executor.plan import WhereOp, SplitOp
from fusionflow.interpreter import Interpreter
from fusionflow.ir_export import build_temporal_ir
from fusionflow.lexer import Lexer
from fusionflow.parser import Parser
from fusionflow.reproducibility import RunManifest, compare_manifests, fingerprint_bytes, fingerprint_split
from fusionflow.runtime import Runtime

FIXTURES = Path(__file__).parent / "fixtures"


class ObservedManifestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.csv = self.root / "tiny.csv"
        self.csv.write_bytes((FIXTURES / "tiny.csv").read_bytes())
        self.spec = self.root / "regression.ff"
        self.spec.write_bytes((FIXTURES / "regression.ff").read_bytes())
        rt = Runtime()
        Interpreter(rt).execute(Parser(Lexer(self.spec.read_text(encoding="utf-8")).tokenize()).parse())
        self.plan = load_plan(build_temporal_ir(rt), "regression_baseline")
        self.backend = PandasBackend(data_root=self.root, seed=42)

    def observed(self, plan=None, backend=None):
        result, manifest = (backend or self.backend).execute_with_manifest(plan or self.plan)
        self.assertEqual(result.status, RunStatus.SUCCESS, result.detail)
        self.assertIsNotNone(manifest)
        return result, manifest

    def cli(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_actual_result_identity_seed_parameters_and_source(self):
        result, manifest = self.observed()
        self.assertEqual(result.to_json(), self.backend.execute(self.plan).to_json())
        m = manifest.payload
        self.assertEqual(m["provenance"], "observed_pandas")
        self.assertEqual(m["experiment"], "main:regression_baseline")
        self.assertEqual(m["metrics"], result.metrics)
        self.assertTrue(m["model"]["effective_params"]["fit_intercept"])
        self.assertEqual(m["configuration"]["seed"], 42)
        self.assertEqual(len(m["environment"]["fusionflow_source_sha256"]), 64)
        _, other = self.observed()
        self.assertTrue(compare_manifests(manifest, other).identical)

    def test_split_positions_match_independent_reference_after_filter_and_override(self):
        plan = replace(self.plan, extension_ops=(WhereOp("age >= 28"), SplitOp(0.8)))
        _, m = self.observed(plan)
        frame = pd.read_csv(self.csv)
        positions = frame.index[frame.age >= 28]
        train, test = train_test_split(positions, train_size=0.8, random_state=42, shuffle=True)
        self.assertEqual(m.payload["split"], fingerprint_split(train, test, row_count=len(frame)))

    def test_hash_is_of_parsed_snapshot_not_second_path_read(self):
        original = self.csv.read_bytes()
        real_read = pd.read_csv
        def mutate_then_parse(file, *args, **kwargs):
            self.csv.write_bytes(original.replace(b"1500", b"9999", 1))
            return real_read(file, *args, **kwargs)
        with patch("fusionflow.executor.backends.pandas_backend.pd.read_csv", side_effect=mutate_then_parse):
            _, m = self.observed()
        self.assertEqual(m.payload["dataset"]["sha256"], fingerprint_bytes(original)["sha256"])
        self.assertNotEqual(m.payload["dataset"]["sha256"], fingerprint_bytes(self.csv.read_bytes())["sha256"])

    def test_changed_seed_or_model_changes_record(self):
        _, a = self.observed()
        _, b = self.observed(backend=PandasBackend(data_root=self.root, seed=99))
        diff = compare_manifests(a, b)
        self.assertTrue(diff.same_dataset)
        self.assertFalse(diff.same_split)
        self.assertIn("configuration", diff.changed_fields)
        changed = replace(self.plan, model=replace(self.plan.model, params={"fit_intercept": False}))
        _, c = self.observed(changed)
        self.assertIn("model", compare_manifests(a, c).changed_fields)
        self.assertEqual(a.payload["dataset"], c.payload["dataset"])
        self.assertEqual(a.payload["split"], c.payload["split"])

    def test_failed_execution_has_no_manifest(self):
        self.csv.unlink()
        result, manifest = self.backend.execute_with_manifest(self.plan)
        self.assertEqual(result.status, RunStatus.FAILED)
        self.assertIsNone(manifest)

    def test_cli_and_no_overwrite(self):
        dest = self.root / "run.json"
        code, stdout, err = self.cli("run", str(self.spec), "--manifest", str(dest))
        self.assertEqual(code, 0, err)
        self.assertEqual(set(json.loads(stdout)["metrics"]), {"rmse", "mae"})
        original = dest.read_bytes()
        manifest = RunManifest.from_json(original.decode())
        code, stdout, err = self.cli("manifest", "check", str(dest))
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(stdout)["manifest_id"], manifest.manifest_id)
        code, _, _ = self.cli("run", str(self.spec), "--manifest", str(dest))
        self.assertEqual(code, 2)
        self.assertEqual(dest.read_bytes(), original)
        code, stdout, err = self.cli("manifest", "compare", str(dest), str(dest))
        self.assertEqual(code, 0, err)
        self.assertTrue(json.loads(stdout)["identical"])
        code, _, _ = self.cli("run", str(self.spec), "--backend", "noop", "--manifest", str(self.root / "noop.json"))
        self.assertEqual(code, 2)
        self.assertFalse((self.root / "noop.json").exists())

    def test_cli_failure_and_compare_changed(self):
        first, second = self.root / "a.json", self.root / "b.json"
        self.assertEqual(self.cli("run", str(self.spec), "--manifest", str(first))[0], 0)
        self.assertEqual(self.cli("run", str(self.spec), "--seed", "99", "--manifest", str(second))[0], 0)
        code, stdout, _ = self.cli("manifest", "compare", str(first), str(second))
        self.assertEqual(code, 1)
        self.assertFalse(json.loads(stdout)["same_split"])
        second.write_text("bad JSON", encoding="utf-8")
        self.assertEqual(self.cli("manifest", "check", str(second))[0], 2)
        self.csv.unlink()
        missing = self.root / "failed.json"
        self.assertEqual(self.cli("run", str(self.spec), "--manifest", str(missing))[0], 1)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
