---
title: Version compatibility
description: Decide whether a Hotvect runner, algorithm JAR, parameters archive, and training image form a supported runtime combination
tags: [reference, versions, compatibility]
related_docs:
  - ../../concepts/jar-loading/index.md
  - ../../migrations/v9-to-v10/index.md
  - ../../guides/sagemaker-backtests/index.md
---

# Version compatibility

Hotvect does not have one central compatibility check for every runner/JAR/artifact combination. Use one release as a
unit when possible, and validate any mixed-version path on the exact command it must support.

## Keep the two version systems separate

- The **Hotvect version** identifies the framework modules, Python package, CLI, and runtime JARs.
- The **algorithm version** identifies an algorithm artifact and its release line.

An algorithm version such as `1.2.3` does not imply a Hotvect version. Read the algorithm build file or JAR contents
to determine which framework modules it was compiled and packaged with.

## Components in a run

| Component | Usually supplied by |
| --- | --- |
| `hv` (plus the `hv-ext` compatibility executable), pipeline orchestration | Installed `hotvect` Python package |
| Offline, serve, and demo JARs | Bundled with that Python package |
| `hotvect-api` and runner utilities | Runtime or application |
| `hotvect-core` and backend implementations | Algorithm JAR |
| Training runtime | Selected SageMaker image |
| Model/state files | Parameters ZIP |

`hotvect-python` is also the name of a Java module; it is distinct from the installable Python package named
`hotvect`.

## Conservative compatibility rules

1. Keep the installed Python package and its bundled runtime JARs on the same release.
2. Prefer an algorithm JAR built for the same Hotvect major as the runner or training image.
3. Package the algorithm-side modules the JAR directly uses; keep `hotvect-api` runtime-owned.
4. Treat the parameters ZIP layout as part of the algorithm/backend contract.
5. Do not infer support from a successful JAR load. Exercise the required predict, audit, train, or serve path.

A newer runner can sometimes execute an older algorithm JAR because algorithm implementation modules are packaged in
the JAR and the runtime APIs remain compatible. The reverse direction is more likely to fail because an older runtime
cannot provide newer API methods or classes. Neither direction is a blanket guarantee.

## Choose the validation by execution path

For an upgrade within v12, check the [12.2 to 12.9 migration](../../whats-new/v12-9/index.md) against the
features you use. Global serving with complete parameters can use the pre-catalogue EMS read contract.
Project-scoped slot reads require EMS project routes, incremental serving requires a revision catalogue,
and historical slot evaluation requires the history export endpoints. Updating a client does not add those
capabilities to its EMS server.

### Local CLI or offline task

Run the smallest command that crosses the boundary you care about:

```bash
hv --version
hv algorithm predict --algorithm-jar /path/to/algorithm.jar --algorithm-name <name> ...
```

For feature-only validation, use a bounded ordered audit. For training compatibility, a predict smoke test is not
enough; run a small local train or backtest through encode, train, and parameter packaging.

### Online integration

Validate the application runtime, algorithm JAR, and parameters ZIP together. The online loader isolates the
algorithm's `Namespaces` registry, but most classes still use parent-first loading. A parent-provided incompatible API
can therefore fail even when the algorithm class itself loads.

### SageMaker training or backtest

The multi-slot release remains on the v11 line with its existing Airflow training workflow.
Complete-parameter reuse and committed-input scheduling start on the v12 line, derived from v11.
Airflow may still provide the timer for `hv schedule training tick`.
Automatic tick discovery only admits algorithms whose JAR declares `hotvect_version` major 12 or later; ownership
uses that declared framework version, not `algorithm_version` or a training-image tag. A missing declaration is
treated as the legacy `0.0`, and a malformed version fails visibly. The tick reads the definitions EMS recorded from
the JAR at registration; an algorithm without recorded definitions stays with legacy training until
`hv exp algorithm backfill-definitions` records them.
Before handing an algorithm to the tick, deploy the reciprocal Airflow filter and drain already-submitted legacy jobs:
legacy Airflow training must exclude v12 algorithms (the filter applies to scheduled and ad-hoc training, not to
evaluation-only DAGs).
v12 algorithms still need committed-input scheduling definitions and compatible workers; a version bump alone
does not enable scheduling.

The training image supplies the Hotvect runtime; the algorithm JAR is uploaded separately. Confirm the submitted
`AlgorithmSpecification.TrainingImage`, then inspect the job's effective algorithm definition and logs. Updating a
local CLI does not change an already selected training image.

Store-backed ordinary `train`/`backtest`, `hv exp algorithm train` and scheduled jobs require training images with
worker support for `execution_plan`, native `schedule_target` invocations, UTC logical cutoffs and committed-input
definitions. Current scheduled submissions also use the shared offline-source manifest, so select an image built
from 12.2.0 or a compatible later build; v11 images do not implement this worker protocol. The scheduler does not
infer these capabilities from an image tag or digest, so confirm compatibility separately.

The v12 SageMaker submitter and worker use `training_cutoff_time` with a full UTC timestamp in `pipeline.json`.
Keep existing v11 jobs on their matched v11 submitter and image. Backtesting a legacy daily definition through v12
requires a compatible v12 image and the generator-field migration below; its legacy data fields retain their daily
partition-selection rules. Historical result directories remain readable without renaming. Do not remove an execution plan or truncate a cutoff to force
a v12 submission onto an older image.

## Snapshot generator field in v12

