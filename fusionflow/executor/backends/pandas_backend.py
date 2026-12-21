"""Real Pandas execution backend.

Executes an ExecutionPlan against pandas + scikit-learn:

- Loads CSV/Parquet via pandas
- Applies derive/select/where/split via pandas operations
- Trains models from the model registry (``models.py``)
- Computes metrics via the metrics registry (``metrics.py``)
- Returns a structured ``RunResult``

All randomness is seeded via the constructor's ``seed`` parameter, so two runs
with the same seed produce byte-identical ``RunResult.to_json()`` output.

Path resolution: ``DatasetSpec.source`` is treated as a path relative to the
current working directory. Override by passing ``data_root`` to the constructor.

``split`` declares the holdout policy rather than immediately splitting rows.
The final declared ratio (including timeline overrides) is applied after all
pipeline transformations, immediately before training. ``checkpoint`` remains
a trace marker, not a persisted snapshot.

Execution requires an explicit split and target. Without ``FeaturesOp``, all
columns except the target are used. Explicit features must not include the
target. This guards against direct label leakage, not all forms of leakage.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import numpy as np
from sklearn.metrics import accuracy_score, mean_absolute_error, mean_squared_error

from fusionflow.evaluation import PredictionEvidence
from fusionflow.evaluation.paired import SUPPORTED_METRICS, prediction_fingerprint

from fusionflow.executor.backends import SupportReport
from fusionflow.executor.metrics import compute_metric, supported_metrics
from fusionflow.executor.models import build_model, supported_model_types
from fusionflow.executor.run_context import RunContext
from fusionflow.executor.plan import (
    CheckpointOp,
    DeriveOp,
    EvalOp,
    ExecutionPlan,
    FeaturesOp,
    Op,
    SelectOp,
    SplitOp,
    TargetOp,
    TrainOp,
    WhereOp,
)
from fusionflow.executor.run_result import RunResult, RunStatus
from fusionflow.reproducibility.manifest import (
    RunManifest, build_manifest, fingerprint_bytes, fingerprint_split, hash_json,
)


@dataclass
class _ExecutionContext:
    """Mutable state during plan execution. Internal to PandasBackend."""

    df: Optional[pd.DataFrame] = None
    train_df: Optional[pd.DataFrame] = None
    test_df: Optional[pd.DataFrame] = None
    train_ratio: Optional[float] = None
    features: Optional[Tuple[str, ...]] = None
    target: Optional[str] = None
    model: Any = None
    checkpoints: List[str] = field(default_factory=list)
    metrics: Dict[str, float] = field(default_factory=dict)
    capture: bool = False
    source_index: Optional[pd.Index] = None
    dataset_fingerprint: Optional[Dict[str, Any]] = None
    split_fingerprint: Optional[Dict[str, Any]] = None
    test_positions: Tuple[int, ...] = ()
    labels: Tuple[Any, ...] = ()
    predictions: Tuple[Any, ...] = ()
    prediction_fingerprints: Dict[str, str] = field(default_factory=dict)


class PandasExecutionError(RuntimeError):
    """Raised internally when a plan cannot be executed.

    Caught by ``PandasBackend.execute`` and converted into a ``RunResult`` with
    ``status=FAILED`` -- backends MUST NOT propagate plan-level errors per the
    ``ExecutionBackend`` contract.
    """


class PandasBackend:
    """Executes ExecutionPlans on pandas + scikit-learn."""

    name = "pandas"

    def __init__(
        self,
        seed: int = 42,
        data_root: Optional[Path] = None,
        context: Optional["RunContext"] = None,
    ) -> None:
        if context is not None:
            context.apply_thread_pinning()
            self.seed = int(context.seed)
        else:
            self.seed = int(seed)
        self.data_root = Path(data_root) if data_root is not None else Path.cwd()
        self.requested_num_threads = context.num_threads if context is not None else None

    def supports(self, plan: ExecutionPlan) -> SupportReport:
        unsupported: List[str] = []
        known_ops = (
            DeriveOp,
            SelectOp,
            TargetOp,
            WhereOp,
            SplitOp,
            FeaturesOp,
            CheckpointOp,
            TrainOp,
            EvalOp,
        )
        for op in plan.all_ops:
            if not isinstance(op, known_ops):
                unsupported.append(type(op).__name__)
        if plan.model.type_name not in supported_model_types():
            unsupported.append(f"model:{plan.model.type_name}")
        for metric_name in plan.metrics:
            if metric_name not in supported_metrics():
                unsupported.append(f"metric:{metric_name}")
        if unsupported:
            unique = sorted(set(unsupported))
            return SupportReport(
                supported=False,
                unsupported_ops=unique,
                reason=f"PandasBackend does not support: {unique}",
            )
        return SupportReport(supported=True)

    def execute(self, plan: ExecutionPlan) -> RunResult:
        result, _, _ = self._execute_plan(plan, capture=False)
        return result

    def execute_with_manifest(self, plan: ExecutionPlan) -> tuple[RunResult, Optional[RunManifest]]:
        """Execute once and capture observed evidence; failed runs have no manifest."""
        result, manifest, _ = self._execute_plan(plan, capture=True)
        return result, manifest

    def execute_with_evidence(self, plan: ExecutionPlan, *, protocol_id: str) -> tuple[RunResult, Optional[RunManifest], dict[str, PredictionEvidence]]:
        """Execute once and return private prediction evidence for supported metrics.

        ``protocol_id`` is a caller label for the evaluation design, not proof of
        independence or an automatic approval. Raw predictions are not persisted.
        """
        if not isinstance(protocol_id, str) or not protocol_id.strip():
            raise ValueError("An explicit evaluation protocol ID is required.")
        return self._execute_plan(plan, capture=True, protocol_id=protocol_id)

    def _execute_plan(self, plan: ExecutionPlan, *, capture: bool, protocol_id: Optional[str] = None) -> tuple[RunResult, Optional[RunManifest], dict[str, PredictionEvidence]]:
        def failure(detail):
            return RunResult(experiment=plan.experiment_name, backend=self.name,
                             status=RunStatus.FAILED, ir_version=plan.ir_version,
                             detail=detail), None, {}

        report = self.supports(plan)
        if not report.supported:
            return failure(report.reason)

        ctx = _ExecutionContext(capture=capture)
        try:
            ctx.df = self._load_dataset(plan, ctx)
            for op in plan.all_ops:
                self._dispatch(op, ctx, plan)
            manifest = self._build_manifest(plan, ctx) if capture else None
            evidence = {}
            if manifest is not None and protocol_id is not None:
                evidence = {metric: PredictionEvidence(
                    manifest, metric=metric, test_positions=ctx.test_positions,
                    y_true=ctx.labels, y_pred=ctx.predictions, protocol_id=protocol_id,
                ) for metric in ctx.prediction_fingerprints}
        except PandasExecutionError as exc:
            return failure(str(exc))
        except (OSError, KeyError, ValueError, ImportError) as exc:
            # Includes missing dataset files, invalid plans and missing Parquet engines.
            return failure(f"{type(exc).__name__}: {exc}")

        return RunResult(
            experiment=plan.experiment_name,
            backend=self.name,
            status=RunStatus.SUCCESS,
            ir_version=plan.ir_version,
            metrics=dict(ctx.metrics),
            detail=f"Executed {len(plan.all_ops)} ops; checkpoints={ctx.checkpoints}",
        ), manifest, evidence

    def _build_manifest(self, plan: ExecutionPlan, ctx: _ExecutionContext) -> RunManifest:
        assert ctx.dataset_fingerprint is not None and ctx.split_fingerprint is not None
        assert ctx.model is not None
        dataset = next(ds for ds in plan.datasets if ds.qualified_name == plan.pipeline.input_dataset)
        # Only the selected dataset and effective ordered operations affect this plan.
        # Paths/unused datasets are not a part of the semantic plan identity.
        plan_payload = {
            "ir_version": plan.ir_version, "dataset": {"name": dataset.qualified_name, "schema": dataset.schema},
            "operations": [{"type": type(op).__name__, "fields": asdict(op)} for op in plan.all_ops],
            "model": {"type": plan.model.type_name, "params": plan.model.params},
        }
        return build_manifest(
            provenance="observed_pandas", experiment=f"{plan.timeline}:{plan.experiment_name}",
            dataset=ctx.dataset_fingerprint, split=ctx.split_fingerprint,
            model={"type": plan.model.type_name, "declared_params": plan.model.params,
                   "effective_params": ctx.model.get_params(deep=False)},
            configuration={"backend": self.name, "ir_version": plan.ir_version,
                           "plan_sha256": hash_json(plan_payload), "seed": self.seed,
                           "requested_num_threads": self.requested_num_threads,
                           "evaluation": "shuffled_holdout", "train_ratio": ctx.train_ratio,
                           "target": ctx.target, "features": list(ctx.features or ()),
                           "metric_names": list(plan.metrics),
                           "prediction_fingerprints": ctx.prediction_fingerprints},
            metrics=ctx.metrics,
        )

    # ---- helpers ----

    def _load_dataset(self, plan: ExecutionPlan, ctx: _ExecutionContext) -> pd.DataFrame:
        target_qname = plan.pipeline.input_dataset
        for ds in plan.datasets:
            if ds.qualified_name == target_qname:
                source_path = self.data_root / ds.source
                if ctx.capture:
                    # Hash precisely the snapshot fed into the parser, not a second
                    # read of the path. This opt-in path supports local CSV/Parquet.
                    suffix = source_path.suffix.lower()
                    if suffix not in (".csv", ".parquet"):
                        raise PandasExecutionError("Manifest capture requires a local .csv or .parquet file.")
                    raw = source_path.read_bytes()
                    ctx.dataset_fingerprint = {**fingerprint_bytes(raw), "dataset": target_qname, "format": suffix[1:]}
                    reader = pd.read_parquet if suffix == ".parquet" else pd.read_csv
                    df = reader(BytesIO(raw))
                    if not df.index.is_unique:
                        raise PandasExecutionError("Manifest capture requires a unique source index for row identity.")
                    ctx.source_index = df.index.copy()
                    return df
                if str(ds.source).endswith(".parquet"):
                    return pd.read_parquet(source_path)
                return pd.read_csv(source_path)
        raise PandasExecutionError(f"Dataset {target_qname!r} not found in plan.datasets")

    def _dispatch(self, op: Op, ctx: _ExecutionContext, plan: ExecutionPlan) -> None:
        if isinstance(op, DeriveOp):
            self._apply_derive(op, ctx)
        elif isinstance(op, SelectOp):
            self._apply_select(op, ctx)
        elif isinstance(op, WhereOp):
            self._apply_where(op, ctx)
        elif isinstance(op, FeaturesOp):
            self._apply_features(op, ctx)
        elif isinstance(op, TargetOp):
            self._apply_target(op, ctx)
        elif isinstance(op, SplitOp):
            self._apply_split(op, ctx)
        elif isinstance(op, CheckpointOp):
            ctx.checkpoints.append(op.name)
        elif isinstance(op, TrainOp):
            self._apply_train(op, ctx, plan)
        elif isinstance(op, EvalOp):
            self._apply_eval(op, ctx)
        else:
            raise PandasExecutionError(
                f"PandasBackend cannot execute op type: {type(op).__name__}. "
                f"Add a branch in PandasBackend._dispatch."
            )

    def _apply_derive(self, op: DeriveOp, ctx: _ExecutionContext) -> None:
        assert ctx.df is not None
        df = ctx.df.copy()
        df[op.target] = df.eval(op.expression, engine="python")
        ctx.df = df

    def _apply_select(self, op: SelectOp, ctx: _ExecutionContext) -> None:
        assert ctx.df is not None
        ctx.df = ctx.df[list(op.fields)].copy()

    def _apply_where(self, op: WhereOp, ctx: _ExecutionContext) -> None:
        assert ctx.df is not None
        mask = ctx.df.eval(op.condition, engine="python")
        ctx.df = ctx.df[mask].copy()

    def _apply_features(self, op: FeaturesOp, ctx: _ExecutionContext) -> None:
        ctx.features = tuple(op.fields)

    def _apply_target(self, op: TargetOp, ctx: _ExecutionContext) -> None:
        ctx.target = op.field

    def _apply_split(self, op: SplitOp, ctx: _ExecutionContext) -> None:
        if not 0 < op.train_ratio < 1:
            raise PandasExecutionError("The `split` train ratio must be between 0 and 1.")
        ctx.train_ratio = op.train_ratio

    def _apply_train(
        self, op: TrainOp, ctx: _ExecutionContext, plan: ExecutionPlan
    ) -> None:
        if ctx.target is None:
            raise PandasExecutionError(
                "Cannot train: no `target` op was declared in the pipeline."
            )
        if ctx.train_ratio is None:
            raise PandasExecutionError(
                "Cannot train: declare `split` (e.g. `split 0.8`) for held-out evaluation."
            )
        assert ctx.df is not None
        # Resolve features against the final transformed frame, not a stale split.
        if ctx.features is None:
            ctx.features = tuple(c for c in ctx.df.columns if c != ctx.target)
        if ctx.target in ctx.features:
            raise PandasExecutionError("Target column must not also appear in features.")
        if not ctx.features or len(set(ctx.features)) != len(ctx.features):
            raise PandasExecutionError("Features must be nonempty and contain no duplicates.")
        from sklearn.model_selection import train_test_split

        train, test = train_test_split(
            ctx.df, train_size=ctx.train_ratio, random_state=self.seed, shuffle=True,
        )
        if ctx.capture:
            assert ctx.source_index is not None
            # Convert preserved source labels back to zero-based row positions,
            # before reset_index discards the membership evidence.
            ctx.test_positions = tuple(int(pos) for pos in ctx.source_index.get_indexer(test.index))
            ctx.split_fingerprint = fingerprint_split(
                ctx.source_index.get_indexer(train.index), ctx.test_positions,
                row_count=len(ctx.source_index),
            )
        ctx.train_df = train.reset_index(drop=True)
        ctx.test_df = test.reset_index(drop=True)
        X_train = ctx.train_df[list(ctx.features)]
        y_train = ctx.train_df[ctx.target]
        ctx.model = build_model(plan.model.type_name, plan.model.params, seed=self.seed)
        ctx.model.fit(X_train, y_train)

    def _apply_eval(self, op: EvalOp, ctx: _ExecutionContext) -> None:
        if (
            ctx.model is None
            or ctx.test_df is None
            or ctx.target is None
            or ctx.features is None
        ):
            raise PandasExecutionError(
                "Cannot evaluate: train was not run successfully."
            )
        X_test = ctx.test_df[list(ctx.features)]
        y_true = ctx.test_df[ctx.target]
        if ctx.capture and SUPPORTED_METRICS.intersection(op.metrics):
            # Use the exact predictions that contribute to the recorded scores.
            predictions = ctx.model.predict(X_test)
            ctx.labels = tuple(y_true.tolist())
            ctx.predictions = tuple(predictions.tolist())
            for metric_name in op.metrics:
                if metric_name == "accuracy":
                    value = accuracy_score(y_true, predictions)
                elif metric_name == "mae":
                    value = mean_absolute_error(y_true, predictions)
                elif metric_name == "rmse":
                    value = np.sqrt(mean_squared_error(y_true, predictions))
                else:
                    value = compute_metric(metric_name, ctx.model, X_test, y_true)
                ctx.metrics[metric_name] = float(value)
                if metric_name in SUPPORTED_METRICS:
                    ctx.prediction_fingerprints[metric_name] = prediction_fingerprint(
                        metric_name, ctx.test_positions, ctx.labels, ctx.predictions)
        else:
            for metric_name in op.metrics:
                ctx.metrics[metric_name] = float(compute_metric(metric_name, ctx.model, X_test, y_true))
