"""Two actual sklearn Wine classifiers, paired on an identical observed holdout.

Run from an installed source checkout: python examples/paired_evaluation.py
Assumes independent fixed holdout observations for illustration only; this is
not a study of independence or superiority of either estimator.
"""
from dataclasses import asdict, replace
import json
from pathlib import Path
import tempfile

import pandas as pd
from sklearn.datasets import load_wine

from fusionflow.evaluation import assess_paired
from fusionflow.executor import (
    DatasetSpec, ExecutionPlan, FeaturesOp, ModelSpec, PandasBackend,
    PipelineSpec, RunStatus, SplitOp, TargetOp,
)


def main():
    wine = load_wine()
    columns = tuple(f"feature_{i}" for i in range(wine.data.shape[1]))
    data = pd.DataFrame(wine.data, columns=columns)
    data["label"] = wine.target
    with tempfile.TemporaryDirectory() as tmp:
        data.to_csv(Path(tmp) / "wine.csv", index=False)
        baseline = ExecutionPlan(
            ir_version="0.4", experiment_name="shallow_forest", timeline="main",
            datasets=(DatasetSpec("wine", "v1", "wine.csv", {}),),
            pipeline=PipelineSpec("wine_pipeline", "wine:v1", (
                FeaturesOp(columns), TargetOp("label"), SplitOp(0.7),
            )),
            model=ModelSpec("rf", "random_forest_classifier", {"trees": 25, "max_depth": 2}),
            metrics=("accuracy",),
        )
        candidate = replace(baseline, experiment_name="deeper_forest", model=replace(
            baseline.model, params={"trees": 100, "max_depth": 6}))
        backend = PandasBackend(seed=42, data_root=Path(tmp))
        records = []
        for plan in (baseline, candidate):
            result, _, evidence = backend.execute_with_evidence(plan, protocol_id="wine-fixed-holdout-demo")
            if result.status != RunStatus.SUCCESS:
                raise RuntimeError(result.detail)
            records.append(evidence["accuracy"])
        assessment = assess_paired(*records, independent_holdout=True, minimum_gain=0.01)
        print(json.dumps(asdict(assessment), indent=2))


if __name__ == "__main__":
    main()
