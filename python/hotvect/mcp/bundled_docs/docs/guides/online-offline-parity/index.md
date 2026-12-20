---
title: Investigate Online/Offline Parity Gaps
description: Debug cases where live-serving scores diverge from offline replay even when the trained model is supposed to be the same.
tags: [debugging, parity, serving, feature-logging, regression]
difficulty: advanced
estimated_time: 30 minutes
prerequisites:
  - Logged online scores or request-level serving logs
  - Retained live parameter artifacts and, for changing shared dependencies or slots, an EMS history export
  - A replayable sample of live requests
related_docs:
  - ../feature-audits/index.md
  - ../feature-logging/index.md
  - ../score-equivalence/index.md
  - ../slot-evaluation/index.md
related_commands:
  - hv algorithm predict
  - hv exp history export
  - hv algorithm audit
  - hv-ext compare-jsonl
next_steps:
  - Add a diagnostic release with request-level debug properties
  - Verify the fix in a shadow environment before cutting a clean release
---

# Investigate online/offline parity gaps

This guide is for a specific failure mode:

- the model or algorithm **should** be the same online and offline,
- but logged online scores do **not** match offline replay closely enough to explain a rollout.

Typical causes are not model-quality issues. They are usually:

- comparing the wrong dates, parameters, or traffic slice,
- request-contract bugs against external dependencies,
- fallback behavior hiding a failed fetch,
- offline replay using richer preattached data than the live request path.

## 1. Align the comparison contract first

Before debugging features, make sure you are comparing the same thing.

Keep these fixed:

- same live time window,
- same rollout cell / traffic slice,
- same algorithm version,
- same root and dependency parameter identities,
- same request rows.

If your serving platform rotates parameter files, do not compare one side with “latest” and the other with a previous parameter id. Treat the exact live parameter bundle as part of the contract.

## 2. Measure replay-vs-online parity within one version

Do this **before** comparing treatment vs control.

For a fixed model with only private dependencies:

1. take request rows from the live period,
2. replay them offline with the exact live parameters ZIP,
3. compare replayed scores to the logged online scores.

### Replay shared state and slot assignments

A root ZIP does not contain independently refreshed shared parameters. For a composed serving graph, export the
bounded EMS history and replay the recorded selections:

```bash
hv exp history export --root-slot search \
  --from 2000-01-07 --through 2000-01-08 --output ./ems-history.json

hv algorithm predict --ems-slot search --ems-history ./ems-history.json \
  --request-time-json-pointer /occurred_at --assignment-key-json-pointer /customer_id \
  --debug-data-json-pointer /metadata/debug \
  --source-path ./live-requests --dest-path ./replay.predict --metadata-path ./replay.metadata
```

