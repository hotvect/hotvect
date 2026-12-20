---
title: Schedule training from committed inputs
description: Schedule SageMaker training and Spark state generation from committed partitions and reuse published dependencies
---

# Schedule training from committed inputs

`hv schedule training tick` performs one training reconciliation pass and exits. Run it from one serialized timer every few
minutes, using either the CLI or the Python API.

Serving-slot evaluation has its own `hv schedule evaluation tick` and recovery record. See
[Evaluate serving slots](../slot-evaluation/index.md) for replay inputs and reports.

```sh
hv schedule training tick
hv --config-path /etc/hotvect/config.json schedule training tick
```

Without `--config-path`, Hotvect reads its normal JSON config at `~/.hotvect/config.json`. An explicit path replaces that
path; configurations are not layered.

## Invoke directly from Python

The CLI is a thin wrapper around `hotvect.schedule.training`. An Airflow Python task or another host can run the same pass
in-process, without spawning `hv`:

```python
from hotvect.schedule import ScheduleConfig, training


def schedule_training():
    config = ScheduleConfig.read("/etc/hotvect/config.json")
    return training.tick(config)
```

Read the config and run the tick inside the task, not during DAG parsing, and serialize tasks that share a
`control_prefix` (for example, with a one-slot Airflow pool). A tick returns without waiting for training to finish;
later ticks recover its progress.

- `ScheduleConfig.read()` uses the normal config; `ScheduleConfig.read(path)` reads that file without changing the
  process-wide selection. `ScheduleConfig.from_dict(config)` accepts an already-loaded shared config object.
- `training.tick(config)` returns the dictionary the CLI prints (`status: reconciled` and `targets`). It creates the AWS and EMS
  clients it needs, or uses caller-owned ones passed as the `s3`, `sagemaker` and `ems` keyword arguments.
- Reconciliation failures raise, as an `ExceptionGroup` when aggregated, after known effects are saved for recovery.
  Let them fail the task.
- `training.tick(config, dry_run=True)` is `hv schedule training explain`: it returns `targets`, `actions` and `errors` without
  writes, so callers must inspect `errors`. `training.status(config, algorithm=None)` is the read-only recorded view and
  initializes only S3.

## Inspect scheduling

Neither command submits jobs or writes the recorded state:

```sh
hv schedule training status
hv schedule training status --algorithm popularity-state
hv schedule training status --algorithm popularity-state@1.2.0
hv schedule training explain
```

`status` shows the attempts carried in the recorded state: their algorithm targets, logical times, job names and
definitive submission errors. The optional exact-name or name/version filter selects targets for that algorithm; it does
not inspect dependency definitions. It reads only S3, so it does not call EMS or SageMaker, inspect artifacts or run
discovery, and it can run concurrently with the timer. Without a record the view is empty (`tick_uri` is null), and an
invalid record is an error. Tick recalculates live job status, blockers and input readiness. Use
`hv status sagemaker --job-name NAME` for a SageMaker job. For an attempt marked `"backend": "databricks"`,
use the run ID in `<control_prefix>/jobs/<job-name>/databricks-run.json` to inspect the Databricks run.

`explain` is a read-only tick with the same live discovery, job recovery, retry policy, parameter checks and
job-configuration preparation. Its JSON contains `targets` with current outcomes and blocker reasons, proposed
`actions` and `errors`. A `submit` action names its target, the algorithms it would produce together and its attempt
count (`Planned` means work would be submitted, not that a job exists); a `register` action names the algorithm and
parameter ID. Spark state submissions include `"backend": "databricks"`. A `publish` action means a finished
Spark run has generated state for the tick to package.

It never submits a SageMaker job, registers an EMS parameter or writes the record, and it needs the same read access
as a tick, including EMS, S3 and SageMaker. Errors produce exit code 1; ordinary waiting for data or parameters
produces exit code 0. The output is an observation, not a reservation: the plan can change before the next tick, and
no job names or parameter IDs are reserved.

## Initial setup and ad-hoc training

The timer maintains `ACTIVE` algorithms. Register the root and each shared provider independently in EMS before
initial training. `hv exp algorithm create` records, from the registered JAR, the algorithm's own definition and those
of the private dependencies it reaches; shared and slot dependencies and other algorithms in the JAR are not part of it.
Discovery and preparation read them from EMS instead of downloading JARs; workers still receive the JAR URI.
Registration and backfill apply the worker's checks for committed definitions to the root and each private dependency
before writing to EMS. Backfill reports invalid JARs under `unreadable` and continues with the next registration.
The timer leaves an algorithm without recorded definitions to legacy training, and ad-hoc training rejects it.
For records whose definitions are missing or differ from their JAR, run
`hv exp algorithm backfill-definitions --dry-run --reason ...`, review the listed v12 algorithms, then run it without
`--dry-run`. Then run:

