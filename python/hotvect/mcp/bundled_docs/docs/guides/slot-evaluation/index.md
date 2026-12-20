---
title: Evaluate serving slots from the schedule tick
description: Replay a configured window of serving selections in one SageMaker job per slot and evaluation period.
tags: [evaluation, scheduling, ems, serving]
---

# Evaluate serving slots from the schedule tick

`hv schedule evaluation tick` evaluates each configured root slot at a fixed UTC cadence. It runs independently of
`hv schedule training tick`, so a host can run evaluation while training is paused. The logical target is **one slot and
one `evaluation_cutoff_time`**. Its request window can contain many committed partitions. One scheduled SageMaker
job replays all selected compositions and writes one report for that target.

For a first run, [configure the slot](#configure-the-schedule), [commit its request partitions and history](#commit-the-two-inputs),
then use `hv schedule evaluation explain --slot search` to see whether the target is ready. For a period
older than the current cutoff, use a [bounded backfill](#run-and-inspect). To compare a changed root model
on the same rows, use the [candidate backtest](#test-a-candidate-in-the-historical-environment).

Historical compositions come from an EMS HTTP export. Preparation reads EMS metadata and artifact definitions,
without scanning request logs or constructing algorithms. The worker constructs the exported compositions and feature
histories when execution starts. Periods in one exported history share unchanged algorithm artifacts and feature
histories, so a configuration change does not reconstruct the same history. Those resources remain alive until the
prediction task finishes. Routing indexes are prepared before scoring; request rows do not scan the history's periods,
all compositions, or retained parameter IDs repeatedly. For each row it uses the recorded `AlgorithmExecution.selection()` when prepared.
Otherwise it uses the EMS configuration effective at request time, retaining recorded variant assignments when possible,
or assigning from the configured assignment key. Estimated selections are marked in prediction output and counted.
A stale pod's unretained model therefore need not prevent scoring; the report distinguishes estimation from exact replay.

For incremental shared state, consumers call `ReplayableFeatureState<V>.forRequest(request)` once and use the returned view.
Replay puts recorded state IDs on the decoded request. Selection tries the retained parameter ID, then its exact cutoff,
then the request timestamp minus `parameter_updates.assumed_delay` (default `PT5M`, independent of patch cadence).
A retained ID or cutoff works without a timestamp; the time estimate requires one and checks history coverage.

## Configure the schedule

Add `slot_evaluation` to the existing `schedule` object. Each slot declares one shared request-log contract because
one job may replay several algorithm variants. `request_data_spec` uses the same `uri`, `window`, `lag`,
`partition_duration`, and optional `partition` concepts as scheduled algorithm inputs. Its required
`request_time_json_pointer` locates an aware request timestamp. Optional `debug_data_json_pointer` locates the debug
payload; `assignment_key_json_pointer` enables reassignment when recorded variants cannot be used. `evaluation_interval` is
the job cadence, separate from the request partition cadence. The schedule-wide SageMaker definition supplies the
role, resources, and stopping condition. The merged shared/slot definition must supply an explicit evaluation image;
each slot may override other permitted SageMaker fields.

The aware UTC `evaluation_cutoff_time = E` selects the completed request-log window
`[E - lag - window, E - lag)`. This evaluation clock is independent of an artifact's `training_cutoff_time = C`.
Held-out model tests use `test_data_spec.window` forward from C, `[C, C + window)`, with zero test lag;
slot replay looks backward from E and permits a request-log lag for delayed outcomes.

```json
{
  "schedule": {
    "data_environment": "production",
    "control_prefix": "s3://example-bucket/hotvect/schedule",
    "job_name_prefix": "hv-prod",
    "sagemaker_training_job_definition": {
      "RoleArn": "arn:aws:iam::123456789012:role/hotvect-training",
      "ResourceConfig": {
        "InstanceType": "ml.m5.12xlarge",
        "InstanceCount": 1,
        "VolumeSizeInGB": 100
      },
      "StoppingCondition": {"MaxRuntimeInSeconds": 21000}
    },
    "slot_evaluation": {
      "report_prefix": "s3://example-bucket/hotvect/slot-reports",
      "slots": {
        "search": {
          "request_data_spec": {
            "uri": {"production": "s3://example-bucket/serving-requests/search"},
            "window": "P1D",
            "lag": "PT0S",
            "partition_duration": "PT1H",
            "debug_data_json_pointer": "/metadata/debug",
            "request_time_json_pointer": "/occurred_at",
            "assignment_key_json_pointer": "/customer_id"
          },
          "history_prefix": "s3://example-bucket/ems-history/search",
          "evaluation_interval": "P1D",
          "evaluation": {},
          "sagemaker_training_job_definition": {
            "AlgorithmSpecification": {
              "TrainingImage": "123456789012.dkr.ecr.eu-central-1.amazonaws.com/hotvect:12.9.0"
            }
          }
        }
      }
    }
  }
}
```

`schedule.data_environment` resolves the `uri` map. The SageMaker evaluation worker reads S3 files. The intervals are fixed ISO-8601 durations, with target times
aligned to the UTC epoch as in scheduled training. Partition labels are the **start** of `[label, label + partition_duration)`, as in training. Every
expected partition needs `_SUCCESS`, including an empty batch. The default partition layout follows the precision of
`partition_duration`: daily `dt=%Y-%m-%d`, hourly `dt=%Y-%m-%d/hour=%H`, then minute and second components as needed.
Set `partition` for another `strftime` layout. For example, `window: "P2D"`, `partition_duration: "PT12H"`, and
`evaluation_interval: "P1D"` evaluates four half-day partitions in one job per slot per day.

The evaluation image must contain the slot evaluation worker and Java replay code. Use
`schedule.domain_model_jar_s3_uris` when algorithms require shared domain model classes. Keep the report prefix
separate from the control prefix. Choose a `job_name_prefix` unique to this schedule within the AWS account because
slot/time attempt names are deterministic.

`schedule.max_running_jobs` caps unfinished jobs separately in training and evaluation. Evaluation observes recorded
jobs before admitting pending periods, oldest first. Size both independent caps against their shared SageMaker quota
and serialize each workstream's invocations. Algorithm training
job definitions are not merged into evaluation resources, and there is no automatic inference-resource selection.

Each slot's `sagemaker_training_job_definition` overrides the schedule-wide job defaults, including instance type,
role, Spot selection and stopping conditions. Nested objects merge; lists replace the corresponding default list.
The image can come from shared config or the slot definition; a slot need not repeat a shared `TrainingImage`.
An instance type or `HotvectSubmissionOptions.PreferredInstanceTypes` list in the slot settings replaces the inherited
scalar/list choice. Ordered choices advance only on a `ResourceLimitExceeded` creation rejection, with the same job
name and one evaluation attempt.
Hotvect supplies the attempt name, `slot_evaluation_target` and `s3_uri_metadata` hyperparameters, the `requests`
channel, FastFile input mode and worker packaging flags. Attempts to replace these values are rejected. Other
hyperparameters, channels and settings are preserved,
following the [training configuration rules](../training-preparation/index.md#configuration).

## Commit the two inputs

For `evaluation_cutoff_time=2000-01-08T00:00:00+00:00` with the example configuration, the request window is
`[2000-01-07T00:00:00Z, 2000-01-08T00:00:00Z)`. Its hourly partitions and the period's EMS state are:

```text
s3://example-bucket/serving-requests/search/dt=2000-01-07/hour=00/part-00000.jsonl
s3://example-bucket/serving-requests/search/dt=2000-01-07/hour=00/_SUCCESS
... all intervening hourly partitions ...
s3://example-bucket/serving-requests/search/dt=2000-01-07/hour=23/part-00000.jsonl
s3://example-bucket/serving-requests/search/dt=2000-01-07/hour=23/_SUCCESS
s3://example-bucket/ems-history/search/evaluation_cutoff_time=20000108T000000Z/history.json
```

Publish each request `_SUCCESS` only after its partition is complete. Publish `history.json` as one complete object
and keep published inputs immutable. Empty request partitions are valid. A target is ready when every selected request
partition is committed and its history object exists. Readiness does not scan rows; coverage is measured by the worker.
The history must cover the complete request window and name the configured root slot.

### Locate the request's debug payload

Set `schedule.slot_evaluation.slots.<slot>.request_data_spec.debug_data_json_pointer` to the **entire debug payload**,
not to its `__serving_selection` member. This is an RFC 6901 JSON Pointer, not JSONPath: `/metadata/debug` selects the
`debug` field below `metadata`; `~1` escapes `/` in a field name and `~0` escapes `~`. The setting belongs to the slot's
request contract because routing happens before an algorithm's test decoder is selected.

For example, a logged request for a single model with no child dependencies can look like this. Request and outcome
fields are application-defined; the selection is the serialized object returned by `AlgorithmExecution.selection()`:

```json
{
  "request": {"query": "example query"},
  "outcome": {"reward": 1},
  "metadata": {
    "debug": {
      "feature_numeric_01": 0.25,
      "__serving_selection": {
        "rootSlot": "search",
        "runtimeId": {
          "algorithm": {
            "hyperparameterizedAlgorithmId": {
              "algorithmId": {"algorithmName": "example-ranker", "algorithmVersion": "1.0.0"},
              "hyperparameterVersion": null
            },
            "parameterId": "training_cutoff_time_20000107T000000Z-example"
          },
          "dependencies": {}
        },
        "assignments": {
          "search": {
            "variantId": "1",
            "algorithm": {
              "hyperparameterizedAlgorithmId": {
                "algorithmId": {"algorithmName": "example-ranker", "algorithmVersion": "1.0.0"},
                "hyperparameterVersion": null
              },
              "parameterId": "training_cutoff_time_20000107T000000Z-example"
            }
          }
        }
      }
    }
  }
}
```

With `/metadata/debug`, replay reads the selection from that nested debug object. The decoder receives the original
request unchanged, including the outcome and all debug fields. Additional debug fields can support other decoder
features; Hotvect only interprets `__serving_selection`. Real composed algorithms must log their complete recursive
`runtimeId.dependencies` and all slot assignments, rather than constructing a selection from the root variant alone.

A JSON string encoding that debug object is also supported at the same pointer. Given the example saved as
`request.json`, this produces that alternate representation as one JSONL record:

```python
import json
from pathlib import Path

row = json.loads(Path("request.json").read_text())
row["metadata"]["debug"] = json.dumps(row["metadata"]["debug"])
Path("requests.jsonl").write_text(json.dumps(row) + "\n")
```

The decoder still receives the original representation, so it must handle its application's encoded debug field.
No exporter projection or dataset rewrite is required just to expose the selection.

| Pointer setting | Debug payload | Decoder input |
| --- | --- | --- |
| `/metadata/debug` | Object or JSON-encoded object at that exact path | Original request line, unchanged |
| Omitted or `""` | Whole request object; `__serving_selection` is top-level | Request with only top-level `__serving_selection` removed |

A configured path has no fallback to another location. If records mix layouts, choose a consistent request contract
before committing a period; a missing configured path counts as missing selection even if a top-level selection exists.
The pointers are carried in the frozen target through worker submission. History export does not inspect request data.
The request-time pointer routes raw rows; the application decoder also sets `OfflineRequest.occurredAt()` for
feature-state time selection on decoded examples.

For historical shared state, the decoder should expose the original timestamp through `Request.occurredAt()`;
the nullable `Instant` is `null` when unknown.
Replay attaches the logged `AlgorithmSelection.runtimeId()` directly to nullable
`OfflineRequest.recordedRuntimeId()`, replacing any decoder-supplied identity. Without a logged selection, the
decoder's identity is preserved; an estimated composition is not presented as a recorded identity. History looks
up its algorithm name and version in the tree. Exact ID, exact cutoff, then timestamp selection follows
[incremental offline reconstruction](../../whats-new/incremental-parameter-state/index.md).

### Export history for replay or backtests

The metadata endpoint is `GET /slots/{slotName}/history?from=...&through=...` (EMS 15.2.0).
The export CLI addresses slots by name on the global route. Setting a project on a live Java `ServingSlot`
only scopes that runtime's live assignment reads.
It reads a consistent slot history in one read-only transaction: the configuration effective at the start plus
changes in `[from, through)`, relevant algorithm definitions, and parameter registrations. Model selection uses
only parameters already registered at each time, ordered by cutoff then bytewise parameter ID. A late registration
of an older cutoff does not replace a newer model. Historical forced user assignments cannot be reconstructed because
EMS deletes them; a recorded variant can still be replayed when that variant is prepared.

Ordinary shared models use `GET /algorithms/{name}/{version}/parameter-history` with the same time bounds.
EMS returns the parameter effective at the start plus registrations inside the period, omitting older registrations
and evaluation-results payloads. The exporter therefore transfers only the metadata needed for that interval;
late registrations retain their actual availability time.
The exporter opens model archives only for registrations that become effective. Simultaneous registrations
select one winner by cutoff and bytewise ID; older late arrivals add neither archive reads nor export periods.
Feature-state revision alternatives remain available for replay, with their metadata prepared once across periods.

Export from a developer machine or a data-preparation job using the usual EMS authentication and S3 artifact access.
Artifact reads use `aws.profile` and `aws.region` from the selected Hotvect configuration:

```sh
hv --config-path /etc/hotvect/config.json exp history export \
  --root-slot search --from 2000-01-07 --through 2000-01-08 \
  --output ./ems-history.json
```

Dates mean UTC midnight; timestamps require an offset. The bounds are half-open, unlike schedule backfill's inclusive
cutoff bounds. The command requires a new output file and does not publish it. It discovers nested slots and private/shared
dependencies from JAR definitions and parameter metadata, using ranged ZIP reads. It does not read request partitions,
list S3 prefixes to discover state, or instantiate algorithms. Shared feature histories include a bootstrap snapshot and
revisions through the requested period minus `assumed_delay`. A state introduced during the period may begin later;
requests before its coverage still cannot use a timestamp estimate. Exported references require retained artifact bytes.
Each slot response is transactionally consistent; exporting several slots is not one cross-slot database transaction.
Export completed historical periods to avoid concurrent changes while assembling the file.

The file contains `root_slot`, `from`, `through`, `captured_at`, and `periods[]`. Each period holds its effective
`slots`, `algorithms`, and `parameter_revisions`. A variant takes effect with its first algorithm change and an
experiment with its first ramp-up, which EMS records after the variant or experiment row. Adjacent identical
configurations coalesce. Feature patches share one bounded history rather than generating a composition per patch. Java
constructs immutable feature history before scoring.

For a local historical backtest, use the same file directly:

```sh
hv algorithm predict --ems-slot search --ems-history ./ems-history.json \
  --request-time-json-pointer /occurred_at --assignment-key-json-pointer /customer_id \
  --debug-data-json-pointer /metadata/debug \
  --source-path ./requests --dest-path ./predictions --metadata-path ./metadata
hv algorithm evaluate --source-path ./predictions --dest-path ./quality.json
```

Add `--domain-model-jar` for shared application classes. `--ems-history` supplies historical scoring; training feature
preparation and audit retain their existing contracts. A local backtest with no historical
configuration has no model to load; scheduled evaluation instead produces an empty-coverage report for that period.
For scheduled evaluation, your input producer uploads the completed file to the period's `history.json` URI shown
above. There is no separate Postgres export or scheduler preparation command. `hv exp snapshot export` remains the
current-state export; it is not historical replay.

### Test a candidate in the historical environment

Serving replay selects the recorded root. A candidate backtest instead fixes the supplied root and uses history for
its external dependencies. Supplying the usual algorithm options selects candidate execution:

```sh
hv algorithm predict --algorithm-jar candidate.jar --algorithm-name ranker \
  --parameter-path candidate-parameters.zip --algorithm-override candidate-overrides.json \
  --ems-slot search --ems-history ./ems-history.json \
  --request-time-json-pointer /occurred_at --assignment-key-json-pointer /customer_id \
  --debug-data-json-pointer /metadata/debug \
  --source-path ./requests --dest-path ./candidate-predictions --metadata-path ./candidate-metadata
```

The candidate's definition and packaged private dependencies take precedence over the logged root and private graph.
Normal definition overrides apply, including private-child configuration. Shared dependencies keep the exact
name/version declared by the candidate; slot dependencies retain historical assignment. Prepared logged dependency
selections are preferred when available, including an older model retained in the exported period. Otherwise the
runtime uses the environment effective at request time. Feature histories still select logged ID, equivalent cutoff,
then request time minus `assumed_delay`. The original recorded identity tree remains attached to the request.
Slot choices are independent: introducing a new dependency slot does not reassign existing logged slots. New or
unavailable variants use the assignment key; a slot with only one available variant needs no key.

If the candidate introduces dependencies absent from the original root, include its JAR when exporting:

```sh
hv exp history export --root-slot search --from 2000-01-07 --through 2000-01-08 \
  --algorithm-jar candidate.jar --algorithm-name ranker \
  --algorithm-override candidate-overrides.json --output ./ems-history.json
```

Repeat `--algorithm-jar` for multiple candidate versions of that root. Export discovers the union of their dependencies;
it does not replace the recorded roots in the export or execute candidate code. Shared candidates need retained
artifacts for the requested history. Explicit local/unregistered dependencies can be supplied by a composition as
described below; history export does not manufacture those artifacts or infer their availability.

`candidate_selection` identifies the prepared candidate composition and `recorded_selection` preserves the original
selection. A deliberate root/private replacement does not count as estimation. `selection_estimated` and the
`historical_prediction` metadata counters describe uncertainty in the historical dependencies. Candidate results are
counterfactual predictions, not evidence of offline/online parity. Without candidate algorithm options, the command
retains serving replay behavior and its `replayed_selection`/`serving_selection_replay` outputs.

`hv algorithm train` and `hv algorithm backtest` accept the same history, timestamp, assignment-key and debug-pointer
options for scoring. Each iteration supplies its newly prepared root parameters. Training feature preparation retains
the existing contracts: parameter-store histories for shared feature encoding, or a fixed composition. EMS history
does not enable slot-dependent encoding/audit. Both pipeline and standalone candidate performance tests
(`hv algorithm performance-test` with `--algorithm-jar`, `--algorithm-name` and the history options above) pin the final
configuration period and the newest retained feature-state revision in the bounded export, rebuilding its snapshot/patch
chain once. They use the usual realtime workload and do not select a model or feature state by each benchmark row's timestamp.
History without an explicit candidate remains a prediction/replay input, not a performance benchmark.
Performance tests require `--assignment-key-json-pointer` to assign requests within that pinned environment.
The same source and candidate parameters are staged in SageMaker manifests, so remote scoring follows local selection.

### Backtest an unregistered feature state

Supply its JAR in a composition and point `parameter_store` at a conventional local directory or S3 prefix.
Discovery supplies history for incremental shared states declaring `parameter_updates.patch_interval`.
Ordinary models and snapshot-only dependencies still use an explicit `parameter.uri` binding.
Neither the JAR nor its parameters need registration in EMS. For example:

```json
{
  "root": "ranker@2.0.0",
  "parameter_store": "file:///home/me/experiment/parameters/",
  "algorithms": {
    "ranker@2.0.0": {
      "jar_uri": "file:///home/me/experiment/ranker.jar",
      "parameter": {"uri": "file:///home/me/experiment/ranker-parameters.zip"}
    },
    "availability@1.0.0": {"jar_uri": "file:///home/me/experiment/availability.jar"}
  },
  "slot_bindings": {}
}
```

The parameter directory uses the same layout as the S3 publication store:

```text
parameters/availability/1.0.0/
  training_cutoff_time_20000922T000000Z-run1/
    training_cutoff_time_20000922T000000Z-run1-snapshot.zip
  training_cutoff_time_20000922T001500Z-run2/
    training_cutoff_time_20000922T001500Z-run2-patch.zip
```

```sh
hv algorithm predict --composition candidate.json \
  --source-path ./requests --dest-path ./predictions --metadata-path ./metadata
```

Replace the store URI with `s3://example-bucket/experiment/parameters/` to use S3. The CLI's `--parameter-store`
overrides the document; the document overrides `parameter_store` in Hotvect config. Preparation lists each selected
feature algorithm/version once and reads archive metadata. Discovery fills missing parameter bindings; it never replaces
an explicit `parameter.uri`. A fixed composition uses the directory's retained history for those unbound states;
choose a directory containing the period you want to test. Python records the discovered revisions in the prepared
composition. Java constructs the shared history once, with no filesystem or S3 work per request. Request timestamps
come from the decoder's `occurredAt` for a fixed composition.

For these explicit candidate histories, selection uses `occurredAt - assumed_delay` (default `PT5M`). An old logged
parameter ID or equivalent cutoff cannot override the candidate's time selection. Repeated productions of the same
logical state are alternatives: one transition is applied, with deterministic parameter-ID ordering. Duplicate IDs
in an inventory are rejected. Same algorithm/version/cutoff means logically equivalent feature state.

To replace only the named shared dependencies in a historical environment, combine the composition with the existing
candidate and history options:

```sh
hv algorithm predict --algorithm-jar candidate.jar --algorithm-name ranker \
  --parameter-path candidate-parameters.zip --composition candidate.json \
  --ems-slot search --ems-history ./ems-history.json \
  --request-time-json-pointer /occurred_at --assignment-key-json-pointer /customer_id \
  --debug-data-json-pointer /metadata/debug \
  --source-path ./requests --dest-path ./predictions --metadata-path ./metadata
```

Here the explicit root comes from the algorithm flags. The composition's other algorithm entries replace those shared
dependencies; leave `slot_bindings` empty so the export supplies historical assignments. Untouched dependencies retain
their usual logged-ID selection. Candidate feature histories are bounded by the exported period, allowing for each
definition's assumed delay and bootstrap snapshot. Original recorded identities remain in prediction diagnostics.
Incremental candidate dependencies require a file/S3 `parameter_store` directory here: leave their `parameter.uri`
unset so preparation can discover the snapshot and patches. An individual ZIP binding without a prepared history is
rejected before execution, even when a default store is configured. Ordinary models and snapshot-only dependencies
can still use explicit ZIP bindings.

Training and backtest pipelines use the composition for feature encoding and bind their newly trained root for scoring.
With EMS history, encoding still requires explicit bindings for its shared dependencies; slot-dependent encoding remains
unsupported. `--publish` is not supported with an explicit offline composition. Ordinary local training can publish
immutable artifacts into a `file://` parameter store; scheduled and SageMaker training publication requires S3.

SageMaker submission stages all selected local snapshot and patch archives, as well as JARs, and carries their frozen
revision metadata to the worker. Existing S3 artifact URIs remain references. Candidate training also retains its
composition for encoding; scoring uses the bounded historical environment. Default performance tests pin the latest
retained state and perform no per-request history selection.

### Job execution defaults

Explicit job/CLI settings take precedence. Otherwise, the first root algorithm supplies the execution defaults once
for the whole job; unset values use Hotvect's defaults. Later variants and periods do not override those choices or
have to agree with them. For history prediction, this is the first root by algorithm ID in the earliest period.
A candidate supplies its own root definition; a history performance test uses the final period's environment.
The worker records the provider as `execution_defaults_algorithm` in its metadata.

Changing the replay period can therefore change its default settings. For comparisons, use the same input period and
pin execution settings across runs. QA comparisons use the control's thread, batch and queue settings for every arm.

### Coverage gaps and input errors

| Observed row | Evaluation behavior |
| --- | --- |
| Recorded model/slot selection is prepared | Replay it, using the feature history's ID/cutoff/time policy |
| Selection missing or unprepared, usable timestamp and variants/key available | Use historical expected composition; mark `selection_estimated: true` and retain `recorded_selection` |
| No selection and no usable historical route | Skip and count `missing_selection` |
| Unprepared selection and no usable historical route | Skip and count `unprepared_selection` |
| Invalid JSON, malformed debug/selection data, invalid timestamp used for estimation, or another root slot | Fail the job |
| Selected decoder emits no examples | Count `decoder_filtered_record_count` |

`estimated_selection_record_count` is a subset of selected rows. It also counts feature-state time estimation when a
recorded state ID and its cutoff are unavailable. Reports may succeed with partial or zero coverage; inspect exact,
estimated, skipped and decoder-filtered counts alongside quality. Missing artifact bytes, invalid artifacts and read
errors fail visibly. A successful job makes no minimum-coverage claim.

## Dashboard summaries

Each slot-period `report.json` includes `summaries`: one entry per root algorithm name/version,
with `algorithm_name`, `algorithm_version`, and the existing `evaluate` metric object (including
`online` dimensions when available). Root parameter changes, dependency patches, hyperparameters
and variant assignments do not split these summaries. Algorithms shared by multiple variants
or experiments therefore have a combined population, not experiment-specific estimates.

The worker computes each summary from the underlying predictions; it does not average composition
AUCs or confidence intervals. Composition prediction files are stored together per algorithm,
without copying the predictions again. A single populated composition reuses its evaluation.
The existing `selections` details and whole-slot `coverage` remain in the report. No rows means
no algorithm summary; undefined metrics remain absent or null, never zero-filled.

Consumers discover reports by slot and `evaluation_cutoff_time`, not parameter registration day.
Each cutoff remains a separate point, including intraday periods. The target's request window and
lag define the population. A UI may display these metrics and coverage; it must not average AUCs
across periods or introduce pass/fail thresholds. Tick readiness, recovery and scheduling are unchanged.

## Run and inspect

Run evaluation from its own serialized timer or an Airflow Python task:

```sh
hv --config-path /etc/hotvect/config.json schedule evaluation tick
hv --config-path /etc/hotvect/config.json schedule evaluation explain
hv --config-path /etc/hotvect/config.json schedule evaluation status --slot search
```

`tick` discovers the current UTC-aligned target for each slot and retains it while inputs or job capacity are missing.
Later ticks drain these pending periods and recover submitted attempts from earlier periods. Automatic work retries
only eligible SageMaker failures up to `schedule.max_attempts`. `--slot` limits dispatch and recovery to that slot;
other slots' running jobs still count toward capacity. A failed evaluation target makes the tick fail while it is the
current period. Like training, a tick drops a failed target once a later period supersedes it, after reporting it one
last time; use `backfill` to retry it. `explain` performs the same checks without
submitting or writing. `status` shows outstanding attempts and the latest completed report for each configured slot; it
does not poll SageMaker. Evaluation uses S3 and SageMaker only: it does not run training, create an EMS client or
register parameters.

To evaluate missed periods or retry failed work, use `backfill`. It selects every configured `evaluation_cutoff_time`
inside inclusive bounds, using each slot's `evaluation_interval`:

```sh
hv --config-path /etc/hotvect/config.json schedule evaluation backfill --slot search \
  --from 2000-01-05 --through 2000-01-07 --dry-run
hv --config-path /etc/hotvect/config.json schedule evaluation backfill --slot search \
  --from 2000-01-05 --through 2000-01-07
```

ISO dates mean midnight UTC; timestamps need a timezone. Bounds need not align with the cadence. Omit `--slot` to
select all configured slots. `--from` is required; omitted `--through` is fixed at invocation time. Backfill starts
with fresh in-memory state and submits each ready missing period once. It reuses completed reports, returns job names
and blocked periods, and neither reads nor writes tick snapshots. Missing inputs or capacity require another
invocation; ticks do not continue manual work. `max_running_jobs` limits submissions within that invocation.

Inspect returned jobs with `hv status sagemaker --job-name <name>` before repeating the command. Separate backfills
and automatic ticks do not discover each other's running jobs, so overlapping selections can duplicate work until a
report is published. Manual commands neither consume nor reset automatic retry budgets. `schedule evaluation status`
shows automatic recovery rows and published reports, including reports produced by manual jobs.
The Python API exposes `hotvect.schedule.evaluation.tick(config)`, `backfill(config, start=..., through=..., slot=...)`
and `status(config)`; inject `s3`, `sagemaker` and `clock` for local tests. API bounds are aware datetimes.

Automatic evaluation ticks append complete recovery snapshots beneath `<control_prefix>/evaluation/ticks/`, separate from training's
`<control_prefix>/training/ticks/`. Names use the tick's UTC start time and a random suffix, with conditional creation. Recovery
lists retained keys and downloads only the newest-started snapshot. Each slot/target time has one automatic row,
which drops out once the report is published:

```json
{
  "targets": [
    {
      "slot": "search",
      "evaluation_cutoff_time": "2000-01-08T00:00:00+00:00",
      "job_name": "hv-prod-se-search-20000108T000000-a1",
      "attempt_count": 1
    }
  ]
}
```

Pending periods have no `job_name`; `attempt_count` counts automatic attempts and starts at zero. Automatic job names
end in `-a1`, `-a2`, etc. Manual jobs use a random suffix and have no recovery row.

The worker publishes the report once at:

```text
<report_prefix>/slot=<slot>/evaluation_cutoff_time=<YYYYMMDDTHHMMSSZ>/report.json
```

The report contains the frozen target, SageMaker job name, history URI and export capture time, replay
coverage, and one `selections[]` entry per prepared or replayed composition. Each entry contains a `selection` object
with `rootSlot`, recursive `runtimeId`, and `assignments`, gives its prediction `record_count`, and has an `evaluation` object when any
examples were retained. The evaluation uses standard offline metrics plus an online dimension when every scored action
in that composition has the corresponding logged online rank and score. The test decoder must carry those logged values
into each available action's `additional_properties.online.<dimension>.rank` and `.score`; otherwise that online
dimension is absent. ROC AUC and PR AUC are omitted for a composition with only one reward class. Other undefined
metric values and confidence bounds are written as JSON `null`; finite point estimates remain available.

The `selection` object uses the same camelCase field names as request `__serving_selection` and prediction
`replayed_selection`, including nested algorithm identities. Dependency and slot names remain unchanged map keys.
Java writes this complete object into both coverage and prediction output; Python groups by it directly. Selections
with different variants or historical state versions remain separate even when they share a prepared runtime.

| Coverage field | Meaning |
| --- | --- |
| `input_record_count` | Request rows read from all committed partitions in the window |
| `selected_record_count` | Rows routed to a prepared composition, including estimates |
| `estimated_selection_record_count` | Selected rows that required historical estimation |
| `skipped_record_count`, `skip_reasons` | Rows with no selection (`missing_selection`) or one that is not prepared (`unprepared_selection`) |
| `decoder_filtered_record_count` | Selected rows for which the test decoder produced no examples |
| `retained_example_count` | Prediction examples produced after decoding; a decoder may produce multiple examples from one row |
| `selections[].record_count` | Prediction examples attributed to that exact prepared composition, including zero-count compositions |

A report can be complete with zero retained examples when none of its rows matched; read coverage before
interpreting quality. Evaluation publishes metrics, selections and coverage as data for consumers.
Scheduling uses job completion and report publication; it does not apply quality or coverage thresholds.
`hv schedule evaluation status` shows the latest report URI and coverage for each slot.
Slot reports have their own layout; per-parameter EMS views and model/backtest report readers continue
to use their existing result formats.

For example, once the first report exists, fetch it and check the population behind its metrics:

```sh
hv schedule evaluation status --slot search > slot-status.json
report_uri=$(jq -er '.latest_slot_reports.search.report_uri' slot-status.json)
aws s3 cp "$report_uri" ./slot-report.json
jq '{cutoff: .target.evaluation_cutoff_time,
     rows: .coverage.input_record_count, selected: .coverage.selected_record_count,
     estimated: .coverage.estimated_selection_record_count, skipped: .coverage.skip_reasons,
     examples: .coverage.retained_example_count,
     algorithms: [.summaries[] | {algorithm_name, algorithm_version}]}' slot-report.json
```

Before the first report, `latest_slot_reports.search` is `null`. Inspect the readiness output and recorded
attempts. If a completed report has many estimated selections, check whether the original requests carry
`__serving_selection` at the configured pointer and whether the export retains the recorded revisions.

S3 lifecycle rules own expiration. A seven-day rule on `evaluation/ticks/` is sufficient when timer outages stay below
seven days; each new snapshot carries outstanding attempts forward. Job files may expire after execution and recovery.
Keep evaluation reports and their referenced artifacts under separate retention rules: a retained report makes repeated
evaluation of the same target idempotent. Expiration of all recovery snapshots loses retry history. Hotvect does not
rewrite or delete snapshots, and no cleanup process or mutable head object is required.

After an outage, inspect `status`, restore access to retained job files and pinned inputs, and
run `backfill --slot ... --from ... --through ... --dry-run` for each missed range before invoking the same command
without `--dry-run`. The ordinary timer only discovers the current period. If recovery
history expired, reconcile retained reports and SageMaker job names before submitting missed
periods; do not manufacture success markers. Missing artifact bytes or unreadable committed inputs block
execution; missing retained identities appear in coverage. Set separate retention for requests, exported history files,
reports and their referenced model/state artifacts to cover the longest supported replay horizon.

For automatic work, a definitive job-creation rejection is recorded as `submission_error` and the target fails. Correct
the configuration or permissions, then invoke backfill for that period to authorize one new attempt. An uncertain submission is recovered
with the same recorded job name and attempt number. Manual submission errors include job names for inspection;
there is no tick recovery for those jobs.

The timer identity needs list/get/conditional-create below `<control_prefix>/evaluation/ticks/`, list/get on request, history and report
prefixes, and SageMaker create/describe permissions. The worker role needs read access to frozen inputs, history files,
algorithm and parameter artifacts, and domain JARs, plus write access to job metadata and the report prefix.

Evaluation-only configurations do not need `parameter_store`. The exported EMS history supplies
parameter revision locations; the worker still needs S3 read access to those artifacts.
`history_prefix` contains per-period `history.json` exports, not feature-state payloads or active-state snapshots.

## Slot-owned evaluator policy

Each slot declares `evaluation` using the same metric/project schema as an algorithm definition. An explicit `{}`
selects the standard metrics. `include_defaults: false`, disabled built-ins, and custom metrics have identical
semantics in training and slot replay. Every declaration in `evaluation.functions` must name a project in `evaluation.projects`;
the policy stays independent of the algorithms being compared.

The scheduler freezes project sources before submission and retains the complete target in the attempt record.
Recovery and retries reuse that evaluator policy and its project bindings. Per-composition and recomputed
algorithm summaries report `evaluation_policy.definition_sha256` and project provenance through the shared evaluator.
A stopped job is terminal; only explicitly retryable failed jobs consume another automatic attempt.
