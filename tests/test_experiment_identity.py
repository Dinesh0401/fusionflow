"""Timeline identity regressions: duplicate names must never select a silent fallback."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fusionflow.executor import load_plan
from fusionflow.executor.ir_loader import IRLoadError
from fusionflow.integrations.jupyter_magic import execute_cell
from fusionflow.interpreter import Interpreter
from fusionflow.ir_export import build_temporal_ir
from fusionflow.lexer import Lexer
from fusionflow.parser import Parser
from fusionflow.runtime import Runtime

FIXTURES = Path(__file__).parent / "fixtures"
BASE = (FIXTURES / "regression.ff").read_text(encoding="utf-8")
SOURCE = BASE + """
timeline candidate
    experiment regression_baseline
        uses pipeline regression_pipe
        uses model linear
        metrics [mae]
        extend {
            split 0.8
        }
    end
end
"""


class ExperimentIdentityTests(unittest.TestCase):
    def setUp(self):
        runtime = Runtime()
        Interpreter(runtime).execute(Parser(Lexer(SOURCE).tokenize()).parse())
        self.ir = build_temporal_ir(runtime)

    def test_ambiguous_bare_name_is_rejected(self):
        with self.assertRaisesRegex(IRLoadError, "Ambiguous experiment"):
            load_plan(self.ir, "regression_baseline")

    def test_qualified_name_resolves_correct_timeline(self):
        main = load_plan(self.ir, "main:regression_baseline")
        candidate = load_plan(self.ir, "candidate:regression_baseline")
        self.assertEqual(main.timeline, "main")
        self.assertEqual(candidate.timeline, "candidate")
        self.assertEqual(candidate.experiment_name, "regression_baseline")
        self.assertEqual(candidate.metrics, ("mae",))

    def test_unknown_qualified_name_rejected(self):
        with self.assertRaisesRegex(IRLoadError, "not found in IR"):
            load_plan(self.ir, "unknown:regression_baseline")

    def test_jupyter_explicit_and_default_selection(self):
        baseline = execute_cell(SOURCE, data_root=FIXTURES)
        candidate = execute_cell(SOURCE, data_root=FIXTURES, experiment_name="candidate:regression_baseline")
        self.assertIn("rmse", baseline.index)
        self.assertNotIn("rmse", candidate.index)
        with self.assertRaisesRegex(IRLoadError, "Ambiguous experiment"):
            execute_cell(SOURCE, data_root=FIXTURES, experiment_name="regression_baseline")

    def test_cli_qualified_and_ambiguous_selection(self):
        with tempfile.TemporaryDirectory() as tmp:
            spec = Path(tmp) / "example.ff"
            spec.write_text(SOURCE, encoding="utf-8")
            cmd = [sys.executable, "-m", "fusionflow", "run", str(spec), "--data-root", str(FIXTURES)]
            ambiguous = subprocess.run(cmd + ["--experiment", "regression_baseline"], capture_output=True, text=True)
            self.assertEqual(ambiguous.returncode, 2)
            self.assertIn("ambiguous", ambiguous.stderr)
            candidate = subprocess.run(cmd + ["--experiment", "candidate:regression_baseline"], capture_output=True, text=True)
            self.assertEqual(candidate.returncode, 0, candidate.stderr)
            self.assertEqual(set(json.loads(candidate.stdout)["metrics"]), {"mae"})


if __name__ == "__main__":
    unittest.main()