Use pointers matching the request log. The debug payload's `__serving_selection` must contain the complete
`AlgorithmExecution.selection()`, including dependency parameter IDs and slot assignments. The decoder also exposes
the original request timestamp through `Request.occurredAt()`. Add `--domain-model-jar` when the application requires it.
Omit candidate algorithm options for serving replay: supplying a candidate root instead produces counterfactual scores.
The [slot evaluation guide](../slot-evaluation/index.md#export-history-for-replay-or-backtests) describes export bounds,
logging and artifact retention.

Shared feature state selects a retained logged parameter ID, then its equivalent cutoff, then estimates from request
time minus `parameter_updates.assumed_delay`. Model/slot routing can also estimate an unavailable recorded selection.
Inspect `selection_estimated` and the `serving_selection_replay` coverage counters; report exact and estimated rows
separately when judging parity. Skipped and decoder-filtered rows are coverage gaps. A successful run with estimated,
partial or zero coverage does not establish exact online/offline parity.

### Compare scores and coverage

Track at least:

- score MAE,
- p95 / p99 absolute score delta,
- top-1 agreement,
- rank delta distribution.

This tells you whether the problem is:

- a real online/offline parity gap inside one version, or
- a genuine model difference between two versions.

When reading Hotvect `result.json`, an online metric dimension appears only if it is present for **every** scored
prediction row. A partially populated dimension is omitted rather than evaluated on a moving subset. Treat a missing
dimension as “not comparable,” not as zero performance or evidence that parity is good; inspect the input/logging
contract first.

## 3. Use `hv algorithm audit` and `hv algorithm predict` for offline localization

When replay parity is bad, localize the first mismatch offline:

1. run `hv algorithm audit` for the same rows,
2. compare feature JSONL across versions or against a known-good build,
3. run `hv algorithm predict --log-features` if you need dependency-level features in the prediction output.

For a fixed artifact, use:

```bash
hv algorithm audit \
  --algorithm-jar /path/to/algo.jar \
  --algorithm-name <algorithm-name> \
  --parameter-path /path/to/live.parameters.zip \
  --source-path /path/to/live-sampled-rows.jsonl.gz \
  --dest-path replay.audit \
  --ordered \
  --samples 100

hv algorithm predict --log-features \
  --algorithm-jar /path/to/algo.jar \
  --algorithm-name <algorithm-name> \
  --parameter-path /path/to/live.parameters.zip \
  --source-path /path/to/live-sampled-rows.jsonl.gz \
  --dest-path replay.predict \
  --ordered \
  --samples 100
```

For historical replay, add `--log-features` to the history prediction command above to preserve its model and state
selection while inspecting features. `audit` does not accept EMS history; use it for a deliberately fixed composition
or single-algorithm investigation.

If offline audit and predict look healthy but the live system does not, the problem is usually in the online request path, not the model itself.

## 4. Remember that offline replay can hide live request bugs

Some offline pipelines attach external features directly to the replay row. When that happens, offline replay can look healthy even if the live request path is wrong.

This is the most common trap in serving regressions:

- offline already has the dependency payload,
- online must fetch it with the correct ids and requested fields.

So treat offline replay as necessary, but not sufficient, evidence.

## 5. Instrument live scoring with request-level diagnostics

When the bug only appears in serving, add a **diagnostic release** that logs request-level information through `BulkScoreResponse.additionalProperties()`.

Good request-level fields are:

- request count sent to an external dependency,
- entity count returned,
- failure string,
- explicit fallback flag,
- counts before and after any merge step.

If candidate-level detail matters, add sampled values through `ScoringDecision.additionalProperties()` or sampled response-level payloads.

### What to log

Keep the keys:

- flat,
- scalar where possible,
- pre-merge and pre-fallback.

Good examples:

```json
{
  "additional_properties": {
    "dependency_request_count": 8,
    "dependency_result_count": 0,
    "dependency_failure": "example failure",
    "fallback_used": true,
    "feature_sample_meta_json": "[{\"action_id\":\"ITEM_FAKE_001\",\"action_index\":0}]",
    "feature_sample_tsv": "0.25\tFAKE_VALUE_A\t..."
  }
}
```

Why log before merge/fallback:

- a final merged response can hide which branch actually failed,
- a fallback can make the request look superficially healthy,
- the root cause is often only visible in the pre-merge counts or failure string.

## 6. Sample model input in a compact, reproducible form

When you need to compare exact live vs offline model input, log a low-rate sample of the transformed feature vector.

For CatBoost-style scorers, a compact pattern is:

- a small metadata JSON for row identity,
- a TSV row for the actual ordered model input.

This is better than large nested JSON dumps because:

- it is deterministic,
- it is smaller,
- it can be compared offline with the same column ordering.

## 7. Common serving-side failure classes

The same patterns show up repeatedly:

### Wrong request fields

The algorithm definition asks for the wrong field key, or emits an empty field list for a dependency.

Symptom:

- request counts look fine,
- entity counts may look non-zero,
- downstream feature maps are empty or nearly empty.

### Normalized ids collide

The request builder normalizes entity ids (for example, stripping to one key) and creates duplicate ids.

Symptom:

- live failures such as `Duplicate key ...`,
- request-level fallback flags,
- offline replay often misses it.

Fix:

- deduplicate normalized ids in a deterministic order before the fetch.

### Fallback hides the failure

One branch of a multi-step fetch fails, but the algorithm falls back to a partial response and still scores.

Symptom:

- the request does not crash,
- scores drift,
- logs only show the final merged response unless you explicitly log pre-fallback state.

## 8. Recommended rollout pattern

For parity fixes, use two releases:

1. **diagnostic release**
   - contains the fix,
   - keeps extra diagnostics on,
   - verify in a shadow or canary environment.
2. **clean release**
   - same fix,
   - diagnostics removed or minimized,
   - use for the real experiment or full rollout.

This lets you prove the issue is gone without mixing proof code into the long-lived release line.

## 9. A compact decision tree

- If replay-vs-online parity is already good:
  - investigate model or data differences between versions.
- If replay-vs-online parity is bad, and offline feature audits already differ:
  - fix feature engineering or parameter selection first.
- If replay-vs-online parity is bad, but offline looks healthy:
  - instrument the live request path,
  - log request counts, entity counts, failures, and sampled model input,
  - test in a shadow environment before restarting the main rollout.

## Continue the investigation

- [Feature audits](../feature-audits/index.md) compare named transformed values on a bounded input.
- [Score equivalence testing](../score-equivalence/index.md) tests whether two artifact paths preserve scores.
- [Embed Hotvect in Java](../application-integration/index.md) identifies the application-owned adapters and bindings
  that an offline replay does not reproduce automatically.
