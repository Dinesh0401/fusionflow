"""Paired nonparametric bootstrap for fixed, independent holdout observations.

This module assesses evidence for a metric change, not deployment readiness.
It does not correct repeated holdout reuse, adaptive selection or dependence.
"""
from __future__ import annotations

import math
import operator
from dataclasses import dataclass
from typing import Iterable

import numpy as np

from fusionflow.reproducibility import RunManifest
from fusionflow.reproducibility.manifest import hash_json

SUPPORTED_METRICS = frozenset({"accuracy", "mae", "rmse"})


def _scalar(value):
    if isinstance(value, np.generic):
        value = value.item()
    if type(value) not in (str, bool, int, float) or (isinstance(value, float) and not math.isfinite(value)):
        raise ValueError("Predictions and labels must contain finite JSON scalar values.")
    return value


def _position(value):
    if isinstance(value, (bool, np.bool_)):
        raise ValueError("Test positions must be integers.")
    try:
        return operator.index(value)
    except TypeError as exc:
        raise ValueError("Test positions must be integers.") from exc


def _values(metric, y_true, y_pred):
    if metric == "accuracy":
        return np.asarray([a == b for a, b in zip(y_true, y_pred)], dtype=float)
    if any(type(x) not in (int, float) for x in (*y_true, *y_pred)):
        raise ValueError("Regression evidence requires numeric labels and predictions.")
    with np.errstate(over="ignore", invalid="ignore"):
        errors = np.asarray(y_true, dtype=float) - np.asarray(y_pred, dtype=float)
        values = np.abs(errors) if metric == "mae" else np.square(errors)
    if not np.isfinite(values).all():
        raise ValueError("Nonfinite per-observation loss.")
    return values


def _aggregate(metric, values, axis=None):
    result = np.mean(values, axis=axis)
    return np.sqrt(result) if metric == "rmse" else result


def _gain(metric, baseline, candidate):
    return candidate - baseline if metric == "accuracy" else baseline - candidate


def prediction_fingerprint(metric: str, test_positions: Iterable[int], y_true: Iterable, y_pred: Iterable) -> str:
    """Content identity of ordered metric inputs (not persisted in the manifest)."""
    return hash_json({"metric": metric, "positions": [_position(v) for v in test_positions],
                      "y_true": [_scalar(v) for v in y_true], "y_pred": [_scalar(v) for v in y_pred]})


@dataclass(frozen=True, init=False)
class PredictionEvidence:
    """Caller-supplied prediction vector, checked against a manifest's holdout and score.

    If the observed backend recorded a matching prediction fingerprint, evidence
    is labeled manifest_bound. This is content binding, not a signed attestation.
    Raw labels/predictions stay in this Python object and should be treated as private.
    """
    manifest: RunManifest
    metric: str
    test_positions: tuple[int, ...]
    y_true: tuple
    y_pred: tuple
    protocol_id: str
    provenance: str
    score: float

    def __init__(self, manifest: RunManifest, *, metric: str, test_positions: Iterable[int],
                 y_true: Iterable, y_pred: Iterable, protocol_id: str):
        if metric not in SUPPORTED_METRICS:
            raise ValueError(f"Unsupported paired metric: {metric!r}; choose accuracy, mae or rmse.")
        if not isinstance(protocol_id, str) or not protocol_id.strip():
            raise ValueError("An explicit evaluation protocol ID is required.")
        positions = tuple(_position(x) for x in test_positions)
        truth, pred = tuple(_scalar(x) for x in y_true), tuple(_scalar(x) for x in y_pred)
        payload = manifest.payload
        split = payload["split"]
        if not positions or len(positions) != len(truth) or len(truth) != len(pred):
            raise ValueError("Predictions, labels and row positions must have the same nonzero length.")
        if len(positions) != split["test_count"] or len(set(positions)) != len(positions) or any(
                x < 0 or x >= split["row_count"] for x in positions):
            raise ValueError("Test row count/positions do not match the manifest.")
        if hash_json(list(positions)) != split["test_sha256"]:
            raise ValueError("Ordered test positions do not match the manifest fingerprint.")
        score = float(_aggregate(metric, _values(metric, truth, pred)))
        reported = payload["metrics"].get(metric)
        if reported is None or not math.isfinite(score) or not math.isclose(score, reported, abs_tol=1e-9, rel_tol=1e-9):
            raise ValueError("Recomputed score does not match the manifest metric.")
        digest = prediction_fingerprint(metric, positions, truth, pred)
        bound = payload["configuration"].get("prediction_fingerprints", {}).get(metric)
        if bound is not None and digest != bound:
            raise ValueError("Predictions do not match the manifest-bound fingerprint.")
        provenance = "manifest_bound" if bound == digest and payload["provenance"] == "observed_pandas" else "caller_supplied"
        for key, value in {"manifest": manifest, "metric": metric, "test_positions": positions,
                           "y_true": truth, "y_pred": pred, "protocol_id": protocol_id,
                           "provenance": provenance, "score": score}.items():
            object.__setattr__(self, key, value)


