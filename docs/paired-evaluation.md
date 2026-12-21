# Paired evaluation (v0.6 research preview)

An increase in a metric is not enough to promote a model. FusionFlow now provides
an experimental, conservative paired holdout assessment for `accuracy`, `mae`
and `rmse`. The model is never automatically deployed or merged.

## Observed execution

The Pandas backend can return private, in-memory prediction evidence alongside
its run and manifest:

```python
from fusionflow.evaluation import assess_paired
from fusionflow.executor import PandasBackend

backend = PandasBackend(seed=42, data_root="examples")
base, base_manifest, base_evidence = backend.execute_with_evidence(
    baseline_plan, protocol_id="fixed-holdout-v1"
)
cand, cand_manifest, cand_evidence = backend.execute_with_evidence(
    candidate_plan, protocol_id="fixed-holdout-v1"
)
# Check both results succeeded before accessing evidence.
report = assess_paired(base_evidence["accuracy"], cand_evidence["accuracy"],
                       minimum_gain=0.01, independent_holdout=True)
print(report)
```

Plans are loaded from the Temporal IR with `load_plan`; see the runnable
`examples/paired_evaluation.py` for complete code. The protocol label comes from
the caller. Set `independent_holdout=True` only if the fixed untouched holdout
has independent observations and candidates were not selected using it. If
that cannot be established, leave it false (the default).

The actual predictions used to compute supported metrics are hashed into the
observed manifest together with ordered test positions and labels. Raw
predictions and labels remain in the Python evidence object; do not share that
object if it contains sensitive data. The hash is a content binding, not a
signature or proof of training provenance. Existing manifests without prediction
fingerprints remain readable. The old run result format is unchanged.

## Existing Python code

Use `PredictionEvidence(manifest, metric="accuracy", test_positions=positions,
y_true=labels, y_pred=predictions, protocol_id="fixed-holdout-v1")`. The object
checks the ordered holdout fingerprint, row counts and recomputed metric.
External predictions are labeled `caller_supplied`, not observed execution.
If a manifest contains a prediction fingerprint, mismatching evidence is rejected
even if its aggregate metric is identical.

## Assessment rules

`not_comparable` if dataset bytes, ordered split, true labels, metric, protocol ID
or known target differ. `insufficient_evidence` if independence is not confirmed
or the sample count is below a configurable threshold (default 30).

When comparable, the method resamples aligned test-row pairs with replacement.
For accuracy the gain is candidate minus baseline; for MAE/RMSE it is baseline
minus candidate. For RMSE each resample computes both RMSEs rather than averaging
per-row root squared errors. The method uses a seeded percentile bootstrap with
2,000 resamples by default and reports a two-sided 95% approximate interval.
`improvement_supported` requires the lower interval endpoint to exceed the
minimum meaningful gain; otherwise the result is `not_demonstrated`.

The interval is conditional on the held-out sample and the fixed fitted models.
It does not account for adaptive test reuse, selection among many candidates,
training randomness, temporal/group dependence, distribution shifts or multiple
comparisons. The independence assertion is not verified by the library. This
is a research preview, not a statistical guarantee or automatic promotion engine.
Group/time-series or repeated-selection protocols need an appropriate separate
method. Keep final evaluation data untouched and require domain review.
