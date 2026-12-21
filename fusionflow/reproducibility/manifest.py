"""Versioned, deterministic experiment evidence with a strict JSON boundary."""
from __future__ import annotations

import hashlib
import json
import math
import operator
import os
import platform
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any, Iterable, Mapping

SCHEMA_VERSION = "1.0"
_FIELDS = frozenset({"schema_version", "provenance", "experiment", "dataset", "split",
                     "model", "configuration", "environment", "metrics"})


def canonical_json(value: Any) -> str:
    """Canonical within schema 1.0; reject non-JSON and nonfinite values."""
    def validate(item):
        if item is None or isinstance(item, (str, bool, int)):
            return
        if isinstance(item, float) and math.isfinite(item):
            return
        if isinstance(item, (list, tuple)):
            for child in item:
                validate(child)
            return
        if isinstance(item, dict) and all(isinstance(k, str) for k in item):
            for child in item.values():
                validate(child)
            return
        raise ValueError("Manifest values must be finite JSON data with string object keys.")
    validate(value)
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def hash_json(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def fingerprint_bytes(data: bytes) -> dict[str, Any]:
    return {"sha256": hashlib.sha256(data).hexdigest(), "size_bytes": len(data)}


def fingerprint_file(path: str | Path) -> dict[str, Any]:
    """Hash file bytes, without storing a filesystem path in the manifest."""
    digest = hashlib.sha256()
    size = 0
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    return {"sha256": digest.hexdigest(), "size_bytes": size}


def fingerprint_split(train_indices: Iterable[int], test_indices: Iterable[int], *,
                      row_count: int) -> dict[str, Any]:
    """Hash ordered zero-based source row positions; filtered subsets are allowed."""
    def index(value):
        if isinstance(value, bool):
            raise ValueError("Row positions must be integers, not booleans.")
        try:
            return operator.index(value)
        except TypeError as exc:
            raise ValueError("Row positions must be integers.") from exc

    row_count = index(row_count)
    if row_count < 2:
        raise ValueError("At least two source rows are required.")
    train = [index(i) for i in train_indices]
    test = [index(i) for i in test_indices]
    if not train or not test:
        raise ValueError("Train and test must both be nonempty.")
    if any(i < 0 or i >= row_count for i in train + test):
        raise ValueError("Split contains an out-of-bounds source row position.")
    tr, te = set(train), set(test)
    if len(tr) != len(train) or len(te) != len(test):
        raise ValueError("Split contains duplicate row positions.")
    if tr & te:
        raise ValueError("Train and test row positions overlap.")
    return {"row_count": row_count, "train_count": len(train), "test_count": len(test),
            "train_sha256": hash_json(train), "test_sha256": hash_json(test),
            "cohort_sha256": hash_json(sorted(tr | te)), "index_basis": "source_row_position"}


def capture_environment() -> dict[str, Any]:
    """Record selected runtime facts, not a full dependency lockfile or host identity."""
    import fusionflow
    versions = {"fusionflow": fusionflow.__version__}
    # Distinguish local/development builds with identical package version strings.
    root = Path(fusionflow.__file__).parent
    sources = sorted(root.rglob("*.py"))
    source_digest = hash_json({p.relative_to(root).as_posix(): fingerprint_file(p)["sha256"] for p in sources}) if sources else None
    for package in ("numpy", "pandas", "scikit-learn", "scipy", "threadpoolctl", "pyarrow", "fastparquet"):
        try:
            versions[package] = metadata.version(package)
        except metadata.PackageNotFoundError:
            versions[package] = None
    runtime_threads = []
    try:
        from threadpoolctl import threadpool_info
        runtime_threads = sorted(({
            key: pool.get(key) for key in ("internal_api", "user_api", "version", "num_threads", "architecture")
        } for pool in threadpool_info()), key=canonical_json)
    except ImportError:
        pass
    return {"python": platform.python_version(), "implementation": platform.python_implementation(),
            "system": platform.system(), "machine": platform.machine(), "packages": versions,
            "fusionflow_source_sha256": source_digest,
            "thread_env": {key: os.environ.get(key) for key in (
                "OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS", "PYTHONHASHSEED")},
            "observed_threadpools": runtime_threads}


def _validate_payload(payload: dict[str, Any]) -> None:
    if not isinstance(payload, dict) or set(payload) != _FIELDS or payload["schema_version"] != SCHEMA_VERSION:
        raise ValueError("Unsupported or incomplete manifest schema.")
    if payload["provenance"] not in ("observed_pandas", "declared_external"):
        raise ValueError("Unknown manifest provenance.")
    if not isinstance(payload["experiment"], str) or not payload["experiment"]:
        raise ValueError("Experiment identity must be a nonempty string.")
    for field in ("dataset", "split", "model", "configuration", "environment", "metrics"):
        if not isinstance(payload[field], dict):
            raise ValueError(f"Manifest field {field!r} must be an object.")
    if not all(isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)
               for x in payload["metrics"].values()):
        raise ValueError("Metric values must be finite real numbers.")
    def valid_hash(value):
        return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)
    dataset, split = payload["dataset"], payload["split"]
    if not valid_hash(dataset.get("sha256")) or type(dataset.get("size_bytes")) is not int or dataset["size_bytes"] < 0:
        raise ValueError("Invalid dataset fingerprint.")
    if split.get("index_basis") != "source_row_position" or not all(valid_hash(split.get(key)) for key in (
            "train_sha256", "test_sha256", "cohort_sha256")):
        raise ValueError("Invalid split fingerprint.")
    counts = [split.get(key) for key in ("row_count", "train_count", "test_count")]
    if any(type(x) is not int or x <= 0 for x in counts) or counts[1] + counts[2] > counts[0]:
        raise ValueError("Invalid split row counts.")
    canonical_json(payload)