V12 generation definitions use `snapshot_generator_factory_classname`. The offline reader rejects the former
`generator_factory_classname` with a migration error, including when both names are present. Rename the field in algorithm definitions embedded
in JARs and in algorithm-definition overrides, then publish a new algorithm version for v12 generation. Existing v11 jobs keep
their original definitions and matched v11 runtime/image.

The new field names the factory for both `generate-snapshot` and the legacy `generate-state` command. The deprecated
`StateGeneratorFactory` interface remains supported under the new field. The public Java accessor
`AlgorithmDefinition.generateStateFactoryName()` keeps its existing name.

Historical result metadata can still contain `generator_factory_classname`; reporting does not execute its generator.
Online serving also ignores that unused generation field in retained packages and loads their existing parameter bytes.
Existing artifact IDs and paths remain unchanged. V12 offline execution and generation require the field migration.

## Python SageMaker imports in v12

SageMaker integration lives in the `hotvect.sagemaker` package. Update Python imports when upgrading to v12:

| Previous module | V12 module |
| --- | --- |
| `hotvect.sagemaker` | `hotvect.sagemaker.execution` |
| `hotvect.sagemaker_config` | `hotvect.sagemaker.config` |
| `hotvect.sagemaker_contracts` | `hotvect.sagemaker.contracts` |
| `hotvect.sagemaker_job_name` | `hotvect.sagemaker.job_name` |
| `hotvect.sagemaker_tasks` | `hotvect.sagemaker.tasks` |
| `hotvect.sagemaker_exp` | `hotvect.sagemaker.scripts` |
| `hotvect.status` | `hotvect.sagemaker.status` |
| `hotvect.parallel_oneshot` | `hotvect.sagemaker.parallel_oneshot` |

V12's submission helpers live in `hotvect.sagemaker.submission`; the generic `generate_runid` helper lives in
`hotvect.utils`. Import executors and the pipeline rebuilder from `hotvect.sagemaker.execution` explicitly.
The package initializer does not re-export them, and the old flat modules are not retained.

Existing jobs keep their package layout inside their pinned training image. Local callers and custom scripts that
install v12 must use the new imports. Configuration fields, SageMaker hyperparameters and artifact formats are
unchanged by this package move.

Offline task contracts and source transport live in `hotvect.offline.task`,
`hotvect.offline.source_manifest`, and `hotvect.offline.source_files`.

## EMS migration prerequisite and historical results

EMS 15.1.0 accepts existing v10/v11 writers without a cutoff only for
`YYYY-MM-DD-<8 lowercase hex characters>` IDs and infers the following midnight UTC. Other IDs require an
explicit cutoff. It always stores a cutoff and selects latest by it, then bytewise parameter ID.
Legacy POSTs retain their original response fields. Keep submitters and worker images matched; supported
legacy writers need no patched image. V12 writers supply an explicit cutoff under a new immutable algorithm version.

V1_22 backfills recognized training-date IDs to the following midnight UTC. Other historical rows use their exact
existing `created_at` interpreted as UTC, without rounding; that migration-only ordering timestamp is not a
verified training cutoff. Live registration still requires a recognized ID or an explicit cutoff. Non-null
storage and the selection index are established in the same transaction. Audit retained rows to identify which
use registration-time ordering, schedule the brief maintenance pause, and recreate disposable PR schemas that
ran superseded draft migrations.
Follow the [v11 to v12 migration guide](../../migrations/v11-to-v12/index.md) for rollout and partition examples.
Existing EMS 14.4 GET-response compatibility requirements still apply independently of this cutoff change.

Historical `last_test_date_D` result anchors mean midnight UTC on D. Readers also accept prefixed historical
folders and timestamped `training_cutoff_time_...` folders. Discovery, download selection, and latest-section
assembly distinguish exact UTC anchors, including multiple cutoffs in one day. Date filters and daily report
aggregation use the derived UTC date. Exports retain `test_data_time`, and report provenance lists exact UTC anchors.
Equivalent offset timestamps identify the same instant. Daily QA accepts
historical dates and timestamped midnight results; intraday saved results cannot substitute for daily anchors.
Historical IDs and artifact paths remain unchanged. Result readability does not make a parameter ZIP reusable:
v12 generation reuse still requires matching artifact metadata. Porting v11 `training_lag_days = L >= 1`
requires a source lag of `L - 1` days. A v11 lag of zero has no equivalent nonnegative v12 source lag, and daily
partitions cannot represent intraday boundaries. Resolve those definitions before switching their runtime.
EMS rejects omitted cutoffs for unknown IDs and does not inspect historical ZIP metadata.

`hv results download` uses a destination with its canonical `runs/` layout and a symlink `meta/` view. Use a
separate destination when historical results are already materialized directly in `meta/`; the downloader does
not migrate or rename those files. Skip-existing requires provenance for the selected S3 object and modification
time and requested archive contents. Local files without that provenance are downloaded again.

## Common failure signals

| Failure | Likely boundary |
| --- | --- |
| `UnsupportedClassVersionError` | Java runtime older than the compiled classes |
| `ClassNotFoundException` | Missing algorithm-side module or older runtime API |
| `NoSuchMethodError` | Binary API mismatch between parent runtime and algorithm classes |
| Missing model/state entry | Parameters ZIP layout does not match the loaded factory |
| Encoder output or metadata path error | Artifact contract changed between releases |

## v9 and v10

Hotvect v10 requires Java 21 and changed metadata and encoding output layouts. It also contains narrow compatibility
paths for some v9 APIs, but those do not establish general v9-on-v10 support. Follow the
[v9 to v10 migration guide](../../migrations/v9-to-v10/index.md) and validate the exact operation instead of
depending on an informal version matrix.
