# Experiment manifests (preview)

FusionFlow can record portable ML experiment facts without requiring a new
language. This feature is available in the v0.5 development branch; the public
PyPI release may be older. Install from a checkout with `pip install -e .`.

## 1. Observed FusionFlow execution

```bash
fusionflow run examples/iris.ff --manifest baseline.json
fusionflow run examples/iris.ff --seed 99 --manifest candidate.json
fusionflow manifest check baseline.json
fusionflow manifest compare baseline.json candidate.json
```

`--manifest` is opt-in and writes a separate JSON artifact without changing the
normal `RunResult` format. The output path must not exist and must be distinct
from `--out`. Failed executions emit no manifest. The noop backend cannot
capture observed runs.

The Pandas backend captures the exact CSV/Parquet file bytes it parses, ordered
train and test **source row positions** before indexes are reset, the effective
estimator parameters, evaluation configuration, and observed metrics. Filtered
cohorts are supported. The dataset is read into memory as a byte snapshot, so
capture increases peak memory usage; no distributed, compressed CSV, remote or
partitioned dataset capture is promised. Parquet requires a compatible optional
reader and unique source index. The tests currently use CSV.

## 2. Existing Python and scikit-learn code

Keep your estimator, preprocessing, training and scoring code. Capture a
manifest after a run:

```python
from fusionflow.reproducibility import capture_external, compare_manifests

record = capture_external(
    experiment="baseline",
    dataset_path="customers.csv",
    row_count=len(df),
    train_indices=train_positions,
    test_indices=test_positions,
    model={"type": "LogisticRegression", "params": model.get_params(deep=False)},
    seed=42,
    metrics={"accuracy": float(accuracy)},
    code_path="train.py",
)
print(record.manifest_id)
with open("baseline.json", "x", encoding="utf-8") as output:
    output.write(record.to_json())
```

The variables are supplied by your existing training code. Positions must be
zero-based logical file row positions (not arbitrary dataframe index labels),
with disjoint, nonempty train and test sets and no duplicate positions. The
capture validates the supplied positions against the declared row count; it
does not inspect the actual training call or parse the external dataset to
prove its row count. Model metadata must be JSON-compatible and metrics finite.
For a complete runnable example, use `python examples/python_manifest.py`.

These records have `declared_external` provenance; they are not equivalent in
evidence strength to `observed_pandas` records. An external file or code path
can change between training and capture; call the API on your immutable inputs.

## 3. Schema 1.0

Each manifest is a JSON envelope with `manifest_id` (SHA-256 of the canonical
payload) and `payload`. The fields are:

| Field | Meaning |
|---|---|
| `schema_version` | Version of the manifest contract |
| `provenance` | `observed_pandas` or `declared_external` |
| `experiment` | Experiment identity; timeline-qualified for observed runs |
| `dataset` | SHA-256 of bytes and size; observed runs include declared dataset ID and format |
| `split` | Source row count, train/test counts, ordered position hashes, filtered cohort hash |
| `model` | Model type and parameters; observed runs include effective estimator settings |
| `configuration` | Seed, plan hash and evaluation settings for observed runs; optional code-file digest for external capture |
| `environment` | Selected dependency versions, platform/architecture, thread setting environment, observed native thread pools, available FusionFlow Python-source digest |
| `metrics` | Measured or declared finite scalar scores |

Canonical JSON uses sorted object keys, compact separators, ASCII escape and
finite JSON values. List order matters. No timestamps, raw data, machine
hostname, file path fields, or model weights are collected automatically.
Caller-supplied model metadata and experiment names can reveal private details:
review before sharing. The source hash describes package files on disk at
capture time; it does not prove the contents of every imported module.

## 4. Integrity and comparison

`manifest check` validates schema and the self-contained content checksum. It
is not a signature, attestation or dataset recheck. Anyone who can change the
payload can also recompute its checksum. `manifest compare` reports changed
fields, identical dataset bytes and identical ordered split fingerprints. Its
exit codes are 0 (identical), 1 (different), 2 (invalid/unreadable). The Python
API is `RunManifest.from_json` plus `compare_manifests`.

Matching dataset bytes and split positions does not prove equivalent labels,
feature engineering, metric configuration, independence or statistical model
improvement. The environment snapshot is not a full lockfile and does not
promise cross-machine bitwise reproducibility. The [paired evaluation preview](paired-evaluation.md) assesses fixed holdout
predictions under explicit assumptions. Cryptographic signing and automated
promotion remain future work.
