---
title: Migrate v11 training and historical results to v12
description: Preserve daily partition selection, migrate EMS cutoffs, and read historical results alongside timestamped v12 runs
tags: [migration, training, cutoffs, ems, compatibility]
---

# Migrate v11 training and historical results to v12

V12 uses one aware UTC `training_cutoff_time` for a generation. Upgrade the algorithm definition, submitter and worker
together when moving an algorithm to v12. Continuing v11 algorithms keep their matched v11 runtime/image and daily
partition calculations; they only need a compatible registration writer for the new EMS contract.

## Preserve the selected data

Let the cutoff be `C = 2000-01-08T00:00:00Z`. Training and state inputs read `[C - lag - window, C - lag)`.
Held-out model tests read `[C, C + test_data_spec.window)` and require `lag: PT0S`.

| Definition | Selected daily partitions |
| --- | --- |
| V11: `training_lag_days: 1`, `number_of_training_days: 3`, test date January 8 | January 5, 6, 7 |
| V12: `lag: PT0S`, `window: P3D`, cutoff January 8 | January 5, 6, 7 |
| V11: `training_lag_days: 2`, `number_of_training_days: 3`, test date January 8 | January 4, 5, 6 |
| V12: `lag: P1D`, `window: P3D`, cutoff January 8 | January 4, 5, 6 |
| V12 held-out tests: `lag: PT0S`, `window: P2D`, cutoff January 8 | January 8, 9 |

Thus a legacy training or state-source lag of `L >= 1` days becomes `L - 1` days. Changing the held-out test duration
changes when a job can start, without moving C or the training window. A v11 lag of zero includes the cutoff day;
there is no equivalent nonnegative v12 training lag at the same cutoff.

Rename the v11 input field `s3_uri` to `uri` in algorithm definitions, dependency overrides and slot
`request_data_spec` declarations. V12 rejects the old field even when `uri` is also present. Keep the S3 prefix
as its value. If environments use different sources, use a map with the exact, case-sensitive key for each
`data_environment` you run. CLI commands with a default S3 base option use it only when the input omits `uri`.
Prediction destinations still use `prediction_spec.output_uri`.

The v12 training specification for the first two rows reads the following input.

```json
{
  "train_data_spec": {
    "data_prefix": "events",
    "uri": "s3://example-bucket/events/",
    "window": "P3D",
    "lag": "PT0S",
    "partition_duration": "P1D",
    "partition": "dt=%Y-%m-%d"
  }
}
```

It selects `dt=2000-01-05/`, `dt=2000-01-06/` and `dt=2000-01-07/`. A partition label starts its interval;
`dt=2000-01-07/` covers January 7 through midnight at the start of January 8. Scheduled file inputs use a
`_SUCCESS` marker in each selected partition, including empty partitions, unless the source declares
`readiness`. Windows and cutoffs must align to the source's partition grid.