```sh
hv --config-path config.json exp algorithm train \
  --algorithm-name example-ranker --algorithm-version 4.1.0

hv status sagemaker --job-name JOB_NAME
```

Register the algorithm explicitly as `NEW` first; `train` does not create or activate it. Without
`--training-cutoff-time`, the command selects the latest eligible cutoff with committed inputs and available shared
parameters. Supply an ISO date or aware timestamp to use an exact cutoff. It prints the cutoff, submits one
SageMaker job and returns its name (`status: Submitted`). There is no automatic compute retry. The worker reuses
compatible parameters and trains missing private children with the root; its outputs are registered after the required
training/evaluation succeeds. If every output is already published, it is verified and registered without starting a
job (`status: Ready`).

The package runs at one logical cutoff, while each algorithm keeps its own data window and input lag. Inputs must be
ready and all production must fit one provider and execution profile. Shared dependencies must be `ACTIVE` with
suitable published parameters, even when registered with the root's JAR URI; train and activate a new shared
dependency first with its own `hv exp algorithm train`. The command reads the `schedule` settings, the
top-level `parameter_store` and `experiment_management.worker_token_secret_id` (see the
[config reference](../../reference/config/index.md#experiment_management-optional)); it does not scan active
algorithms or read or write scheduler recovery state. Inspect completion with the SageMaker job name or
`hv exp algorithm parameter list --algorithm-name NAME --algorithm-version VERSION`.
An `exp --url` override applies to both algorithm lookup and worker registration. The configured worker token secret
must authenticate to that selected EMS endpoint.

Activate the registered root and shared providers through EMS after validation; the timer then maintains them
independently. Ordinary `hv algorithm train` never registers parameters in EMS. Training an already-active algorithm
can change serving when EMS selects the newly registered parameter, so use the configured development EMS and S3
destinations for tests. These commands do not assign slots or create experiments.

## Configuration

Select training images built from 12.2.0 or a compatible later build; see
[Version compatibility](../../reference/version-compatibility/index.md). Hotvect does not infer worker capabilities from
an image tag or digest.

Native SageMaker jobs use `hotvect_offline_source_manifest_s3_uri`, the same source contract as prediction and
ad-hoc training. Before submission, the adapter writes one immutable manifest beneath the job prefix containing the
root's existing S3 JAR URI, effective definition, and domain-model JAR URIs. Repeating preparation for the same attempt
requires the same source. JARs already on S3 are referenced directly. `explain` skips this metadata write and remains
read-only. Existing worker invocations using `s3_uri_algorithm_jar` remain supported with a deprecation warning.


Set the shared `parameter_store` and add a `schedule` object to the same Hotvect config used for AWS and EMS:

```json
{
  "parameter_store": "s3://example-dev/hotvect/parameters",
  "aws": {
    "profile": "training",
    "region": "eu-central-1"
  },
  "experiment_management": {
    "url": "https://ems.example"
  },
  "schedule": {
    "data_environment": "test",
    "control_prefix": "s3://example-dev/hotvect/schedule",
    "job_name_prefix": "hv-dev",
    "max_attempts": 2,
    "sagemaker_training_job_definition": {
      "RoleArn": "arn:aws:iam::123456789012:role/hotvect-training",
      "EnableManagedSpotTraining": true,
      "ResourceConfig": {
        "InstanceType": "ml.m5.12xlarge",
        "InstanceCount": 1,
        "VolumeSizeInGB": 100
      },
      "StoppingCondition": {
        "MaxRuntimeInSeconds": 21000
      }
    }
  }
}
```

The [config reference](../../reference/config/index.md#schedule) lists every `schedule` key. Semantics that matter
operationally:

- `data_environment` selects the matching key from each definition's `uri` map. It does not select an AWS account
  or EMS environment.
- `control_prefix` owns the recovery record and, below `<control_prefix>/jobs`, SageMaker job output.
- Top-level `parameter_store` is the immutable final parameter destination shared with ordinary `train` and `backtest`,
  separate from control state and package caches. Scheduled workers publish assigned outputs; ordinary commands
  discover parameters there but write new final artifacts only with `--publish`.
- `max_attempts` counts automatic attempts for the same production. Manual commands submit once and do not change
  the automatic counter. Accounting is best-effort when ticks overlap or die before saving.
- Optional `max_running_jobs` caps unfinished jobs separately in training and evaluation, including jobs submitted in
  the same pass. Without it, only SageMaker quotas limit submission. At the cap, pending work waits for later ticks;
  each workstream admits its oldest pending targets first. Size the two independent caps against their shared
  SageMaker quota, and serialize invocations within each workstream. A submission error fails the tick visibly;
  uncertain submissions recover with the same recorded job name and attempt number.
- Optional `domain_model_jar_s3_uris` lists common domain-contract JARs for independently loaded algorithms, for example
  `["s3://example-dev/contracts/domain-1.0.0.jar"]`. Use versioned, immutable URIs; workers download them. They
  are host-provided contracts, not copies of algorithm implementations. Omit the setting when only Hotvect's built-in
  contracts are used.
- `sagemaker_training_job_definition` supplies schedule-wide settings that override the algorithm's definition:
  nested objects merge recursively, and scalars and lists replace the corresponding algorithm values. This includes
  instance type, `RoleArn`, Spot selection, environment variables, metrics, encryption and stopping conditions. Training supports
  one instance; `InstanceCount` must remain 1. SageMaker's `StoppingCondition` is the only execution timeout.
- `EnableManagedSpotTraining` comes from the merged definition. For example, a schedule setting of `false` with an
  algorithm setting of `true` uses on-demand instances, regardless of instance family. If omitted from all layers, SageMaker
  uses its on-demand default. For Spot jobs, an omitted `MaxWaitTimeInSeconds` defaults to twice `MaxRuntimeInSeconds`;
  an explicit wait time is preserved.

Hotvect supplies the following execution values. Attempts to replace them fail explicitly instead of being silently
overwritten. Known reserved fields are checked when reading config and preparing algorithm settings; generated channel
names are checked when the input mounts are known, before staging the source manifest or submitting the job.

| Field | Hotvect supplies |
| --- | --- |
| `TrainingJobName` | The unique attempt name used for submission and recovery. |
| Selected `HyperParameters` keys | `hotvect_offline_source_manifest_s3_uri`, `schedule_target`, `produce`, `parameter_store`, `data_environment`, `initial_training`, `training_root`, and the `s3_uri_result_file`, `s3_uri_metadata`, `s3_uri_python_log_file` locations. Shared dependencies add `shared_algorithm_jar_s3_uris`; initial training also supplies `ems_uri` and `ems_token_secret_id`. Other configured hyperparameters are preserved. |
| Generated `InputDataConfig` channels | The committed data mounts and the parameter-store mount. Additional configured channels are preserved; reusing a generated channel name is rejected. |
| `AlgorithmSpecification.TrainingInputMode` | `FastFile`, matching Hotvect's generated input mounts. |
| `Environment.SAGEMAKER_TAR_INCLUDE_METADATA` and `Environment.SAGEMAKER_TAR_INCLUDE_OUTPUT` | `False`, for Hotvect's worker output packaging. Other environment variables are preserved. |

Hotvect also supplies the reserved `application`/`component` tags. `OutputDataConfig.S3OutputPath` defaults to the attempt's
`<control_prefix>/jobs/<job-name>/sagemaker` prefix, and a configured archive destination takes precedence. This archive
destination is separate from the generated `result.json` path used for recovery and the final `parameter_store`.

For operational changes, put `algorithm@version-specifier` entries in `schedule.sagemaker_training_job_overrides` in the
same shared Hotvect config file. These override the algorithm's SageMaker settings without changing its packaged
definition. For example, this fragment switches one algorithm to another GPU instance and extends its runtime:

```json
{
  "schedule": {
    "sagemaker_training_job_overrides": {
      "my-algorithm@>=9.3.0,<10.0.0": {
        "ResourceConfig": {"InstanceType": "ml.g7.12xlarge", "VolumeSizeInGB": 200},
        "EnableManagedSpotTraining": false,
        "StoppingCondition": {"MaxRuntimeInSeconds": 86400}
      }
    }
  }
}
```

Selectors use an exact algorithm name and standard PEP 440 version specifiers. The example includes 9.3.0 and excludes
10.0.0. Use `my-algorithm@==9.3.4` for one version or `my-algorithm@==9.3.*` for the 9.3 series.
Prereleases match only when the specifier explicitly admits prereleases. At most one entry may match an algorithm/version;
multiple matches fail with the conflicting selectors, including when an exact-version entry overlaps a range.

The precedence is algorithm settings, then schedule-wide config settings, then the matching config override.
Nested objects merge at each step; lists replace. The Hotvect-owned execution values above cannot be replaced by any layer.
Tick, explain and initial training use the same configuration rules. Each invocation reads the file; an update affects
new submissions and retries, while an already-submitted job retains its SageMaker configuration. Remove the entry to
restore the settings obtained by merging the algorithm and schedule-wide config. Resource changes do not change the
training cutoff or force a completed target to retrain. Slot evaluation has its own per-slot job settings in this file.

To allow ordered instance choices, use the existing `HotvectSubmissionOptions.PreferredInstanceTypes` inside any of
these job-definition layers. For example, a matching override can contain:

```json
{
  "HotvectSubmissionOptions": {
    "PreferredInstanceTypes": ["ml.g6.12xlarge", "ml.g7.12xlarge"]
  }
}
```

A higher-priority preference list replaces an inherited `ResourceConfig.InstanceType` or preference list. A
higher-priority scalar `ResourceConfig.InstanceType` replaces an inherited preference list. When both appear in the
same layer, the scalar must equal the list's first entry. Other resource fields still merge normally.

Hotvect tries the first type and advances only when `CreateTrainingJob` rejects it with `ResourceLimitExceeded`.
All choices use the same job name and count as one scheduler attempt. Hotvect removes `HotvectSubmissionOptions`
before calling AWS. Network uncertainty, other API errors, and failures of an already-created job do not advance
the list; normal tick recovery and retry rules handle those cases.

Use `StoppingCondition.MaxRuntimeInSeconds` for execution time, `MaxPendingTimeInSeconds` for waiting for capacity,
and `MaxWaitTimeInSeconds` for the total Spot wait plus runtime. These native SageMaker limits do not require an
Airflow task to wait for the training job.

The algorithm declares its image in top-level `training_container`. Native
`sagemaker_training_job_definition.AlgorithmSpecification.TrainingImage` and shared-config job settings can override
it using the same precedence. A missing image is an error; v12 never uses the EMS registration's image field.
References pass through unchanged, including tags and digests;
Hotvect does not rewrite registries, restrict regions or look up images. Configure an image URI accepted by SageMaker
in the selected region. The training role needs permission to pull the selected image. `RoleArn` can come from any
job-definition layer; it need not be repeated in shared config when the algorithm already supplies it.

## Declare input readiness and output cadence

Generation policy belongs to the algorithm definition, not the schedule config. The
[algorithm definition reference](../../reference/algorithm-definition/index.md#scheduled-snapshots-and-patches) lists the fields:

```json
{
  "algorithm_name": "absolute-popularity-state",
  "algorithm_version": "3.0.0",
  "snapshot_generator_factory_classname": "example.PopularityGeneratorFactory",
  "source_data": {
    "events": {
      "data_prefix": "popularity-events", "window": "P4D", "lag": "PT5M", "partition_duration": "PT5M",
      "uri": {"test": "s3://example-dev/inputs/popularity/"}
    }
  },
  "parameter_updates": {"snapshot_interval": "P1D"}
}
```

- By default each expected file partition directory needs `_SUCCESS`, including intentionally empty ones.
- A source can instead declare a `readiness` object. Tick passes it unchanged, with the expected partition labels, to
  the configured [`input_readiness` provider](../../reference/config/index.md#input_readiness-optional). A partition
  that is not ready waits until the next tick; provider failures surface as errors. Workers read these partitions
  without `_SUCCESS`. The selected directories must still exist when the worker reads them.
- Partitions are UTC and a label starts its half-open interval: the five-minute partition `10:00` covers
  `[10:00, 10:05)`. A patch covering `[10:00, 10:15)` reads labels `10:00`, `10:05` and `10:10`.
  Each directory becomes eligible after its interval closes and the configured readiness check succeeds.
- The default layout follows `partition_duration`: `dt=%Y-%m-%d` for whole days, with `/hour=%H`, `/minute=%M` or
  `/second=%S` appended for hours, minutes or seconds. Set `partition` for another `strftime` layout. Local runs read
  `<data-base-dir>/<data_prefix>/<partition>` (the state-source directory for state generators).

For table-backed state, point the source at its catalog identifier, for example
`table:catalog.prod.offers`. Hotvect uses this opaque URI scheme for a Spark table or view.
Use a fully qualified name for scheduled jobs. Percent-encode SQL quoting and special characters once, for
example `table:%60shop-data%60.prod.offers` for `` `shop-data`.prod.offers ``.
Tick checks the source's `readiness` with the configured provider. The Spark generator receives
the identifier and the selected UTC intervals. The algorithm selects the rows that belong to each interval,
including any mapping between a logical interval and the producer's columns. A table source needs no mount.

For example, suppose a producer commits five-minute event partitions to its publication registry.
Declare `"readiness": {"stream": "example_events"}` on that input, and install the provider that understands
`stream` on the tick host. At 10:15 UTC a zero-lag 15-minute window needs the 10:00, 10:05 and 10:10 labels.
If the provider returns just 10:00 and 10:10, the generation waits. The next pass queries the provider again.
A timeout or malformed provider response that raises an exception surfaces as an error in the tick. Configure
each input separately so a marker-based input in the same definition can keep its own commit signal.

The registry confirms **when** the input is complete. The generator still needs the same rows if a cutoff is
rebuilt later. For mutable tables, use an immutable publication or arrange for the algorithm to read the
producer's retained revision. The request records the table identifier and partition starts.

Training and held-out model tests use separate windows around one aware UTC
`training_cutoff_time = C`:

| Definition | Half-open interval |
| --- | --- |
| `train_data_spec` or generated-state `source_data`, lag L and window W | `[C - L - W, C - L)` |
| `test_data_spec`, window T | `[C, C + T)` |

`test_data_spec.window` specifies the test duration. Its `lag` must be `PT0S`.
At C = January 8 midnight UTC, a zero-lag one-day training window reads January 7;
a two-day test window reads January 8 and 9. Evaluation requires all those test
partitions to be committed. Increasing the test duration delays readiness without
moving C or changing training inputs. The same rules apply to ordinary training,
scheduling, initial training and backtests. State sources remain backward even if
one is named `test`.

Windows must contain whole partitions on each source's actual time grid. A daily
partition layout cannot represent an intraday endpoint. All command templates,
worker plans, generation metadata and EMS registration preserve the full UTC timestamp.
`training_cutoff_time` is the Python/JSON/EMS name, `--training-cutoff-time` is the CLI flag, and Java generation
requests use `trainingCutoffTime`. Results retain the field `test_data_time` for their generation cutoff;
`test_date` in inventories is its UTC date for filtering and daily reports. A child's result uses that child's cutoff.

When porting a v11 daily definition, `last_test_date_D` maps to C at midnight on D.
For legacy `training_lag_days = L >= 1` or state-source `lag_days = L >= 1`, the equivalent source lag is `L - 1` days.
Legacy zero lag includes the cutoff day, so it cannot use a nonnegative backward lag at unchanged C.
Existing v10/v11 writers may omit the EMS cutoff only for `YYYY-MM-DD-<8 lowercase hex characters>` IDs.
Their date labels the training day, so EMS infers the following midnight UTC and backfills existing rows by
the same rule. Existing rows with unparseable IDs use their exact UTC `created_at` during migration.
Other live registrations require an explicit cutoff; registration time is never substituted for those requests. V12 writers
supply an explicit cutoff and use a new immutable algorithm version. See the [v11 to v12 migration guide](../../migrations/v11-to-v12/index.md)
for the EMS rollout and partition examples.

Historical backtest results remain readable in place. Result listing, inventories and metrics accept both
`<algorithm>@<version>/last_test_date_YYYY-MM-DD/result.json` (including an optional `last_train_date_...-` prefix)
and `training_cutoff_time_<UTC timestamp>/result.json` run directories. Date filters group these runs by UTC day;
single-file comparisons normalize historical date-only test anchors to UTC midnight and retain exact timestamp
comparisons for v12 results. SageMaker result discovery accepts both date-suffixed v11 jobs and timestamp-suffixed
v12 jobs, downloading from their original object keys. This result compatibility does not convert historical
parameter ZIPs into v12 reusable generations; reuse still requires matching generation metadata.

Each snapshot or patch reads its own committed input window and never loads or waits for a predecessor artifact, so
ready targets can run as parallel jobs; predecessors are needed for loading and replay, not for production.
`patch_interval` and `assumed_delay` add incremental patches, and `read_by` and `patch_window` choose which sources
snapshots and patches read. State that cannot be derived from a bounded window (for example, keys that never expire)
belongs in its own producer, which publishes it as committed snapshot and change datasets.

When `patch_interval` is configured, manual snapshots must also use a cutoff on that patch cadence. They do
not have to wait for the next scheduled snapshot: a daily-snapshot algorithm with 15-minute patches accepts
a manual snapshot at 10:15, while rejecting 10:10 before submission.

Parameter IDs start with `training_cutoff_time_<UTC target>-`, the logical target rather than the build or activation time. A
scheduled job appends `<SageMaker job name>-<producer index>` (an ordinary invocation appends a random run ID), so each
attempt has its own IDs and a recovered attempt keeps them. Archives are
`<parameter_store>/<algorithm>/<version>/<id>/<id>-snapshot.zip` for complete parameters, or `-patch.zip` for an
incremental transition. The ID only narrows discovery: reuse is verified from each candidate's ZIP metadata
(algorithm names and versions, artifact kind and logical cutoffs).
Algorithm name/version is the compatibility contract. Recorded definitions and input selections are provenance;
readers trust the operator to use a consistent data environment.

This ID convention applies to every v12 parameter ZIP, including local training, backtests, encoder packages and private
children. The UTC target is formatted as `YYYYMMDDTHHMMSSZ`; the nonempty run suffix accepts ASCII letters, digits, dots,
underscores and hyphens. Packaging and loading reject malformed IDs or a cutoff that differs from the namespace's
`training_cutoff_time` metadata. Local invocations allocate a fresh suffix; reusing an existing archive preserves its ID.

## Dependency reuse by scope

- A code-only private child needs no artificial train/test/source windows. Scheduled planning gives it the parent's
  cutoff and an empty input selection, then packages it with a ready consumer. It does not launch an empty SageMaker
  job while the consumer waits for data. Equivalent repeated occurrences can share preparation within that job.
- Private children belong to their containing package: a registered algorithm with the same name and version never
  replaces a private child's code, configuration or execution profile, and a published parameter is reused only if it
  satisfies that child's own requirements. Otherwise the parent job produces the child.
- Shared children (`"scope": "shared"` with an exact `name@version`) publish independently, are not copied into parent
  ZIPs and are loaded from their own registration. Scheduled reconciliation never produces one inside a parent job: its
  own EMS target trains it and the parent waits until a compatible publication exists. A parent job anchors the child
  to one complete snapshot. For a patch-enabled child, the JVM reconstructs its history once before processing rows and
  injects the same `ReplayableFeatureState<V>` contract used online. The consumer calls `forRequest(request)` once and uses
  the returned view for that row; nothing is reconstructed per row.

In scheduled reconciliation a child's cutoff is its parent's logical target aligned down to the child's
`snapshot_interval` when it declares one. A child with `snapshot_interval: P7D` gives daily parents the same snapshot
until the next weekly target. Weekly cutoffs fall on Thursday at 00:00 UTC: Wednesday's parent uses the snapshot from
six days earlier; Thursday's parent waits for the new week's snapshot. The parent requires that exact generation,
even when an older or newer snapshot is available. Input `lag` only controls which raw data each algorithm reads.
The scheduler does not guess a variant for a slot.

### Example: a model with a code-only rule

A model can depend on a rule whose behavior comes entirely from its code and definition. The model keeps its real
training/test specifications; the rule needs only its runtime factory and optional hyperparameters:

```json
{
  "hotvect_version": "12.2.0",
  "algorithm_name": "eligibility-rule",
  "algorithm_version": "1.0.0",
  "algorithm_factory_classname": "org.example.EligibilityRuleFactory",
  "algorithm_parameters": {"minimum_score": 0.2}
}
```

The parent's definition declares `"dependencies": {"eligibility-rule": {}}`, and its JAR contains that child
definition and implementation. For a parent target at `2000-01-08T00:00:00Z`, the rule inherits that cutoff with no
input partitions. If the model's January 7 training data or January 8 held-out data is missing, the rule waits with
the model. Once those inputs are ready, one job prepares the rule and trains/evaluates the model.

Do not add `parameter_updates`, a training command, or fake source windows just to make this rule schedulable.
A real trainer or state generator still needs its own declared inputs. An independently registered EMS algorithm
with `parameter_mode: NONE` needs no parameter production; this does not make parameterless shared providers
supported by the training scheduler, whose shared providers require `parameter_mode: REQUIRED`.

## What one pass does

A tick recovers the recorded jobs, registers finished snapshots and patches in EMS, and discovers due targets
for active EMS algorithms from committed input partitions, checks the immutable parameter store, submits the jobs that
are ready, saves one complete recovery record and exits. Timer cadence only sets reconciliation latency: delayed input
keeps the same UTC logical target, and repeated ticks are safe.

With the top-level `databricks` configuration, periodic tick dispatches a leaf state that declares
`"generator_runtime": "spark"` to the managed Databricks job. Other scheduled jobs run on SageMaker.
The Spark job writes the generated state to a Unity Catalog volume. A later tick packages it, publishes the
parameter ZIP and registers it in EMS. The [Spark guide](../spark-state-generation/index.md) covers the JAR
task, source types, scratch space and how to verify a standalone generation.

Ordinary discovery selects the latest eligible generation for each active algorithm/version, including required
dependency generations. It does not train all retained history or keep retrying superseded failures. Only locally owned production
checks raw-input readiness, so a compatible published child stays reusable after its raw inputs expire.

For incremental state, this keeps the latest eligible snapshot and the committed patches after it. A published
snapshot remains a usable base after its original raw inputs expire. An explicit backfill selects both snapshot and
patch occurrences in its range; ad-hoc initial training selects a snapshot.

### Manual recovery and historical training

```sh
hv schedule training retry --algorithm example-ranker@4.1.0
hv schedule training backfill --algorithm example-ranker@4.1.0 \
  --from 2000-01-05 --through 2000-01-07
```

`retry` selects the latest eligible target and has no time bounds. `backfill` selects every configured occurrence
inside inclusive `--from` / `--through` bounds; it does not assume daily scheduling. Dates mean midnight UTC at the
start of the date; aware timestamps are normalized to UTC. Bounds need not lie on the schedule grid. `--from` is
required; omitted `--through` is fixed at invocation time. Omit `--algorithm` to select all active algorithms.

Manual retry and backfill submit SageMaker jobs. Spark state publication requires a tracked periodic tick.
Manual commands start from fresh in-memory state, submit each ready job once and return job names and blocked
targets. They neither read nor write tick recovery snapshots. Missing inputs, shared parameters or capacity require
another invocation after the blocker clears; a timer does not continue manual work. Successful publications are
reused. Workers publish and register their outputs using `experiment_management.worker_token_secret_id`, which
must name a Secrets Manager secret readable by the SageMaker role. Source manifests and job outputs remain in S3.

Use `hv status sagemaker --job-name <name>` for returned jobs and EMS for registered parameters. `schedule training status`
shows automatic work only. Before repeating a command, inspect its returned job names: separate manual invocations
and automatic ticks do not discover each other's running jobs and can submit duplicate work until a publication is
available. `max_running_jobs` caps jobs submitted by one manual invocation; the timer separately counts its own
recorded jobs. Manual commands do not consume, reset or disable automatic retry budgets.

Use `--dry-run` on tick, retry or backfill to inspect actions without submitting jobs, registering parameters or
writing manifests or recovery state.

Historical state needed to replay a model's training/test inputs is a separate recovery prerequisite. A current
snapshot alone cannot fill a gap inside those windows. When `explain` reports `Incomplete replay history`, backfill
the affected shared state algorithm first, including a base snapshot if the retained chain has none. For example,
with five-minute state intervals, `assumed_delay: PT0S`, and snapshots at 00:00 and 00:10, a missing 00:05 state blocks a model reading
requests from 00:00 to 00:10:

```sh
hv schedule training backfill --algorithm availability-state@1.0.0 \
  --from 2000-01-07T00:05:00Z --through 2000-01-07T00:05:00Z
```

After the state jobs publish, ordinary ticks can train the waiting model, or `training retry --algorithm ranker@2.0.0`
can resume it immediately. Model retry selects its latest target; it does not backfill historical state. The raw inputs
needed by the state backfill must still be available. This also applies when bootstrapping a new state algorithm.

## Reuse without a scheduler

Ordinary `hv algorithm train` and `backtest` use the same worker-side resolver whenever a `parameter_store` is
configured (flags in the [CLI reference](../../reference/cli/index.md)). The result records what a run reused
(`reused_parameter`) or published (`published_parameter`).

- Selection tries publications newest-first and backtracks when their referenced child revisions conflict. All shared
  dependencies of one job use one consistent selection, but a fresh attempt may select another compatible artifact
  because the scheduler never pins child ZIPs. Corrupt metadata and S3 permission or transport failures are errors,
  never permission to train.
- Store-backed execution cannot be combined with definition `with_parameter` pins (including QA's production-default
  control mode), package-cache options, or the combined-publication hyperparameters `s3_uri_predict_parameters_zip` and
  `should_update_ems_parameter`; Hotvect's stage and encode caches stay disabled.
- A version identifies immutable code: changing code under the same version does not invalidate published parameters.
  Use `--retrain` to backtest root-only changes; changed child implementations need distinct versions. Explicit
  `--target evaluate` and `--target predict` still run inference when the root parameter is reused.
- On SageMaker the whole `parameter_store` prefix is mounted read-only as the FastFile channel `hotvect-parameters`
  (omitted while the store is empty). FastFile enumerates every object at job startup, so retention matters; a missing
  mounted artifact fails the job instead of falling back to direct S3. Unpublished root and shared ZIPs are kept under
  `parameters/` in the job's `output.tar.gz` and listed in `result.json.job_parameter_packages`; they are neither
  registered nor discoverable.

## Recovery storage

Each automatic tick appends a complete recovery snapshot beneath `<control_prefix>/training/ticks/`, named with its UTC start time
(nanosecond precision) and a random suffix. Writes use `If-None-Match: *`. Recovery lists retained keys with pagination
and reads only the newest-started snapshot; it never replays history or falls back from an unreadable latest snapshot.
A slow older tick cannot replace a newer snapshot. Run ticks serially: overlapping ticks can still miss each other's
submissions, and a crash before saving can duplicate work. SageMaker stores its source manifest beneath
`<control_prefix>/jobs/<job-name>/offline-source/manifest.json`. For a Spark attempt the same job prefix holds
`databricks.json` with the prepared invocation and frozen generation, and `databricks-run.json` with the run ID.
Tick checkpoints the Spark attempt before submission and uses the same Databricks idempotency token if the
submission response is lost. A recovery snapshot contains records such as the following SageMaker job.

```json
{"targets": [
  {"algorithm": "availability-state@1.0.0", "training_cutoff_time": "2000-01-08T10:00:00+00:00",
   "root": "availability-state@1.0.0", "produce": {"availability-state@1.0.0": true},
   "job_name": "hv-dev-20000108T100010Z-a7K2-0", "attempt_count": 1}
]}
```

| Field | Present | Meaning |
| --- | --- | --- |
| `algorithm`, `training_cutoff_time` | Always | The originating logical target, including jobs that train only one dependency. |
| `root` | Always | The one algorithm occurrence the job trains; differs from `algorithm` when a dependency trains in its own job. |
| `produce` | Always | Outputs the job publishes, by occurrence path: `true` publishes, `false` is built only for its parent's bundle. |
| `job_name`, `attempt_count` | Always | The attempt name (fixes output IDs and result location) and the attempt number that bounds retries. |
| `backend` | Databricks attempt | `databricks`. Tick uses the corresponding run receipt and managed job to recover the attempt. |
| `rebuild` | Explicit rebuild only | Changes which outputs may be reused. |
| `submission_error` | Definitive rejection only | Job creation was rejected; explicit retry is required. |
| `completed_parameters` | Verified completion still needing recovery | Actual output IDs by occurrence, retained while EMS registration is pending or an explicit rebuild remains requested. |

Running jobs, unresolved failures and unfinished EMS registration carry forward. A terminal successful job drops out
once its published outputs and all required EMS registrations are verified, even if its parent is still waiting.
Completed rebuilds retain their verified output IDs while requested, so repeating the tick does not rebuild again.
Verified completions still awaiting registration retain the same IDs. These rows recover from final parameter artifacts
without rereading the job's result file or polling its completed SageMaker job.

Recovery asks the recorded backend for each unresolved job's status and failure reason, then verifies the outputs in the parameter
store. A failed lookup or an invalid record fails the tick visibly. An uncertain submission is recovered with its
recorded job name, so a lost response does not authorize a second job. A definitive creation rejection is recorded as
`submission_error` until a successful publication satisfies the target or ordinary discovery moves on. An operator
can correct the configuration and submit a manual retry; that command does not alter the recorded failure or its
retry budget. A crash before saving can still duplicate work.
Retain the latest snapshot through timer outages: removing it
loses recovery facts and can repeat work. Workers never read it.

- A job stays recorded as running until SageMaker reports a terminal status. A completed job whose outputs cannot be
  recovered fails reconciliation and is not retried.
- A corrupt publication blocks only its own target; unrelated algorithms keep reconciling.
- A deleted publication is simply absent from the store: a private dependency may then produce a replacement, while a
  shared one waits for its own target to publish. A worker whose selected artifact disappears after startup fails.

### S3 lifecycle retention

S3 lifecycle rules own expiration; Hotvect never rewrites or deletes tick snapshots or cleans up job directories.
For example, configure `Expiration: {"Days": 7}` on the `training/ticks/` prefix, and separately on `jobs/` if seven days
covers job queueing, execution and the first successful recovery of its outputs. Use the full bucket-relative prefix
for each rule. Every new tick carries outstanding recovery facts forward, so old snapshots can expire independently.
Once completion is verified, job files may expire even while EMS registration is being retried.

Keep published parameters, committed source data and historical evaluation reports under their own retention rules.
If a timer outage exceeds tick retention and all snapshots expire, recovery starts empty and may repeat jobs or
explicit rebuilds. If a job's result expires before its completion is verified, recovery fails visibly. Choose retention
to cover these operational windows; no mutable head object, bucket versioning or application cleanup process is required.

Registration sends the frozen generation's `training_cutoff_time` (UTC midnight for day-based targets), so an older
or recovered completion registers as history without rolling serving back. EMS 15.1.0 introduced this logical-time ordering;
see [latest parameter](../../components/experiment-management-operations/index.md#understand-latest-parameter).
Use the EMS 15.2.0 revision catalogue
or a compatible service for scheduler registration and patch history. The Java serving client can also read a
pre-catalogue EMS's complete parameters by ID or latest cutoff. See
[Connect an online runtime to EMS](../connect-online-runtime-to-ems/index.md) for that read contract.
Scheduled snapshots and patches register `artifact_type`, and patches also register `base_training_cutoff_time`. Registration may finish out
of order and does not wait for predecessor artifacts. Tick recovery retains completed outputs until their EMS
registration succeeds. Configure artifact retention for the full training/backfill window plus bootstrap and
availability delay, separately from tick-journal retention.

## Release readiness

Before enabling a production timer:

- Verify, in the target account, the scheduler's EMS, S3 and SageMaker permissions and the training role's ECR
  image-pull permission. At minimum the timer identity needs list/get/conditional-create below `<control_prefix>/training/ticks/`, get/put below
  `<control_prefix>/jobs` and list/get on `parameter_store`; the SageMaker role needs immutable put and multipart upload
  on `parameter_store` and read/write below `<control_prefix>/jobs`. Scope these to the configured prefixes.
- Exercise completed, failed, stopped and lost-response recovery. Check each source's commit signal against the
  producer, including an empty but complete partition and a delayed one.
- Alert on failed reconciliation, failed training and online parameter age.

## Parameter artifact metadata

Scheduled parameter ZIPs store their generation contract in `algorithm-parameters.json`:
`artifact_type`, `training_cutoff_time` and `inputs` are top-level fields. Each named input
records its `source`, `source_uri`, window `start`/`end`, and the selected `partitions`.
Each file partition records its UTC `label` and physical `data_uri`. A table partition records
its UTC `label` and `duration`.
Mixed-source generations also record the resolved static URIs in `static_inputs`.
Historical result readability does not establish generation-reuse compatibility; a scheduled
artifact must carry this generation metadata.

Patch metadata also records `base_training_cutoff_time`; snapshots use `null`.