@dataclass(frozen=True)
class PairedAssessment:
    status: str
    reasons: tuple[str, ...]
    metric: str | None
    n: int
    baseline_score: float | None = None
    candidate_score: float | None = None
    gain: float | None = None
    lower: float | None = None
    upper: float | None = None
    confidence: float | None = None
    minimum_gain: float | None = None
    resamples: int | None = None
    seed: int | None = None
    provenance: tuple[str, ...] = ()


def assess_paired(baseline: PredictionEvidence, candidate: PredictionEvidence, *,
                  independent_holdout: bool = False, minimum_gain: float = 0.0,
                  confidence: float = 0.95, min_observations: int = 30,
                  resamples: int = 2000, seed: int = 42) -> PairedAssessment:
    """Assess a *fixed* candidate with aligned holdout predictions via paired bootstrap.

    Gain is positive for better performance in all metrics. Default abstention
    requires an explicit assertion of independent, non-adaptively reused holdout
    observations. Percentile intervals are approximate; caller must choose a
    scientifically appropriate design and practical margin. No model is promoted.
    """
    if type(min_observations) is not int or min_observations < 2:
        raise ValueError("min_observations must be an integer >= 2.")
    if type(resamples) is not int or not 1000 <= resamples <= 20000:
        raise ValueError("resamples must be an integer in [1000, 20000].")
    if type(seed) is not int or seed < 0:
        raise ValueError("seed must be a nonnegative integer.")
    if isinstance(minimum_gain, bool) or not math.isfinite(minimum_gain) or minimum_gain < 0 or not 0 < confidence < 1:
        raise ValueError("Require finite nonnegative minimum_gain and 0 < confidence < 1.")
    a, b = baseline.manifest.payload, candidate.manifest.payload
    reasons = []
    if baseline.metric != candidate.metric:
        reasons.append("metric_mismatch")
    if a["dataset"]["sha256"] != b["dataset"]["sha256"]:
        reasons.append("dataset_mismatch")
    if a["split"] != b["split"] or baseline.test_positions != candidate.test_positions:
        reasons.append("split_mismatch")
    if hash_json(baseline.y_true) != hash_json(candidate.y_true):
        reasons.append("label_mismatch")
    if baseline.protocol_id != candidate.protocol_id:
        reasons.append("protocol_mismatch")
    target_a, target_b = a["configuration"].get("target"), b["configuration"].get("target")
    if target_a != target_b and target_a is not None and target_b is not None:
        reasons.append("target_mismatch")
    provenance = (baseline.provenance, candidate.provenance)
    n = len(baseline.test_positions)
    if reasons:
        return PairedAssessment("not_comparable", tuple(reasons), None, n, provenance=provenance)
    metric = baseline.metric
    gain = float(_gain(metric, baseline.score, candidate.score))
    if independent_holdout is not True:
        reasons.append("independent_fixed_holdout_not_confirmed")
    if n < min_observations:
        reasons.append("too_few_observations")
    if reasons:
        return PairedAssessment("insufficient_evidence", tuple(reasons), metric, n,
                                baseline.score, candidate.score, gain, provenance=provenance)

    losses_a = _values(metric, baseline.y_true, baseline.y_pred)
    losses_b = _values(metric, candidate.y_true, candidate.y_pred)
    rng = np.random.default_rng(seed)
    gains = np.empty(resamples, dtype=float)
    # Bound temporary memory while keeping the same paired resampling design.
    batch = max(1, min(256, 500_000 // n))
    for start in range(0, resamples, batch):
        count = min(batch, resamples - start)
        indices = rng.integers(0, n, size=(count, n))
        a_scores = _aggregate(metric, losses_a[indices], axis=1)
        b_scores = _aggregate(metric, losses_b[indices], axis=1)
        gains[start:start + count] = _gain(metric, a_scores, b_scores)
    if not np.isfinite(gains).all():
        raise ValueError("Bootstrap encountered nonfinite gain; rescale metric inputs.")
    alpha = (1 - confidence) / 2
    lower, upper = (float(x) for x in np.quantile(gains, [alpha, 1 - alpha]))
    status = "improvement_supported" if lower > minimum_gain else "not_demonstrated"
    return PairedAssessment(status, (), metric, n, baseline.score, candidate.score, gain,
                            lower, upper, confidence, minimum_gain, resamples, seed, provenance)