Use `window`, `lag` and `partition_duration` in new specifications; remove legacy `number_of_days` and `lag_days`
when porting state sources. `prediction_spec` uses the same committed window fields and partition markers;
its window ends at cutoff minus lag, and preserves intraday cutoffs. Rename `generator_factory_classname` to `snapshot_generator_factory_classname` in v12
definitions and overrides. In `training_command`, replace `{{ last_test_time }}` with `{{ training_cutoff_time }}`;
undefined template variables now fail the train stage instead of rendering as empty strings. The
[definition reference](../../reference/algorithm-definition/index.md) and
[version compatibility reference](../../reference/version-compatibility/index.md) describe the generator and Python
package changes. A code-only private rule needs no synthetic source window; it is
[prepared with its consumer](../../guides/training-preparation/index.md#example-a-model-with-a-code-only-rule).

## Coordinate EMS and trainer versions

EMS 15.1.0 always stores `training_cutoff_time`. V12 writers supply the aware UTC cutoff explicitly.
Existing v10/v11 writers may omit it only for `YYYY-MM-DD-<8 lowercase hex characters>` parameter IDs.
Their date labels the training day, so EMS infers the **following midnight UTC**, matching the scheduler's
`last_test_time = training_date + 1 day`. For example, `2000-10-31-deadbeef` maps to
`2000-11-01T00:00:00Z`. Other IDs, including `last_test_date_…`, require an explicit cutoff.
Live registration never guesses from registration time. Latest selection for an exact algorithm/version orders by cutoff,
then the greatest parameter ID in bytewise lexical order. A late-finishing older generation cannot replace
a newer cutoff. `created_at` and `minCreatedAt` retain their registration-history meaning.

Algorithm name/version is immutable. Adopt v12 in a new algorithm version and keep existing trainers on their
matched runtime/images and daily calculations. No patched legacy image is required for supported legacy IDs.
Old POSTs retain their original response fields for strict older writers; reads expose the stored cutoff.
Existing IDs and artifact paths stay intact. Date-based inference is stable across retries on another day;
a supplied cutoff must match the saved identity.

V1_22 adds the column and backfills recognized training-date IDs to the following midnight UTC.
For historical IDs that cannot be parsed, it uses the exact existing `created_at` interpreted as UTC, without
rounding. That migration-only value is an ordering timestamp, not a verified training cutoff; live registration
still requires a recognized ID or an explicit cutoff. The migration enforces non-null storage and creates the
latest-selection index in one transaction, preserving existing IDs and paths. Audit retained rows to identify
where ordering uses registration time. Schedule the brief maintenance pause for parameter-table access.
**Recreate disposable PR schemas that ran superseded draft V1_22–V1_25 migrations; do not repair their checksums.**
Pause parameter registrations and drain in-flight EMS writes before migration. Switch all EMS traffic to the
updated server before resuming registrations; previous EMS servers cannot write the new non-null column.
Deploy EMS before v12 writers. Catalogue-aware readers must precede patch writers.

Historical result folders such as `last_test_date_2000-01-08` remain readable with their existing midnight-on-D
anchor. That result-reader compatibility does not add an EMS registration inference rule. EMS operators perform
the database upgrade steps separately from the training tick.

## Transfer scheduling ownership

Deploy reciprocal ownership filters before enabling the v12 timer: legacy training must exclude algorithms whose
JAR declares `hotvect_version` major 12 or later, and v12 training must exclude legacy algorithms. Drain already
submitted legacy jobs for algorithms being transferred. Preserve v11 image pins for algorithms staying on v11.

Before admitting or recovering a scheduled target, the tick checks the packaged framework version of every
private and shared dependency in its training graph. A missing version or a version below 12 blocks the target
before job submission or EMS parameter registration. Migrate the dependencies before enabling the parent.

V12 training reads top-level `training_container` from the algorithm definition, subject to explicit SageMaker job
overrides; it never falls back to the EMS image field. See the
[configuration precedence](../../guides/training-preparation/index.md#configuration).

Register new algorithms explicitly before `hv exp algorithm train`. Use `hv schedule training tick` for automatic
maintenance, `retry` for one latest-target attempt, and `backfill --from ... [--through ...]` for selected historical
occurrences. Manual commands do not read/write tick snapshots or alter automatic retry budgets. They still stage
worker source manifests and job outputs in S3. See
[manual recovery](../../guides/training-preparation/index.md#manual-recovery-and-historical-training).

## Read old and new results together

Keep historical folders in place. Discovery accepts these run directories beneath `<algorithm>@<version>/`:

```text
last_test_date_2000-01-08/result.json
last_train_date_2000-01-07-last_test_date_2000-01-08/result.json
training_cutoff_time_20000108T000000Z/result.json
training_cutoff_time_20000108T120000Z/result.json
```

Local listing, inventories, metrics and quality/performance reports accept both layouts. S3 discovery also accepts
date-suffixed v11 and timestamp-suffixed v12 jobs and downloads their original object keys. The result's
`test_data_time` preserves the exact anchor; derived `test_date` is for UTC-date filtering and daily aggregation.

`2000-01-08`, `2000-01-08T00:00:00Z` and `2000-01-08T01:00:00+01:00` compare as the same instant. Noon on January 8
remains distinct. Daily report grouping can combine observations from that date while retaining exact timestamps in
provenance and exports. [Daily QA](../../guides/hv-qa-release-validation/index.md#judge-existing-proof-directories)
requires midnight anchors and cannot use a noon result in their place.

`hv results download` uses a canonical `runs/` destination and a `meta/` symlink view. Choose a fresh destination if
old files already live directly in `meta/`; the downloader does not rename them. Skip-existing checks the selected S3
object, its modification time and requested archive contents. Local files without that provenance are downloaded
again. See the [download reference](../../reference/cli/index.md#42-results-download) for flags and layout.

Readable results do not qualify their parameter ZIPs for v12 generation reuse. Reuse inspects artifact metadata for
algorithm/version, kind and logical cutoffs. Renaming a folder, copying a cache or changing an ID cannot establish
that contract. Keep historical execution on its matched runtime, or generate a new v12 parameter artifact.

## Add historical slot evaluation separately

Slot replay uses `evaluation_cutoff_time = E` and the backward request window `[E - lag - window, E - lag)`.
It does not change a model's training cutoff. Training and evaluation have separate ticks and append-only recovery
snapshots under `training/ticks/` and `evaluation/ticks/`.

Before enabling evaluation, retain the complete `AlgorithmExecution.selection()` with requests, export the EMS
artifact lookup, and commit period-specific replay state. Existing variant-only logs cannot recover omitted recursive
runtime identities. Configure `request_data_spec.debug_data_json_pointer` for the existing debug payload location;
it does not require a projected dataset or infer missing identities. See the
[slot evaluation guide](../../guides/slot-evaluation/index.md) for request examples, preparation and report coverage.