@dataclass(frozen=True, init=False)
class RunManifest:
    """Immutable canonical payload. The checksum detects corruption, not authenticity."""
    _canonical: str

    def __init__(self, payload: dict[str, Any]):
        _validate_payload(payload)
        object.__setattr__(self, "_canonical", canonical_json(payload))

    @property
    def payload(self) -> dict[str, Any]:
        return json.loads(self._canonical)

    @property
    def manifest_id(self) -> str:
        return hashlib.sha256(self._canonical.encode("utf-8")).hexdigest()

    def to_json(self) -> str:
        return json.dumps({"manifest_id": self.manifest_id, "payload": self.payload},
                          sort_keys=True, indent=2, ensure_ascii=True, allow_nan=False)

    @classmethod
    def from_json(cls, source: str) -> RunManifest:
        def unique_object(pairs):
            result = {}
            for key, value in pairs:
                if key in result:
                    raise ValueError(f"Duplicate JSON key: {key}")
                result[key] = value
            return result
        try:
            envelope = json.loads(source, object_pairs_hook=unique_object)
            if not isinstance(envelope, dict) or set(envelope) != {"manifest_id", "payload"}:
                raise ValueError("Invalid manifest envelope.")
            result = cls(envelope["payload"])
            if envelope["manifest_id"] != result.manifest_id:
                raise ValueError("Manifest checksum mismatch.")
            return result
        except (TypeError, KeyError) as exc:
            raise ValueError("Invalid manifest envelope.") from exc


def build_manifest(*, provenance: str, experiment: str, dataset: dict, split: dict,
                   model: dict, configuration: dict, metrics: Mapping[str, float]) -> RunManifest:
    return RunManifest({"schema_version": SCHEMA_VERSION, "provenance": provenance,
                        "experiment": experiment, "dataset": dataset, "split": split,
                        "model": model, "configuration": configuration,
                        "environment": capture_environment(), "metrics": dict(metrics)})


def capture_external(*, experiment: str, dataset_path: str | Path, row_count: int,
                     train_indices: Iterable[int], test_indices: Iterable[int],
                     model: dict, seed: int, metrics: Mapping[str, float],
                     code_path: str | Path | None = None) -> RunManifest:
    """Capture user-declared Python run facts. Does not execute or verify model training.

    Positions refer to the file's logical row order; caller supplies row count, split,
    model parameters and measured metrics. Only simple JSON model metadata is accepted.
    """
    if type(seed) is not int:
        raise ValueError("seed must be an integer.")
    return build_manifest(provenance="declared_external", experiment=experiment,
                          dataset=fingerprint_file(dataset_path),
                          split=fingerprint_split(train_indices, test_indices, row_count=row_count),
                          model=model, configuration={"seed": seed, "code": fingerprint_file(code_path) if code_path is not None else None},
                          metrics=metrics)


@dataclass(frozen=True)
class ManifestComparison:
    identical: bool
    changed_fields: tuple[str, ...]
    same_dataset: bool
    same_split: bool


def compare_manifests(before: RunManifest, after: RunManifest) -> ManifestComparison:
    """Describe differences only; comparable scores or model promotion are not inferred."""
    a, b = before.payload, after.payload
    changed = tuple(sorted(k for k in _FIELDS if canonical_json(a[k]) != canonical_json(b[k])))
    same_dataset = a["dataset"]["sha256"] == b["dataset"]["sha256"]
    return ManifestComparison(not changed, changed, same_dataset, same_dataset and a["split"] == b["split"])
