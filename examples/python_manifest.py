"""Use FusionFlow with existing scikit-learn code; no .ff file required.

Run from an installed source checkout: python examples/python_manifest.py
Optional: --output-dir path writes two new JSON manifest files.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict
import json
from pathlib import Path

import pandas as pd
from sklearn.ensemble import RandomForestClassifier
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import accuracy_score, f1_score
from sklearn.model_selection import train_test_split

from fusionflow.reproducibility import capture_external, compare_manifests


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path)
    args = parser.parse_args()
    path = Path(__file__).with_name("iris.csv")
    df = pd.read_csv(path)
    X, y = df.drop(columns="species"), df["species"]
    train, test = train_test_split(range(len(df)), test_size=0.2, random_state=42, stratify=y)

    records = []
    for name, model in (
        ("logistic", LogisticRegression(max_iter=500, random_state=42)),
        ("random_forest", RandomForestClassifier(n_estimators=50, random_state=42)),
    ):
        model.fit(X.iloc[train], y.iloc[train])
        predictions = model.predict(X.iloc[test])
        metrics = {"accuracy": float(accuracy_score(y.iloc[test], predictions)),
                   "f1_weighted": float(f1_score(y.iloc[test], predictions, average="weighted"))}
        record = capture_external(
            experiment=name, dataset_path=path, row_count=len(df),
            train_indices=train, test_indices=test, seed=42,
            model={"type": type(model).__name__, "params": model.get_params(deep=False)},
            metrics=metrics, code_path=__file__,
        )
        records.append(record)
        if args.output_dir:
            args.output_dir.mkdir(parents=True, exist_ok=True)
            with (args.output_dir / f"{name}.json").open("x", encoding="utf-8") as stream:
                stream.write(record.to_json() + "\n")

    print(json.dumps({"experiments": [{"name": r.payload["experiment"], "metrics": r.payload["metrics"],
                                     "manifest_id": r.manifest_id} for r in records],
                      "comparison": asdict(compare_manifests(*records))}, indent=2))


if __name__ == "__main__":
    main()
