"""Regression tests for explicit holdouts and timeline transformation semantics."""

import unittest
from dataclasses import replace
from pathlib import Path

import pandas as pd
from sklearn.linear_model import LinearRegression
from sklearn.metrics import mean_squared_error
from sklearn.model_selection import train_test_split

from fusionflow.executor import PandasBackend, RunStatus, load_plan
from fusionflow.executor.plan import DeriveOp, FeaturesOp, SelectOp, SplitOp, WhereOp
from fusionflow.interpreter import Interpreter
from fusionflow.ir_export import build_temporal_ir
from fusionflow.lexer import Lexer
from fusionflow.parser import Parser
from fusionflow.runtime import Runtime

FIXTURES = Path(__file__).parent / "fixtures"


class EvaluationContractTests(unittest.TestCase):
    def setUp(self):
        runtime = Runtime()
        source = (FIXTURES / "regression.ff").read_text(encoding="utf-8")
        Interpreter(runtime).execute(Parser(Lexer(source).tokenize()).parse())
        self.plan = load_plan(build_temporal_ir(runtime), "regression_baseline")
        self.backend = PandasBackend(seed=42, data_root=FIXTURES)

    def with_ops(self, ops):
        return replace(self.plan, pipeline=replace(self.plan.pipeline, ops=tuple(ops)))

    def test_missing_split_fails_without_metrics(self):
        plan = self.with_ops(op for op in self.plan.pipeline.ops if not isinstance(op, SplitOp))
        result = self.backend.execute(plan)
        self.assertEqual(result.status, RunStatus.FAILED)
        self.assertIn("split", result.detail)
        self.assertEqual(result.metrics, {})

    def test_target_as_feature_rejected(self):
        plan = replace(self.plan, extension_ops=(FeaturesOp(("age", "spend")),))
        result = self.backend.execute(plan)
        self.assertEqual(result.status, RunStatus.FAILED)
        self.assertIn("Target column", result.detail)

    def test_empty_or_duplicate_features_rejected(self):
        for features in ((), ("age", "age")):
            with self.subTest(features=features):
                result = self.backend.execute(replace(self.plan, extension_ops=(FeaturesOp(features),)))
                self.assertEqual(result.status, RunStatus.FAILED)
                self.assertIn("Features", result.detail)

    def test_invalid_ir_split_rejected(self):
        for ratio in (0.0, 1.0, float("nan")):
            with self.subTest(ratio=ratio):
                result = self.backend.execute(replace(self.plan, extension_ops=(SplitOp(ratio),)))
                self.assertEqual(result.status, RunStatus.FAILED)
                self.assertIn("split", result.detail)

    def test_transformations_after_split_and_override_match_reference(self):
        # Pipeline already has split 0.7. The extension derives and filters
        # before the effective 0.8 holdout, then projects to the actual features.
        plan = replace(self.plan, extension_ops=(
            DeriveOp("age_squared", "age * age"),
            WhereOp("age >= 28"),
            SelectOp(("age_squared", "income", "spend")),
            FeaturesOp(("age_squared", "income")),
            SplitOp(0.8),
        ))
        result = self.backend.execute(plan)
        self.assertEqual(result.status, RunStatus.SUCCESS, result.detail)
        df = pd.read_csv(FIXTURES / "tiny.csv")
        df["age_squared"] = df.age ** 2
        df = df[df.age >= 28]
        train, test = train_test_split(df, train_size=0.8, random_state=42, shuffle=True)
        cols = ["age_squared", "income"]
        estimator = LinearRegression().fit(train[cols], train.spend)
        expected = mean_squared_error(test.spend, estimator.predict(test[cols])) ** 0.5
        self.assertAlmostEqual(result.metrics["rmse"], expected, places=9)

    def test_extension_without_split_override_applies_to_holdout(self):
        plan = replace(self.plan, extension_ops=(
            DeriveOp("age_squared", "age * age"),
            FeaturesOp(("age_squared", "income")),
        ))
        result = self.backend.execute(plan)
        self.assertEqual(result.status, RunStatus.SUCCESS, result.detail)
        df = pd.read_csv(FIXTURES / "tiny.csv")
        df["age_squared"] = df.age ** 2
        train, test = train_test_split(df, train_size=0.7, random_state=42, shuffle=True)
        cols = ["age_squared", "income"]
        estimator = LinearRegression().fit(train[cols], train.spend)
        expected = mean_squared_error(test.spend, estimator.predict(test[cols])) ** 0.5
        self.assertAlmostEqual(result.metrics["rmse"], expected, places=9)


if __name__ == "__main__":
    unittest.main()
