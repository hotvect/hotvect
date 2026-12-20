---
title: CLI reference
description: Canonical hv command tree and compatibility command reference
tags: [cli, reference, commands, usage, tools]
difficulty: intermediate
prerequisites:
  - hotvect Python package installed
  - Algorithm JAR available (for most commands)
  - Basic understanding of hotvect concepts
related_docs:
  - ../../guides/hv-qa-release-validation/index.md
  - ../../guides/feature-audits/index.md
  - ../../guides/debug-feature-engineering/index.md
  - ../../concepts/index.md
related_commands:
  - hv qa candidate start
  - hv qa evaluate
  - hv qa criteria
  - hv algorithm audit
  - hv algorithm train
  - hv algorithm predict
  - hv algorithm generate-outcome
  - hv algorithm apply-reward
  - hv algorithm backtest
  - hv-ext compare-jsonl
next_steps:
  - Run your first audit
  - Train a model
  - Compare algorithm versions
  - Validate a release with hv qa
---

# CLI reference

Use `hv --config-path FILE <command> …` to select the shared configuration for an invocation.
The default is `~/.hotvect/config.json`; explicit files replace it without merging. Command-specific
arguments override corresponding settings. Commands load configuration only when they need it.
`hv exp` also accepts `hv exp --config-path FILE <subcommand> …`; when both placements are supplied,
the option after `exp` selects the file.

The human-facing command is `hv`. Its top-level namespaces represent user domains rather than internal Python
packages:

```text
hv
├── schedule
│   ├── training tick|retry|backfill|status|explain
│   └── evaluation tick|backfill|status|explain
├── algorithm audit|encode|predict|generate-outcome|apply-reward|evaluate|generate-state|generate-snapshot|generate-patch|train|backtest|performance-test|serve
├── worker serve
├── demo examples|metadata|run
├── status sagemaker|backtest
├── qa
│   ├── candidate start|resume|status
│   ├── evaluate
│   ├── criteria list|describe
│   └── utils compare-predictions
├── exp snapshot|history|slot|experiment|default-variant|algorithm|variant|forced-assignment ...
│   └── approval get|list
├── docs list|search|read
├── config show|init
├── metrics compare-quality|compare-system|export|plot
├── results ls|download
└── data
    └── dependencies inspect|download
```

`hv-mcp` remains a separate MCP-server integration entrypoint. `catboost_train` and `sagemaker-entrypoint` remain
container/runtime entrypoints.

!!! note "Compatibility commands"
    Existing scripts continue to work with direct algorithm commands (`hv audit`, `hv train`, and so on) and the
    `hv-qa` and migrated `hv-ext` commands, but those invocations print a warning with their canonical
    replacement. New guides and the detailed references below use the canonical forms above. `hv-ext compare-jsonl`
    and `hv-ext catboost-convert` remain low-level extension commands without a replacement under `hv`.
    `hv-qa criteria evaluate` remains available only as a legacy diagnostic interface; ordinary QA workflows use
    `hv qa candidate start --criteria ...` or `hv qa evaluate --criteria ...`.

Use `<cli> --help` and `<cli> <command> --help` as the exact reference for the installed checkout. This page explains
the contracts and output shapes that help text alone does not capture.

This is a lookup page, not a first-run tutorial. If Hotvect is new to you, run the
[example product algorithms](../../guides/first-run/index.md) first. Then return here for one command's exact contract.

## Command map

- **`hv algorithm`**: Algorithm development, pipeline execution, backtests, and local serving.
- **`hv schedule training tick`** reconciles committed inputs, parameters and outstanding attempts. Spark state targets use a configured Databricks job.
- **`hv schedule evaluation`** replays committed serving requests against an exported slot history and exposes the latest report through `status`.
- **`hv demo`** lists examples, inspects runtimes and reproduces comparisons against a running local algorithm debugger.
- **`hv worker`**: Worker-runtime HTTP debugging utilities.
- **`hv status`**: Monitor remote SageMaker jobs using lifecycle state and structured CloudWatch progress events.
- **`hv qa`**: Durable release-quality validation and release-evidence decisions.
- **`hv exp`**: Experiment-management snapshots, inspection, online-result retrieval, typed mutations subject to EMS approval, and initial package training.
- **`hv docs`**: Search and read the bundled Hotvect docs as JSON.
- **`hv config`**: Show or initialize the selected shared config (default: `~/.hotvect/config.json`).
- **`hv metrics`**: Compare, export, and plot evaluation and system metrics.
- **`hv results`**: Inventory and download local or S3 `result.json` artifacts.
- **`hv qa utils compare-predictions`**: Check prediction score and ranking equivalence.
- **`hv-ext compare-jsonl`**: Low-level generic JSONL structural comparison.
- **`hv data dependencies inspect|download`**: Inspect declared datasets or materialize them locally.

!!! note "SageMaker support (quick summary)"
    Hotvect supports running on SageMaker in two ways:

    - **Pipelines:** `hv algorithm train` and `hv algorithm backtest` can execute on SageMaker (submit jobs and return immediately).
      A backtest using `--prewarm` submits all cache-prewarm jobs together and waits for them before it submits normal
      backtest jobs.
    - **One-shot remote commands:** `hv algorithm audit`, `hv algorithm predict`, `hv algorithm encode`, `hv algorithm evaluate`, and `hv algorithm performance-test` can also execute on SageMaker via `--sagemaker`.

    For flags and required S3 inputs, see [SageMaker one-shot mode](#sagemaker-one-shot-mode-auditpredictevaluateencodeperformance-test).

### Reentrant scheduling

`hv schedule training tick|retry|backfill|status|explain` run the training workstream, which produces parameters and does not run slot
evaluation. They read `~/.hotvect/config.json`, or the file given by `--config-path`. The `schedule` config object,
definition policy and tick semantics are in [Schedule training from committed inputs](../../guides/training-preparation/index.md).

```bash
hv schedule training tick
hv --config-path /etc/hotvect/config.json schedule training tick
hv schedule training status [--algorithm NAME[@VERSION]]
hv schedule training explain
hv schedule training retry [--algorithm NAME[@VERSION]] [--dry-run]
hv schedule training backfill [--algorithm NAME[@VERSION]] --from TIME [--through TIME] [--dry-run]
```

- `tick` runs one reconciliation pass and prints `{"status": "reconciled", "targets": [...]}`. Invoke it from one
  serialized timer. It maintains the latest eligible generation rather than backfilling retained history.
- `retry` selects the latest eligible target. `backfill` selects every configured occurrence inside inclusive bounds.
  `--from` is required; omitted `--through` is fixed at invocation time. ISO dates mean midnight UTC; timestamps require
  a timezone. Both submit ready jobs once, reuse published outputs and return job names and blocked targets. They do
  not read or write tick snapshots; blocked work requires another invocation. Workers register outputs using
  `experiment_management.worker_token_secret_id`. Inspect returned jobs before repeating a command: manual invocations
  and ticks can independently submit the same target while its output is unavailable. Tick, retry and backfill accept
  `--dry-run`. Scheduled publication of Spark state requires the periodic training tick, which records the
  Databricks attempt and collects its output on a later pass. For a single generator run, use
  [`generate-snapshot`](#generate-snapshot) or [`generate-patch`](#generate-patch-incremental-support-only).
- `status` prints `{"view": "recorded", "control_prefix": ..., "tick_uri": ..., "targets": [...]}`, the automatic work in the latest
  [recovery record](../../guides/training-preparation/index.md#recovery-storage), optionally filtered by exact target
  name or `name@version`. It is read-only and needs S3 list/get access, so it can run while `tick` runs. Without a record
  `targets` is empty and `tick_uri` is `null`; an invalid record fails.
- `explain` is a read-only tick that prints `{"view": "live", "targets": [...], "actions": [...], "errors": [...]}`,
  including missing source partitions, unavailable dependencies and incomplete snapshot/patch history. It never submits
  jobs, registers parameters or writes control state. Exit code 1 reports errors; ordinary waiting returns 0.

`hv schedule evaluation tick|backfill|status|explain` run the separate serving-slot evaluation workstream. They use committed
request windows and exported EMS history files without calling EMS or running training:

```bash
hv schedule evaluation tick [--slot NAME] [--dry-run]
hv schedule evaluation backfill [--slot NAME] --from TIME [--through TIME] [--dry-run]
hv schedule evaluation explain [--slot NAME]
hv schedule evaluation status [--slot NAME]
```

`tick` discovers current slot periods and retains them across input or capacity waits; it also reconciles outstanding
jobs. A failed period fails ticks until a later period supersedes it; `backfill` retries it.
`--slot` limits work to that slot while other slots' running jobs still count toward capacity. `explain` uses the
same checks without writes or submission. `status` reads the latest snapshot beneath `<control_prefix>/evaluation/ticks/`
and the latest completed report for each slot.
`backfill` selects configured evaluation cutoffs inside inclusive bounds and submits each ready missing period once.
Dates mean UTC midnight; timestamps need a timezone. Bounds need not align with the cadence. Omitted `--through` is
fixed at invocation time. Backfill reuses completed reports and returns job names and blocked periods. It does not
read or write tick snapshots; blocked work requires another invocation. Inspect returned jobs before repeating a
command: backfills and ticks can independently submit the same period while its report is unavailable.
Request replay reads `[E - lag - window, E - lag)` for each
`evaluation_cutoff_time = E`; artifacts retain their own `training_cutoff_time`. See
[Evaluate serving slots](../../guides/slot-evaluation/index.md) for producer and report consumer requirements.

`hv exp history export --root-slot NAME --from TIME --through TIME --output FILE` exports reusable historical
configuration through EMS HTTP APIs and artifact metadata. Dates mean UTC midnight and the interval is `[from, through)`.
It reads no request logs and constructs no algorithms. Use the file for local prediction/backtests, or have the input
producer upload it to the scheduled period's `history.json` URI. See the
[history export guide](../../guides/slot-evaluation/index.md#export-history-for-replay-or-backtests).

### Remote execution status

`hv status` combines SageMaker lifecycle state with structured `HOTVECT_STATUS` events emitted to CloudWatch by
Hotvect offline tasks. It does not parse ordinary application logs and does not poll metadata in S3. The same events
are archived in `progress.jsonl` with the job metadata when the job finishes; that file is not the live transport.
Console events contain stage identity, counts, date bounds, timing and the metadata path. Full source inventories,
partition mappings and metric snapshots remain in `progress.jsonl`. Native worker console logging defaults to INFO;
the per-task `hotvect-offline-utils.log` retains DEBUG details. For detailed native console logging, pass
`-Dhotvect.console.log.level=DEBUG` as a JVM option.

Monitor one SageMaker training job:

```bash
hv status sagemaker --job-name ml-exp-example --follow
```

Monitor every job recorded by a remote backtest submission:

```bash
hv status backtest \
  --submission output/meta/_backtest_submissions/<run-id>/backtest_submission_manifest.json \
  --follow
```

Both commands accept `--region`, `--assume-role-arn`, `--poll-seconds`, and `--output human|json`. JSON output is a
single snapshot and therefore cannot be combined with `--follow`. Full unstructured job output remains available
through the SageMaker console and standard AWS CloudWatch tooling. The selected AWS identity needs
`sagemaker:DescribeTrainingJob`, `logs:StartQuery`, and `logs:GetQueryResults` access.

## Choose the algorithm target

For a composite, target the algorithm that owns the contract needed by the command. Nesting alone does not imply that
a child trains or a parent only evaluates.

| Command | Works on | Notes |
|---------|----------|-------|
| `audit` | Algorithm with the relevant transformer | Uses a direct source or fixed composition; the current audit task rejects vectorizer-only definitions |
| `encode` | Algorithm with the encoder | Produces training-library input; training may be a separate stage |
| `generate-outcome` | Outcome generator | Writes typed outcomes for the actions in saved predictions to Parquet or TFRecord. |
| `apply-reward` | Outcome generator's schema and the selected reward function | Joins saved outcomes to predictions and writes scored predictions. [Examples](../evaluation-metrics/index.md#generate-and-reuse-outcomes) |
| `generate-state` | Legacy state generation | Requires `StateGeneratorFactory`; accepts source paths and destination. |
| `generate-snapshot` | Complete snapshot generation | Accepts a frozen JSON request. Runs locally, or on the configured Databricks job with `"generator_runtime": "spark"`. |
| `generate-patch` | Incremental patch generation | Accepts a frozen JSON request with base and target times. Runs locally, or on the configured Databricks job with `"generator_runtime": "spark"`. |
| `train`, `predict`, `performance-test`, `backtest` | Outer or inner algorithm | An outer target prepares its declared dependency graph first |

To discover which algorithms train, inspect the algorithm definition JSON (embedded in algorithm JARs or in source at `src/main/resources/*-algorithm-definition.json`). Look for:
- `training.command` - Definitive indicator the algorithm trains
- `transformer_factory_classname` - For feature audit. A vectorizer may be used by training or inference, but the current `audit` command does not accept it.
- `encoder_factory_classname` - For encoding training data
- `snapshot_generator_factory_classname` - For state generation

See [Parent and child algorithms](../../guides/patterns/parent-child/index.md).

## Usage

The general syntax for using the `hv` tool is:

```bash
hv <namespace> <operation> [options]
```

To see the list of available commands, run:

```bash
hv -h
```

To print version information, run:

```bash
hv --version
```

To get help on a specific command, use:

```bash
hv <namespace> <operation> -h
```

Unknown flags are rejected. Commands that support raw JVM passthrough accept it only after an explicit `--` separator:

```bash
hv algorithm audit ... --parameter-path params.zip -- -Xmx8g -Dfoo=bar
```

Passthrough is supported for the Java wrapper commands under `hv algorithm` (`audit`, `encode`, `predict`,
`generate-state`, `generate-snapshot`, `generate-patch`, `performance-test`) and for `hv algorithm serve`. `train` and `backtest` use `--extra-jvm-args`
instead, and `hv worker serve` rejects passthrough arguments after `--`.

Choose exactly one heap cap wherever you pass JVM arguments: `-Xmx...` **or** `-XX:MaxRAMPercentage=...`. Hotvect
rejects duplicates and the combination of both styles. If neither is supplied, pipeline and Java wrapper commands use
`-XX:MaxRAMPercentage=80`; runtime commands also add `-XX:+ExitOnOutOfMemoryError`.

## `hv qa` release QA

`hv qa` is the automated evaluator in an engineering loop: it derives validation stages from the selected release
objective, executes them, and emits a machine-readable release-readiness verdict. It does not publish artifacts or
mutate an experiment-management service. Use the
[release QA guide](../../guides/hv-qa-release-validation/index.md) for the stage model, statistical interpretation, and
rollout boundary.

| Command | Contract |
| --- | --- |
| `hv qa candidate start` | Create a run for exactly one control source and one or more treatments, then execute requested stages. |
| `hv qa candidate resume <run-id>` | Continue through `--until <stage>` or exactly one `--stage <stage>`. Reuse recorded inputs and resolve missing inputs when first needed. It cannot replace resolved refs, dates, or criteria. |
| `hv qa candidate status <run-id>` | Print machine-readable run state. |
| `hv qa evaluate` | Judge a pre-existing multi-day proof directory without run state or config lookup. |
| `hv qa criteria list|describe` | Inspect built-in release criteria. |

Start requires exactly one control source and at least one treatment:

```bash
hv qa candidate start \
  --control baseline-ref \
  --treatment candidate-ref \
  --repo /path/to/algorithm-repository \
  --criteria noninferiority \
  --until multi_day_backtest
```

| Option group | Flags | Contract |
| --- | --- | --- |
| Control | `--control <ref>` or `--prod-default-of-slot-as-control <slot>` | Exactly one. The latter reads and freezes the current production default. |
| Treatments | Repeat `--treatment <ref>` | One or more, in the order used by every repeated per-treatment flag. |
| Repositories | `--repo`, `--control-repo`, repeat `--treatment-repo` | `--repo` is the shared default. Without it, specify control plus exactly one treatment repository for every treatment. |
| Audit/encode target | `--encode-algorithm-name` | Select the audit/encode target explicitly when the dependency graph is ambiguous. |
| Shared dependencies | `--composition`, repeat `--domain-model-jar` | Freeze one fixed composition for audit, encode, predict and performance comparisons. Each arm replaces its root JAR, definition and parameters while retaining the same shared artifacts and slot bindings. Resume uses the saved document. Training backtests reject `--composition`; domain-model JARs are passed to all stages. |
| Shared parameter/source | `--parameter-source`, `--source-path`, `--performance-source-path` | Shared parameters are accepted by `exact`. `--source-path` supplies input for audit, encode, predict, and performance checks. Do not combine shared and per-reference forms for the same resource. |
| Per-reference parameter/source | `--control-parameter-source`, repeat `--treatment-parameter-source`; `--control-performance-source-path`, repeat `--treatment-performance-source-path` | Every repeated value must match treatment order exactly. Per-reference parameters are for `system_performance`. |
| Offline decision | `--training-cutoff-time`, `--last-test-date`, `--days`, `--criteria` | Use `--training-cutoff-time` for an ISO date (UTC midnight) or an aware timestamp. Daily sweeps retain its UTC time of day. The released `--last-test-date` remains a mutually exclusive date-only option. Omit both to discover the latest contiguous control test-data window. `--days` defaults to 7 and can be overridden in `qa.run.defaults`. The default criterion is `noninferiority`. |
| Execution boundary | `--until`, `--stage`, `--work-dir` | `--until` defaults to `multi_day_backtest`; `--stage` executes exactly one eligible stage. |

QA comparisons retain exact cutoff identity when selecting saved results, then group the selected
runs by UTC day for daily statistics. A noon anchor never reuses or averages a midnight result.
Subdaily input partitions require explicit QA source paths; automatic QA input discovery remains daily.
With a production-default control and an explicit cutoff, parameter selection excludes registrations
after that cutoff. This is distinct from the legacy date-only control's end-of-day selection.

Control and treatment may both use the ref name `main` when their repositories differ. `hv qa` isolates their builds
and output state by role and repository.

`hv qa evaluate` accepts the same mutually exclusive cutoff/date options, judges a multi-day proof and requires at least two dates:

```bash
hv qa evaluate \
  --criteria noninferiority \
  --last-test-date 2000-01-08 \
  --days 2 \
  --proof-dir /path/to/proof \
  --output /path/to/judgment.json \
  --pretty
```

The proof layout is `<proof-dir>/<date>/control/result.json` and
`<proof-dir>/<date>/treatment/result.json` for every requested date. It pairs `evaluate.<metric>.value` by date;
separate result-level confidence intervals are not pooled. See the guide for the `quality_statistical_basis` output
and superiority's Bonferroni correction.

## `hv algorithm` commands

The commands below use canonical forms such as `hv algorithm audit`. The direct aliases `hv audit`, `hv encode`,
`hv predict`, `hv generate-state`, `hv evaluate`, `hv train`, `hv backtest`, `hv performance-test`, and `hv serve`
remain supported for existing scripts.

### `docs`

**Description**: Search and read the bundled Hotvect Markdown docs. Output is always JSON on stdout for scripts and
other automation. By default `hv docs` uses scan-based search and does not create a local SQLite index.

**Usage**:

```bash
hv docs list
hv docs search backtest --limit 5
hv docs read reference/cli/index.md
hv docs read hotvect://docs/reference/cli/index.md
```

**Options**:

- `--sqlite-index`: Opt in to SQLite FTS indexing for faster repeated searches.
- `--sqlite-index-path`: Use an explicit path for the SQLite index file (implies `--sqlite-index`).

**Subcommands**:

- `list`: Return all available docs as JSON (`{ "docs": [...] }`).
- `search <query>`: Return ranked search matches as JSON (`backend`, `query`, `matches`).
- `read <uri-or-relpath>`: Return one markdown page as JSON (`uri`, `mimeType`, `name`, `text`).

**Examples**:

```bash
hv docs search "sagemaker backtest" --limit 3
hv docs read guides/docs-mcp/index.md
```

### 1. `audit`

**Description**: Generate human-readable audit data showing feature transformations and calculations. Audit requires the
predict-parameter source directory or ZIP package used by the algorithm, then writes readable JSONL for debugging and
comparison.

**SageMaker**: Supported via one-shot mode (`--sagemaker`). See [SageMaker one-shot mode](#sagemaker-one-shot-mode-auditpredictevaluateencodeperformance-test).

**Usage**:

```bash
hv algorithm audit --algorithm-jar <path_to_jar> --algorithm-name <algorithm_name> --parameter-path <parameter-source-or.zip> [options]
```

**Options**: Same as the common Java command options (see Common Options section below).

**Debug option**:

- `--include-feature-store-responses`: Include feature-store responses in each audit row under
  `additional_properties.__feature_store_responses`. Use this only for focused debugging because it can make audit
  output substantially larger.

**Example**:

```bash
hv algorithm audit --algorithm-jar my_algorithm.jar --algorithm-name example-ranker --parameter-path parameters.zip --source-path input_data.jsonl --dest-path audit_output --ordered
```

### 2. `performance-test`

**Description**: Benchmark algorithm performance and measure latency percentiles under a controlled request rate.

**Workload mode**: `hv algorithm performance-test` defaults to **realtime** workload mode, even though the input rows are offline. This is intentional: performance-test is generally used to measure serving latency and should normally exercise the algorithm's `realtime` runtime config. Use `--workload-mode batch` only when you explicitly want to benchmark the batch path. `hv algorithm predict` continues to use batch workload mode.

**Important**: `hv algorithm performance-test` runs a warmup first, then (by default) paces the measurement runs at `0.8 × warmup_mean_throughput` to reduce queueing effects and make p99/p999 more stable across runs. This means the reported throughput is **not** “max throughput” by default.

**Threading default**: if `--max-threads` is omitted, `hv algorithm performance-test` defaults to:

- `2` threads on machines with `>=4` physical cores
- otherwise `1`

Pass an explicit `--max-threads` to override that heuristic, or `--max-threads 0` to avoid passing the flag to Java and let the JAR decide.

**SageMaker**: Supported via one-shot mode (`--sagemaker`). See [SageMaker one-shot mode](#sagemaker-one-shot-mode-auditpredictevaluateencodeperformance-test).

**Composed execution**: Performance tests can use the same fixed-composition document or pinned EMS snapshot as
`predict`. This benchmarks the resolved runtime rather than rebuilding a separate local graph: every measured request
enters the fixed runtime, and EMS requests also repeat local assignment from the record's assignment key before they
invoke the selected graph. The same complete source is staged for one-shot SageMaker execution.

The default `REALTIME/OFFLINE` context uses recorded feature-store inputs and one pinned state per dependency.
Snapshots and patches are reconstructed before measured requests; request timestamps and logged state IDs do not
select historical state during the benchmark. An EMS export preserves its captured target, and training-pipeline
performance tests preserve the resolved child parameter. Explicit `--workload-mode batch` enables historical state
selection for incremental dependencies. Neither mode measures live feature-store network latency.

**Local runtime state**: Offline prediction and performance tests make private runtime storage available beneath their
scratch directory. Directories are allocated lazily when an algorithm uses `LocalStateStorage`, and are not written to
task metadata or output directories.

**Usage**:

```bash
hv algorithm performance-test --algorithm-jar <path_to_jar> --algorithm-name <algorithm_name> [options]
```

To benchmark one explicitly selected graph, use the same composition document described under
[predict](#4-predict):

```bash
hv algorithm performance-test \
  --composition composition.json \
  --source-path requests.jsonl
```

To benchmark a pinned EMS selection, supply the snapshot and the assignment-key location from each record:

```bash
hv algorithm performance-test \
  --ems-slot product-ranking \
  --ems-state ems-snapshot.json \
  --assignment-key-json-pointer /shared/user_id \
  --source-path requests.jsonl
```

**Options**: Same as the common Java command options (see Common Options section below).

**Performance-test-only options**:
- `--target-rps`: Fixed target requests/sec (best for comparing versions under identical load). Overrides `--target-throughput-fraction`.
- `--target-throughput-fraction`: Fraction of warmup mean throughput to use as the target requests/sec when `--target-rps` is not set. Default: `0.8`. Set to `0` to disable pacing.
- `--workload-mode {realtime,batch}`: Select which algorithm workload mode to benchmark. Default: `realtime`.
- `--sample-pool-size`: Number of decoded candidate examples retained in memory for replay. This is separate from
  `--samples`, which controls the number of measured executions. Pin both when comparing runs.

Sampling continues through filtered input until enough candidates are found or the files are exhausted. Its
minimum-file coverage may expand the candidate pool beyond the oversampling target, but the retained replay pool
remains bounded by `--sample-pool-size`. Empty files are inspected; they do not contribute examples.

**Benchmarking methodology**: for reliable A/B latency claims, keep runtime and hardware fixed, pin both `--target-rps` and `--samples`, repeat independent jobs, and use statistical tests before calling a `p99`/`p999` regression. See [Reliable Performance Benchmarking](../../guides/performance-benchmarking/index.md).

### 3. `encode`

**Description**: Transform input data into ML-ready format for training. Perform feature transformation on input data and encode it in the binary format expected by the machine learning library (e.g., CatBoost). This step is required before training and produces the encoded dataset used for model training.

**SageMaker**: Supported via one-shot mode (`--sagemaker`). See [SageMaker one-shot mode](#sagemaker-one-shot-mode-auditpredictevaluateencodeperformance-test).

**Output**:
- `--dest-path` is a **directory** (not a file).
- Encoded outputs are written as part files inside that directory: `part-00000<ext>`, `part-00001<ext>`, ...
- `<ext>` is determined by the encoder (e.g., `.tfrecord`, `.tsv`, `.jsonl`).

**Usage**:

```bash
hv algorithm encode --algorithm-jar <path_to_jar> --algorithm-name <algorithm_name> [options]
```

**Options**: Same as the common Java command options, with `--dest-schema-path` being particularly relevant for encoding operations.

For local multi-output encoding, `--source-dest-mappings <json-file>` replaces both `--source-path` and `--dest-path`.
The file contains an array of mappings, and Hotvect processes them sequentially in one Java process so decoder, encoder,
and feature-dependency initialization happens once:

```json
[
  {"sources": ["data/dt=2000-02-15"], "dest": "encoded/dt=2000-02-15"},
  {"sources": ["data/dt=2000-02-16"], "dest": "encoded/dt=2000-02-16"}
]
```

Each mapping requires a non-empty `sources` array and a unique `dest`. The option is local-only and cannot be combined
with `--source-path`, `--dest-path`, or `--sagemaker`. `--dest-schema-path` remains one shared schema-description output
for the encode invocation.

### 4. `predict`

**Description**: Generate model predictions on test/validation data. Local single-algorithm mode takes a parameter
source directory or ZIP package when needed; fixed-composition mode selects each parameter archive in its composition
document; and EMS mode selects parameters from EMS. Output includes prediction scores and can be used for evaluation or
serving.

**SageMaker**: One-shot mode (`--sagemaker`) supports direct, fixed-composition, and EMS prediction. See
[SageMaker one-shot mode](#sagemaker-one-shot-mode-auditpredictevaluateencodeperformance-test).

**Usage**:

```bash
hv algorithm predict --algorithm-jar <path_to_jar> --algorithm-name <algorithm_name> [options]
```

To run one fixed composite graph without EMS assignment, put the selected artifacts and slot bindings in a local
composition document:

```bash
hv algorithm predict \
  --composition composition.json \
  --source-path requests.jsonl \
  --dest-path predictions
```

```json
{
  "root": "product-ranker@1.2.3",
  "algorithms": {
    "product-ranker@1.2.3": {
      "jar_uri": "file:///artifacts/product-ranker.jar",
      "parameter": {
        "uri": "file:///artifacts/ranker-p42.zip"
      }
    },
    "feature-encoder@2.0.0": {
      "jar_uri": "s3://example-bucket/feature-encoder.jar"
    }
  },
  "slot_bindings": {
    "feature-encoder-slot": "feature-encoder@2.0.0"
  }
}
```

`root` names a catalog algorithm, and each catalog key is an exact `algorithm-name@version`. A catalog entry
selects one JAR and, optionally, one parameter archive; Hotvect reads the parameter identity from
`algorithm-parameters.json` inside that archive. Each `slot_bindings` entry selects the one algorithm for the
slot-backed dependency with that same name. For example,
`feature-encoder-slot` must be declared as `"feature-encoder-slot": {"scope": "slot"}` in a reachable definition.
A slot declared `"optional": true` may be omitted from `slot_bindings`, which leaves it unbound; every other reachable
slot must be bound.
Private and static shared dependencies remain declarations inside their owning JARs. The document accepts `file://`
and `s3://` artifact URIs and rejects missing, unknown, unused, ambiguous, or cyclic bindings. For SageMaker execution,
Hotvect uploads local artifacts and stages a rewritten immutable document containing S3 URIs. It deliberately has no
EMS state, salt, shards, variants, or assignment key. Use repeatable `--domain-model-jar` when its artifacts need
application-owned domain classes.

An optional `root_definition` object supplies the full effective root definition, including decoder settings and
private dependency overrides. Its algorithm name and version must match `root`; otherwise preparation fails. When
omitted, the runtime uses the definition packaged in the root JAR.

Training pipelines accept the same `FixedCompositionSource` and `EmsSnapshotSource` objects as offline tasks,
through `AlgorithmPipelineContext.algorithm_source`. The `train` command exposes the same `--composition`,
`--ems-slot`, `--ems-state`, `--assignment-key-json-pointer`, and repeatable `--domain-model-jar` flags as `predict`.
Supply the normal complete composition or pinned EMS snapshot;
there is no separate dependency-document format. Each prediction or performance-test invocation binds its own
pipeline JAR, freshly materialized parameters, and effective definition as the root. The source supplies the reachable
external dependencies. This also applies when a private child explicitly enables its own scoring.

With a fixed composition, the explicit pipeline root replaces the document's root and only its reachable catalog and
slot bindings are used. The original document is unchanged; prediction metadata records the resulting canonical
composition, including the effective root definition. With an EMS snapshot, the pipeline root replaces root-slot
selection for this run; dependency slots retain their pinned per-record assignment using the supplied JSON pointer.
This is evaluation of the newly trained root, not replay of the snapshot's original root variants.

```python
from pathlib import Path
from hotvect.offline.task import FixedCompositionSource, EmsSnapshotSource
from hotvect.pyhotvect import AlgorithmPipelineContext

context = AlgorithmPipelineContext(
    algorithm_jar_path=Path("product-ranker.jar"),
    data_base_path=Path("data"),
    metadata_base_path=Path("metadata"),
    output_base_path=Path("output"),
    algorithm_source=FixedCompositionSource(
        Path("composition.json"),
        domain_model_jars=(Path("product-domain.jar"),),
    ),
)

# Alternatively, use a captured EMS state and its existing dependency routing.
context = context._replace(algorithm_source=EmsSnapshotSource(
    root_slot="product-ranking",
    state_path=Path("ems-state.json"),
    assignment_key_json_pointer="/shared/customer_id",
    domain_model_jars=(Path("product-domain.jar"),),
))
```

SageMaker training and prediction use `hotvect_offline_source_manifest_s3_uri`. The manifest contains the root JAR
URI and effective definition, together with its fixed composition or EMS snapshot when supplied. Direct training uses
`source.kind: direct`; composed training binds that direct descriptor under `source.root`. Local artifact files and
domain-model JARs are uploaded once, while existing S3 artifact URIs pass through unchanged. The worker uses the root
from this manifest and binds freshly trained parameters for scoring. `pipeline.json` carries execution settings.
Algorithm artifacts belong in the source document; use `domain_model_jars` for shared domain classes. Composed pipeline
execution rejects `additional_jar_files`.

`s3_uri_algorithm_jar` and `s3_uri_algorithm_definition` are deprecated training inputs. Existing jobs still work and
emit a deprecation warning. New submissions targeting Hotvect >=11.4.0 on v11 or >=12.2.0 on v12 emit only the source
manifest contract; an existing root JAR URI supplied through the deprecated field is preserved in that manifest.
Direct jobs targeting older images retain the old transport with a warning. A job cannot combine the new manifest
hyperparameter with the deprecated root fields.

For example, a training manifest with a fixed composition is:

```json
{
  "schema_version": 1,
  "source": {
    "kind": "fixed",
    "composition_s3_uri": "s3://example-bucket/run/composition.json",
    "domain_model_jar_s3_uris": [],
    "root": {
      "kind": "direct",
      "algorithm_jar_s3_uri": "s3://example-bucket/ranker.jar",
      "algorithm_definition": {"algorithm_name": "ranker", "algorithm_version": "1"},
      "domain_model_jar_s3_uris": []
    }
  }
}
```

Fixed compositions support encoding, audit, prediction, and performance testing in v12. Encoding and audit bind the effective
root definition without constructing the untrained root model. Prepared shared children use their own selected
parameter directories; root overrides are preserved in the saved composition's `root_definition`.
EMS snapshots support prediction and performance testing. Slot-dependent EMS encoding/audit, composed state
generation, and combining an EMS snapshot with independently prepared shared parameters are rejected before work
starts. Use a fixed composition for independently prepared shared children.

Composed SageMaker training requires a versioned image >= 11.2.6 on v11 or >= 12.2.0 on v12. The executor checks
the release line before opening AWS clients or uploading artifacts; older or unknown release lines and unversioned
tags such as `latest` are rejected.

To reproduce EMS routing over an offline data set, first capture the active state from the configured EMS endpoint:

```bash
hv exp snapshot export \
  --root-slot product-ranking \
  --output ems-snapshot.json
```

Then pass that pinned document to prediction together with the record's real assignment key:

```bash
hv algorithm predict \
  --ems-slot product-ranking \
  --ems-state ems-snapshot.json \
  --assignment-key-json-pointer /shared/user_id \
  --source-path requests.jsonl \
  --dest-path predictions
```

`hv exp snapshot export` uses the normal configured EMS endpoint, token-provider command, and timeouts. It recursively
discovers every reachable slot using the same artifact and graph rules as prediction, records the canonical active
slot payloads, and atomically creates a strict document. Its provenance records the source URI, requested root,
capture timestamps, and that slot/algorithm reads are independently fetched rather than a provider-side transaction.
Shared children are discovered by exact algorithm identity, without creating or assigning a child slot. Every state
document includes an `algorithms` map keyed by `name@version` with the child's selected JAR/parameter metadata
(`{}` when none are required), alongside `slots`. A missing shared entry fails offline preparation; prediction does
not consult live EMS or use a parent-bundled child.
Current-state capture does not provide `--as-of`; use `hv exp history export` for a historical period. `--as-of` is not
available.

`hv algorithm predict` never calls EMS, reads EMS configuration, or needs EMS credentials. It consumes only the
pinned `--ems-state` document, records its URI and SHA-256 in prediction metadata, and performs assignment and
invocation per record. Local and one-shot SageMaker prediction support Ranker, BulkScorer, TopK,
ThemedTopK, MultiThemedTopK, Search and InteractiveSearch. Variants of one root slot must expose the same
resolved invocation contract. For SageMaker execution, Hotvect uploads local artifacts and stages a rewritten immutable snapshot containing
S3 URIs. The active-state option `--ems-state` is mutually exclusive with direct algorithm and parameter options.
To fix a candidate root against historical dependencies, use [historical replay](#historical-replay-and-backtests).
Use repeatable `--domain-model-jar`
options when captured artifacts share application-owned domain classes. The document must contain exactly the slots
reachable from the requested root—no missing or unrelated slots—and capture provenance, when present, must name that
same root. A hand-authored synthetic state document follows the same strict format and can be used for tests or
hypothetical configurations. Prediction metadata orders `ems_compositions` deterministically by runtime identity and
the complete EMS selection, so equivalent results do not vary with concurrent-map iteration order. Each entry contains
`record_count` and a canonical `selection` object (`rootSlot`, `runtimeId`, `assignments`), using the same nested field
names as recorded serving selections.

**Options**: Same as the common Java command options (see Common Options section below).

**Additional Options**:
- `--composition`: Select one fixed composite graph from a strict local document containing `root`, `algorithms`, and
  `slot_bindings`; artifact and parameter selections belong in that document. It is mutually exclusive with EMS and
  local root-algorithm options.
- `--ems-slot`: Select the root slot in an active-state snapshot or historical export.
- `--ems-state`: Read a pinned active-state snapshot. For a period, supply `--ems-history` and the request-time pointer instead.
- `--assignment-key-json-pointer`: Locate each input record's EMS assignment key.
- `--domain-model-jar`: Add a parent-loaded domain-model JAR for direct, EMS, or fixed-composition artifacts; repeat
  as needed.
- `--log-features`: Enable feature logging during prediction for debugging composite algorithms (optional; v10+).
- `--include-feature-store-responses`: Include feature-store responses in output rows under
  `additional_properties.__feature_store_responses`. Use it for a small debug sample, not routine backtests.

Ranking output stays in request-action order and records final position in each result's `rank`; TopK output follows
the returned decision order. See [Ranking and prediction contracts](../ranking-and-prediction-contracts/index.md) for
the exact JSON schema, metadata precedence, and adapter rules.

#### Historical replay and backtests

Both `hv algorithm predict` and the Java `predict` worker accept a historical source:

```bash
hv algorithm predict --ems-slot search --ems-history ./ems-history.json \
  --request-time-json-pointer /occurred_at --assignment-key-json-pointer /customer_id \
  --debug-data-json-pointer /metadata/debug \
  --source-path ./requests --dest-path ./predictions --metadata-path ./metadata
```

Export with `hv exp history export`. Replay prefers prepared logged selections; otherwise it uses the configuration
effective at the request timestamp and recorded variants or the optional assignment key. Predictions mark estimates;
metadata counts estimated and skipped rows. Java uses `--source` and `--dest` for the corresponding paths.
Add `--domain-model-jar` for shared application classes. Python uses
`EmsHistorySource(root_slot, history_path, request_time_json_pointer, debug_data_json_pointer=...,
assignment_key_json_pointer=...)`. Run `hv algorithm evaluate` on predictions for a local backtest; the scheduled worker
also groups by selection and publishes a period report. See the
[slot guide](../../guides/slot-evaluation/index.md) for coverage and preparation details.

An optional `root=DirectAlgorithmSource(...)` binds a candidate instead of replaying the logged root.
The CLI equivalent is `--algorithm-jar`, `--algorithm-name`, optional `--parameter-path` and `--algorithm-override`
alongside the history options. Historical dependencies still resolve from the file; root/private replacements are
intentional and are not counted as estimation. Outputs use `candidate_selection`, `recorded_selection` and
`historical_prediction` counters. See [candidate historical prediction](../../guides/slot-evaluation/index.md#test-a-candidate-in-the-historical-environment).

`hv exp history export` accepts repeatable `--algorithm-jar` with `--algorithm-name` and optional `--algorithm-override`
to discover additional candidate dependencies. Export retains the original EMS root history. `train` and `backtest`
also accept `--ems-slot`, `--ems-history`, `--request-time-json-pointer`, `--assignment-key-json-pointer`, and
`--debug-data-json-pointer`; each scoring invocation binds its current candidate parameters. Shared training encoding
still uses parameter-store preparation, and slot-dependent encoding/audit still requires a fixed composition.

### 5. `evaluate`

**Description**: Calculate quality metrics from prediction results. The evaluator computes offline metrics and derives
online dimensions only when that dimension is complete across the scored rows.

**Usage**:

```bash
hv algorithm evaluate --source-path <predictions_file> --dest-path <evaluation_output> [options]
```

**Options**:

- `--source-path`: **(required)** Path to the prediction results. This can be a single prediction file, or a prediction directory containing supported text outputs such as `part-*`, `part-*.gz`, `shard_*.jsonl`, `*.json`, `*.jsonl`, `*.ndjson`, `*.json.gz`, or `*.jsonl.gz`. Common sidecars such as `_metadata.json` and hidden/underscore files are ignored; matching files are parsed directly during evaluation, so malformed matching files fail the run.
- `--dest-path`: **(required)** Path where the evaluation metrics will be saved as JSON.
- `--algorithm-jar` and `--algorithm-name` together select the algorithm whose evaluation to run.
  Supply `--algorithm-override` to apply the same evaluation override as a train or backtest run.
  With predictions alone, local evaluation runs the default built-ins.
- For `--sagemaker`, pass the JAR and algorithm name and use `--source-s3-uri` for the saved predictions.
  Algorithm-declared metrics require a Hotvect worker image tagged 11.6.0 or later on v11, or 12.2.0 or later on v12.
  Standard evaluation on saved predictions keeps its existing image requirements.

**Example**:

```bash
hv algorithm evaluate --source-path predictions --dest-path evaluation_results.json
```

### 6. `train`

**Description**: Train a machine learning model using the hotvect pipeline. Orchestrates the complete ML training pipeline including data encoding, model training, and output generation using AlgorithmPipeline.

**Usage**:

```bash
hv algorithm train --algorithm-name <algorithm_name> --data-base-dir <data_dir> --output-base-dir <output_dir> --algorithm-jar <jar_path> --training-cutoff-time <timestamp> [options]
```

**Required Options**:

- `--algorithm-name`: Name of the algorithm to train.
- `--data-base-dir`: Base directory containing training data (**required for local execution**).
- `--output-base-dir`: Base directory where training outputs will be saved.
- `--algorithm-jar`: Path to the JAR file containing the algorithm implementation.
- `--training-cutoff-time`: ISO date (UTC midnight) or timezone-aware ISO-8601 training cutoff (for example, `2000-09-24T10:05:00Z`).

**Optional Options**:

- `--parameter-store`: S3 parameter discovery prefix; defaults to top-level `parameter_store` in the shared
  Hotvect config. Local and SageMaker workers resolve compatible parameters themselves, without scheduler state or a
  preselected ZIP. Missing shared dependencies fail instead of being trained by the parent. This mode uses the
  definition's required validation before publication and cannot be combined with package-cache CLI options.
- `--publish`: Publish new root/shared parameters to the store after configured evaluation. Without this option,
  newly produced parameters stay in the local/job output location; configuring a store alone permits reads, not writes.
- `--retrain`: Retrain the requested root even if compatible parameters exist. Private children still reuse or train as needed.
- `--domain-model-jar`: Common domain-contract JAR for independently loaded children; repeat for multiple JARs.
- `--algorithm-override`: Path to JSON file containing algorithm configuration overrides. Ordinary object fields merge recursively, scalars/arrays replace, `null` deletes a field, and `dependencies.<child>` may only target declared children.
- `--composition`: Complete manual composition JSON, using the same format as `predict`, supplying external
  dependencies for pipeline prediction and performance testing. Mutually exclusive with EMS options.
- `--ems-slot`, `--ems-state`, `--assignment-key-json-pointer`: Select a pinned EMS snapshot and per-record dependency
  assignment, using the same values as `predict`. All three options are required together.
- `--domain-model-jar`: Shared domain-model JAR, repeatable. Training requires `--composition` or `--ems-slot` with it.
- `--extra-jvm-args`: Additional JVM arguments for training, comma-separated (for example,
  `"-XX:MaxRAMPercentage=80,-XX:+UseG1GC"`). Choose one heap cap only: `-Xmx...` or
  `-XX:MaxRAMPercentage=...`.
- `--max-threads`: Max threads for hotvect encode/predict (0 = don't pass; JAR decides). Standalone `hv algorithm performance-test` uses a different default when omitted; see [Common Options](#common-options).
- `--cache`: Enable Hotvect pipeline caching (local path or `s3://...`).
- `--cache-scope`: Cache key scope across algorithm versions (`major|minor|patch|hyperparam`, default: `hyperparam`).
- `--cache-refresh`: Ignore cache reads and write fresh run-level cache results. Requires an effective `cache_base_dir` and effective cache mode `run`.
- `--sagemaker`: Execute training remotely on SageMaker (submits job and returns immediately).
- `--sagemaker-job-prefix`: **(required for remote execution)** Valid SageMaker TrainingJobName prefix (no sanitization; invalid values error).
- `--sagemaker-config`: Path to SageMaker training job definition JSON. Supplying it also activates remote SageMaker
  execution, even without `--sagemaker`.
- `--role-arn`: SageMaker job execution role ARN (CreateTrainingJob.RoleArn) (required for template-free mode).
- `--assume-role-arn`: AWS role ARN to assume for SageMaker submission (optional; defaults to using current AWS credentials).
- `--s3-output-base`: S3 base prefix used in template-free SageMaker mode (`OutputDataConfig.S3OutputPath`).
- `--instance-type`: Primary instance type used in template-free SageMaker mode (`ResourceConfig.InstanceType`). For ordered capacity fallback, use `HotvectSubmissionOptions.PreferredInstanceTypes` in the SageMaker job definition.
- `--volume-gb`: Override EBS volume size in GB (`ResourceConfig.VolumeSizeInGB`, default 30 if missing).
- `--max-runtime-seconds`: Override max runtime seconds (`StoppingCondition.MaxRuntimeInSeconds`, default 86400 if missing).
- `--training-image`: Training image override (`AlgorithmSpecification.TrainingImage`). This is the highest-precedence image setting. Declare the normal image in the algorithm's top-level `training_container`; native `sagemaker_training_job_definition.AlgorithmSpecification.TrainingImage` overrides it.
- `--auto-attach-data`: Auto-populate `InputDataConfig` channels from algorithm dependencies (SageMaker mode).
- `--auto-attach-data-default-s3-base` supplies `<base>/<data_prefix>/` for an input that omits `uri`.
- `--auto-attach-data-environment` selects the exact, case-sensitive key in each input `uri` map and in
  `prediction_spec.output_uri` maps. The default is `production`. A missing key is an error even when a base is supplied.
- `--performance-test-samples`: Pin pipeline perf-test sample size for comparability (passes `--samples` to Java perf-test).
- `--performance-test-sample-pool-size`: Pin the decoded replay pool separately from measured executions. Use it with
  `--performance-test-samples` for comparable pipeline performance tests.

**Target semantics**:

- `--target parameters`: stop after packaging predict parameters
- `--target evaluate`: use `test_data_spec`, write the hv-managed `prediction/` artifact, then evaluate/perf/audit
- `--target predict`: require `prediction_spec`, read prediction input from that spec, and publish the prediction
  artifact to `prediction_spec.output_uri`

Composition and EMS options work with local and SageMaker training. `--algorithm-name` and `--algorithm-jar` still
select the root being trained, and `--algorithm-override` still configures it. At scoring time, the pipeline binds that
root's effective definition and freshly materialized parameters. The source supplies its reachable external
dependencies; EMS dependency slots retain per-record assignment. SageMaker stages the source and domain-model JARs
through the standard offline-source manifest. Fixed sources also support slot-dependent encoding in v12; EMS
sources supply scoring dependencies. The same stage restrictions as one-shot execution apply.

When `--target predict` is used:

- Hotvect does **not** fall back to `test_data_spec`
- the final prediction artifact does **not** live under the normal hv-managed `prediction/` path
- metadata and `result.json` still live under the normal hv-managed output directory
- unlabeled prediction output may omit `reward`; downstream consumers must treat `reward` as optional instead of
  assuming a default value
- if `prediction_spec.output_uri` points at S3, the destination prefix must be empty before publish; Hotvect fails
  instead of merging with existing objects
- when `--sagemaker` is used with `--target predict`, `prediction_spec.output_uri` must resolve to an `s3://...`
  destination; local output paths are rejected before submission
- each environment map in `prediction_spec.uri` or `prediction_spec.output_uri` must contain the selected key exactly

**Example**:

```bash
hv algorithm train --algorithm-name example-document-ranker \
         --data-base-dir /path/to/training/data \
         --output-base-dir /path/to/output \
         --algorithm-jar /path/to/algorithm.jar \
         --training-cutoff-time 2000-01-15T00:00:00Z \
         --algorithm-override /path/to/override.json \
         --extra-jvm-args "-XX:MaxRAMPercentage=80,-XX:+UseG1GC"
```

**Training with a manual composition**:

```bash
hv algorithm train --algorithm-name product-ranker \
         --algorithm-jar product-ranker.jar \
         --data-base-dir data --output-base-dir output \
         --training-cutoff-time 2000-10-15T00:00:00Z \
         --composition composition.json \
         --domain-model-jar product-domain.jar
```

For a pinned EMS snapshot, replace `--composition composition.json` with
`--ems-slot product-ranking --ems-state ems-state.json --assignment-key-json-pointer /shared/customer_id`.

**SageMaker Example** (submits and returns):

```bash
hv algorithm train --algorithm-name example-document-ranker \
         --algorithm-jar /path/to/algorithm.jar \
         --training-cutoff-time 2000-01-15T00:00:00Z \
         --sagemaker \
         --sagemaker-job-prefix exp-rerank \
         --auto-attach-data \
         --auto-attach-data-default-s3-base s3://example-bucket/tables/ \
         --performance-test-samples 200000
```

**Explicit Inference Example** (`prediction_spec` required):

```bash
hv algorithm train --algorithm-name example-document-ranker \
         --data-base-dir /path/to/data \
         --output-base-dir /path/to/output \
         --algorithm-jar /path/to/algorithm.jar \
         --training-cutoff-time 2000-01-15T00:00:00Z \
         --target predict
```

That command only works when the algorithm definition (or override file) includes a `prediction_spec` with both:

- the prediction input data specification
- the final `output_uri` for the generated prediction artifact

If either `prediction_spec.uri` or `prediction_spec.output_uri` is an environment map, it must contain the exact
`--auto-attach-data-environment` key.

**Algorithm Override File Example**:

```json
{
    "hyperparameter_version": "1day",
    "hotvect_execution_parameters": {},
    "dependencies": {
        "example-child": {
            "number_of_training_days": 1
        }
    }
}
```

Override notes:

- `dependencies` is a child-override map keyed by existing child algorithm names.
- Unknown child names fail fast.
- Overriding one child preserves unspecified siblings.
- `null` deletes a field from the effective definition.

### 7. `backtest`

**Description**: Run backtest on git references to compare algorithm performance across different versions or configurations. SageMaker backtests submit normal jobs without waiting for their completion; `--prewarm` submits and waits for all cache-prewarm jobs before normal job submission.

**Usage**:

```bash
hv algorithm backtest (--git-reference <git_ref> | --backtest-config <config_file>) --algo-repo-url <repo_url> --data-base-dir <data_dir> --output-base-dir <output_dir> --scratch-dir <scratch_dir> --training-cutoff-time <timestamp> [options]
```

**Required Options**:

- `--git-reference`: Git reference (branch/commit) to test. Can be specified multiple times for multiple references.
- `--backtest-config`: Alternative to `--git-reference`, path to JSON file containing list of git references and their overrides.
- `--algo-repo-url`: Git repository URL for the algorithm.
- `--data-base-dir`: Base directory containing training and test data (required for local execution, optional for SageMaker - data comes from S3 channels in SageMaker config).
- `--output-base-dir`: Base directory where backtest results and submission metadata will be saved (**required for both local and SageMaker execution**).
- `--scratch-dir`: Directory for temporary files like JARs and working data during backtest execution.
- `--training-cutoff-time`: Timezone-aware training cutoff timestamp (e.g., `2000-01-04T00:00:00Z`).

**Optional Options**:

- `--algorithm-override`: Path to JSON file containing algorithm configuration overrides (repeatable). If one override is provided, it applies to all git references. If multiple are provided, they apply to git references in order. Overrides use the same patch semantics as `hv algorithm train`.
- `--algorithm-override-reason`: Human-readable reason recorded for the corresponding `--algorithm-override`
  (repeatable). Requires `--algorithm-override`; supplying it alone exits with status 2. If one reason accompanies a
  single override that applies to multiple git references, the same reason is recorded for all of them.
- `--number-of-runs`: Number of consecutive historical test dates to run per Git reference, ending at
  `--training-cutoff-time` (default: 1).
- `--extra-jvm-args`: Additional JVM arguments, comma-separated (for example,
  `"-XX:MaxRAMPercentage=80,-XX:+UseG1GC"`). Choose one heap cap only: `-Xmx...` or
  `-XX:MaxRAMPercentage=...`.
- `--sagemaker`: Execute backtest remotely on SageMaker (submits jobs and returns immediately).
- `--sagemaker-job-prefix`: **(required for remote execution)** Valid SageMaker TrainingJobName prefix (no sanitization; invalid values error).
- `--sagemaker-config`: Path to JSON file containing SageMaker training job configuration. Supplying it also activates
  remote SageMaker execution, even without `--sagemaker`.
- `--role-arn`: SageMaker job execution role ARN (CreateTrainingJob.RoleArn) (required for template-free mode).
- `--assume-role-arn`: AWS role ARN to assume for SageMaker submission (optional; defaults to using current AWS credentials).
- `--s3-output-base`: S3 base prefix used in template-free SageMaker mode (`OutputDataConfig.S3OutputPath`).
- `--instance-type`: Primary instance type used in template-free SageMaker mode (`ResourceConfig.InstanceType`). For ordered capacity fallback, use `HotvectSubmissionOptions.PreferredInstanceTypes` in the SageMaker job definition.
- `--volume-gb`: Override EBS volume size in GB (`ResourceConfig.VolumeSizeInGB`, default 30 if missing).
- `--max-runtime-seconds`: Override max runtime seconds (`StoppingCondition.MaxRuntimeInSeconds`, default 86400 if missing).
- `--training-image`: Training image override (`AlgorithmSpecification.TrainingImage`). This is the highest-precedence image setting. Declare the normal image in the algorithm's top-level `training_container`; native `sagemaker_training_job_definition.AlgorithmSpecification.TrainingImage` overrides it.
- `--n-process`: Number of parallel processes for local execution (default: 1).
- `--max-threads-per-process`: Maximum threads per process for local execution (default: auto-calculated).
- `--clean`: Clean output directories before starting backtest.
- `--no-performance-test`: Disable system performance testing.
- `--parameter-store`, `--publish`, `--retrain`, `--domain-model-jar`: Same parameter reuse, optional publication,
  root retraining and common-contract settings as `train`. Each backtest still runs evaluation when reusing parameters.
- `--cache`: Enable Hotvect pipeline caching (local path or `s3://...`). Use `s3://...` for SageMaker runs.
- `--cache-scope`: Cache key scope across algorithm versions (`major|minor|patch|hyperparam`, default: `hyperparam`).
- `--cache-refresh`: Ignore cache reads and write fresh run-level cache results. Requires an effective `cache_base_dir` and effective cache mode `run`.
- `--prewarm`: Pre-populate the encode partition cache before normal backtest jobs are submitted. This is available only
  for remote SageMaker backtests. Without an explicit count, Hotvect automatically selects the minimum required
  compatible encoding-parameter contexts, submits every planned one-instance `encode-cache` job together, then waits
  before submitting the normal backtest. Requires an `s3://` `--cache`; not supported with `--cache-refresh`.
- `--prewarm-instance-count <n>`: Number of one-instance prewarm jobs available per git reference. Requires `--prewarm`. A
  count below the required compatible contexts fails before submission; a larger count may use additional compatible
  contexts. Hotvect submits every planned job together.
- `--prewarm-instance-type`: SageMaker instance type for encode partition cache prewarm jobs. Requires `--prewarm`.
  It replaces any configured prewarm `PreferredInstanceTypes` list; prewarm uses that type only.
- `--performance-test-samples`: Pin pipeline perf-test sample size for comparability (passes `--samples` to Java perf-test).
- `--performance-test-sample-pool-size`: Pin the decoded replay pool separately from measured executions. Use it with
  `--performance-test-samples` when system-performance results must be comparable.
- `--auto-attach-data-default-s3-base` supplies `<base>/<data_prefix>/` for an input that omits `uri`. SageMaker backtests auto-attach inputs.
- `--auto-attach-data-environment` selects the exact, case-sensitive key in each input `uri` map. The default is `production`. A missing key is an error even when a base is supplied.

**SageMaker submission metadata**:

When SageMaker mode is enabled, each `hv algorithm backtest` invocation writes local submission metadata under:

```text
<output-base-dir>/meta/_backtest_submissions/<run_id>/
  backtest_submission_manifest.json
  backtest_submission_status.json
```

Each run gets its own `<run_id>`, so repeated backtests do not overwrite prior submission records. `backtest_submission_status.json` is a submission-time snapshot, not a live SageMaker polling result.

**Examples**:

**Basic Local Backtest**:
```bash
hv algorithm backtest --git-reference main --git-reference feature-branch \
           --algo-repo-url https://github.com/example-org/example-algorithm.git \
           --data-base-dir /path/to/data \
           --output-base-dir /path/to/output \
           --scratch-dir /tmp/backtest \
           --training-cutoff-time 2000-01-04T00:00:00Z \
           --n-process 4
```

**SageMaker Backtest**:
```bash
hv algorithm backtest --git-reference main \
           --algo-repo-url https://github.com/example-org/example-algorithm.git \
           --output-base-dir /path/to/output \
           --scratch-dir /tmp/backtest \
           --training-cutoff-time 2000-01-04T00:00:00Z \
           --sagemaker \
           --sagemaker-job-prefix example-backtest \
           --sagemaker-config sagemaker-config.json \
           --role-arn arn:aws:iam::123456789012:role/sagemaker-execution-role
```

**Backtest with S3 Cache (recommended for SageMaker)**:
```bash
hv algorithm backtest --git-reference main \
           --algo-repo-url https://github.com/example-org/example-algorithm.git \
           --output-base-dir /path/to/output \
           --scratch-dir /tmp/backtest \
           --training-cutoff-time 2000-01-04T00:00:00Z \
           --sagemaker \
           --sagemaker-job-prefix example-cache-backtest \
           --sagemaker-config sagemaker-config.json \
           --auto-attach-data-default-s3-base s3://example-bucket/tables/ \
           --cache s3://example-bucket/hotvect-cache/ \
           --cache-scope hyperparam
```

**SageMaker Backtest with Encode Partition Prewarm**:
```bash
hv algorithm backtest --git-reference main \
           --algo-repo-url https://github.com/example-org/example-algorithm.git \
           --output-base-dir /path/to/output \
           --scratch-dir /tmp/backtest \
           --training-cutoff-time 2000-08-05T00:00:00Z \
           --sagemaker-config sagemaker-config.json \
           --auto-attach-data-default-s3-base s3://example-bucket/tables/ \
           --cache s3://example-bucket/hotvect-cache/ \
           --cache-scope hyperparam \
           --prewarm
```

**Backtest with Local Cache (local execution only)**:
```bash
hv algorithm backtest --git-reference main \
           --algo-repo-url https://github.com/example-org/example-algorithm.git \
           --data-base-dir /path/to/data \
           --output-base-dir /path/to/output \
           --scratch-dir /tmp/backtest \
           --training-cutoff-time 2000-01-04T00:00:00Z \
           --cache /tmp/hv-cache \
           --cache-scope hyperparam
```

**Config File Approach**:
```bash
hv algorithm backtest --backtest-config backtest-refs.json \
           --algo-repo-url https://github.com/example-org/example-algorithm.git \
           --data-base-dir /path/to/data \
           --output-base-dir /path/to/output \
           --scratch-dir /tmp/backtest \
           --training-cutoff-time 2000-01-04T00:00:00Z
```

**Backtest Configuration File Example** (`backtest-refs.json`):
```json
[
    {
        "git_reference": "main",
        "algorithm_definition_override": null
    },
    {
        "git_reference": "feature-branch",
        "algorithm_definition_override": {
            "hyperparameter_version": "experimental",
            "dependencies": {
                "example-child": {
                    "learning_rate": 0.01
                }
            }
        }
    }
]
```

**SageMaker Configuration File Example** (`sagemaker-config.json`):
```json
{
    "TrainingJobName": "algorithm-backtest",
    "AlgorithmSpecification": {
        "TrainingInputMode": "FastFile",
        "TrainingImage": "123456789012.dkr.ecr.region.amazonaws.com/algorithm:latest"
    },
    "InputDataConfig": [
        {
            "ChannelName": "training",
            "DataSource": {
                "S3DataSource": {
                    "S3DataType": "S3Prefix",
                    "S3Uri": "s3://example-bucket/training-data/"
                }
            },
            "InputMode": "FastFile"
        }
    ],
    "OutputDataConfig": {
        "S3OutputPath": "s3://example-bucket/backtest-output/"
    },
    "ResourceConfig": {
        "InstanceType": "ml.m5.2xlarge",
        "InstanceCount": 1,
        "VolumeSizeInGB": 30
    },
    "HotvectSubmissionOptions": {
        "PreferredInstanceTypes": [
            "ml.m5.2xlarge",
            "ml.r6i.2xlarge"
        ]
    },
    "RoleArn": "arn:aws:iam::123456789012:role/sagemaker-execution-role",
    "StoppingCondition": {
        "MaxRuntimeInSeconds": 86400
    }
}
```

`HotvectSubmissionOptions.PreferredInstanceTypes` is optional. Omit it when you want a single fixed `ResourceConfig.InstanceType`.

### 8. `generate-state`

**Description**: Generate legacy state using `StateGeneratorFactory` / `StateGenerator.apply(sourceFiles, destination)`.
The definition must declare `snapshot_generator_factory_classname`. Source parsing retains the legacy JSON object,
JSON array, and comma-separated forms. The command does not accept a structured snapshot request.

**Usage**:

```bash
hv algorithm generate-state --algorithm-jar <path_to_jar> --algorithm-name <algorithm_name> --source-path <sources> --dest-path <destination> [options]
```

**Options**: Same as the common Java command options (see Common Options section below).

**Example**:

```bash
hv algorithm generate-state --algorithm-jar my_algorithm.jar --algorithm-name example-state --source-path '{"records":["input.jsonl"]}' --dest-path state.bin
```

### `generate-snapshot`

Generate a complete snapshot from a frozen request:

```bash
hv algorithm generate-snapshot --algorithm-jar my_algorithm.jar --algorithm-name example-state --request snapshot.json
```

The request must contain logical `training_cutoff_time`, resolved `sources`, and `destination_dir`. Snapshot requests omit `base_training_cutoff_time`. A deprecated `StateGeneratorFactory`
receives only the request's source files and destination; factories implementing neither SPI fail.
Source and destination options cannot be combined with `--request`.
Both generation commands read `generator_runtime` from the definition after applying `--algorithm-override`. Without it, generation runs in the local JVM with its normal options. With `"generator_runtime": "spark"`, it runs on the configured Databricks JAR task, including when all its inputs are files. `--additional-jars base.jar,domain.jar` adds JARs to either runner's classpath.

For Spark generation, install `hotvect[databricks]` and set the shared Hotvect configuration's `databricks.job_id` and `databricks.volume_root`. The job runs `com.hotvect.spark.SparkStateGeneration`. The command waits for the run and retrieves the generated files in the request's `destination_dir` and the report in `--metadata-path`. JVM passthrough options apply to local execution.

The [Spark state generation guide](../../guides/spark-state-generation/index.md) gives the JAR task parameters,
access requirements and a table-backed request example.

Only the existing `hv generate-state` has a deprecated top-level alias; new generation commands use `hv algorithm`.

The Java equivalents use `generate-state --source ... --dest ...` and `generate-snapshot --request snapshot.json`,
with common `--algorithm-jar`, `--algorithm-definition`, `--additional-jars`, and `--metadata-path` options.
Pipeline snapshot generation uses `generate-snapshot`, while its existing `generate-state` stage metadata,
cache paths, and execution-parameter keys remain unchanged.

### `generate-patch` (incremental support only)

```bash
hv algorithm generate-patch --algorithm-jar my_algorithm.jar --algorithm-name example-state --request patch.json
```

Requires `patch_generator_factory_classname` implementing `PatchGeneratorFactory` or `SparkPatchGeneratorFactory`. The request must contain
`base_training_cutoff_time < training_cutoff_time`, alongside the same `sources` and `destination_dir` as a snapshot request. `generate-patch` rejects snapshot/legacy SPIs and snapshot
requests; `generate-snapshot` rejects patches. Neither new command has a top-level alias.

Java uses `generate-patch --request patch.json` with the common algorithm JAR/definition options.
The pipeline selects `generate-patch` for patch artifacts, keeping the existing `generate-state` stage,
cache and JVM execution keys. Generation does not load predecessor payloads.

### `serve`

**Description**: Serve the **full algorithm** over HTTP for local debugging. This runs the Java algorithm runtime, so
request decoding, feature extraction, algorithm wiring, and output formatting happen in the JVM. It does not reproduce
the containing application's request adapter or operational behavior. Both headless and UI modes use
`hotvect-algorithm-demo`, which owns the local HTTP lifecycle and offline example execution.

**Usage**:

```bash
hv algorithm serve --algorithm-jar <path_to_jar> --algorithm-name <algorithm_name> --parameter-path <parameter-source-or.zip> --port <port> [options]
hv algorithm serve --local-runtime-config <local_runtimes.json> --port <port> [options]
hv algorithm serve --composition <composition.json> [--domain-model-jar <domain.jar>] --port <port> [options]
```

**Required Options**:
- `--port`: Port to bind to (required; must be non-zero).

**Required in single-runtime local mode**:
- `--algorithm-jar`: Path to the algorithm JAR.
- `--algorithm-name`: Algorithm name (matches algorithm definition).
- `--parameter-path`: Path to the parameter source directory or ZIP package from training.

**Alternative local runtime config**:
- `--local-runtime-config`: Path to a JSON file with one or more local runtimes. Each runtime entry uses `algorithm_jar`, `algorithm_name`, optional `algorithm_override`, and `parameter_path`.
- `--local-runtime-config` is mutually exclusive with the single-runtime `--algorithm-jar` / `--algorithm-name` / `--parameter-path` flags.
- `--local-runtime-config` rejects unknown JSON fields and resolves relative runtime paths relative to the config file location.
- Repeat `--composition` to load several fixed graphs for side-by-side comparison. Supply each graph's bindings in its composition document.

**Optional Options**:
- `--host`: Host/interface to bind to (default: `127.0.0.1`).
- `--algorithm-override`: Path to a JSON override applied with the same patch semantics used by train/backtest before serving.
- `--domain-model-jar`: JAR loaded above the served algorithm artifacts for shared domain-model or service-runtime classes, in every runtime mode; repeat for multiple JARs.
- `--ui`: Enable the browser UI routes and static assets.
- `--source-path`: Directory containing offline examples. Required with `--ui`.
- `--action-metadata-path`: Directory containing action metadata keyed by `action_id` (UI only).
- `--demo-sqlite-path`: SQLite cache path for UI mode.
- `--default-select-json-path`: JSON path preselected in the browser editor (UI only).
- `--ui-start-query`: Initial pane state as a share-link query string, without the leading `?` (UI only).
- `--slot-assignments-json-path`: Machine-form path to the example's per-slot assignments, such as `.debug__json.slot_assignments` (UI only).
- `--max-request-mib`: Maximum accepted request size in MiB (default: `256`; Java enforces `1..512`).
- `--startup-timeout-seconds`: Maximum time to wait for `/health` before the CLI fails startup (default: `120`).

**Runtime defaults**:
- Local artifact modes construct algorithms with `BATCH` workload mode and `OFFLINE` input semantics.
- The debugger supplies lazy runtime-local state beneath the system temporary directory's `algorithm-state` directory.
- `hv algorithm serve` injects `-XX:MaxRAMPercentage=80` when you do not pass an explicit heap cap (`-Xmx...` or `-XX:MaxRAMPercentage=...`).
- `hv algorithm serve` also injects `-XX:+ExitOnOutOfMemoryError` unless that exact flag is already present.
- Extra JVM args must be passed after an explicit `--` separator (for example `hv algorithm serve ... -- -Xmx4g`). Use an explicit heap flag when you want to take control of heap sizing.

**Endpoints**:
- `GET /health`
- `GET /api/metadata`
- `POST /predict`

In local multi-runtime mode, `POST /predict` also accepts `algorithm_runtime_id` as a query parameter to pick a specific loaded runtime.

With `--ui`, the same process also exposes the interactive UI routes:

- `GET /api/demo/examples`
- `GET /api/demo/examples/{example_index}`
- `GET /api/demo/runtime-metadata`
- `GET /api/demo/action-metadata/{action_id}`
- `POST /api/demo/controls`
- `POST /api/demo/run`
- `POST /api/demo/compare`
- `POST /api/demo/compare-stream` (NDJSON results followed by pending suggestions or their errors)
- `POST /api/demo/predict`

- With `--local-runtime-config`, the UI exposes one algorithm comparison view per `algorithm_runtime_id`.
- Compare-mode defaults prefer algorithm output against the preferred recorded view, then the first available recorded
  view, then another runtime.
- The UI only supports examples that the selected algorithm runtime can decode and execute. Recorded views are debug
  projections from decoded outcome metadata, not arbitrary serving-log inputs.

### `hv demo`

Start `hv algorithm serve --ui` with your example directory. Point the client at the port you chose
(`hv demo` defaults to `http://127.0.0.1:12000`).

```bash
hv demo --url http://127.0.0.1:12000 metadata
hv demo examples --limit 5
hv demo run --example 0 --top 3
```

`--example` takes the numeric example index returned by `examples`. Pass `metadata --runtime ID` for a
runtime's effective definition and parameter metadata. For a controlled run:

- Repeat `--view VIEW_ID` to select views. Omitting it uses the server's default comparison.
- Repeat `--control ID=VALUE` for declared controls. Use display units for scaled numbers and JSON arrays
  for lists. Use `--view-controls` with a JSON object mapping view IDs to arrays of `ID=VALUE` strings for
  per-view filters.
- `--set '.shared.query="example"'` edits that object path directly when the example has that layout.
  The value after `=` must be valid JSON. Use a declared control for edits inside arrays.
- `--top N` limits displayed decisions per view or theme. `--full` prints the complete comparison response.
  For a run with explicit views or edits and at most two result views, the summary includes a browser
  `share_url`. [Compare examples and runtimes](../../guides/local-algorithm-debugging/index.md)

### `worker serve`

**Description**: Start the **worker runtime only** over HTTP using LitServe. This bypasses JVM feature extraction and expects **worker-ready feature rows** matching the encoded schema.

**Usage**:

```bash
hv worker serve --algorithm-jar <path_to_jar> --algorithm-name <model_algorithm_name> [options]
```

**Required Options**:
- `--algorithm-jar`: Path to the algorithm JAR.
- `--algorithm-name`: Model algorithm name (matches algorithm definition).
- `--parameter-path`: Path to parameters ZIP from training.

**Optional Options**:
- `--port`: Port to bind to (default: `8000`).
- `--host`: Host/interface to bind to (default: `127.0.0.1`).
- `--algorithm-override`: Path to a JSON override applied with the same patch semantics used by train/backtest before serving.
- `--scope`: Which LitServe scope to use. `auto` prefers `realtime`, then `batch`.
- `--debug-include-tf-inputs`: Include normalized TensorFlow inputs in the infer response under `debug` for **local TensorFlow** LitServe startup.
- `--keep-temp-dir`: Keep the extracted model/schema temp directory for **local** startup.

**Backend**: `hv worker serve` requires `algorithm_parameters.backend` to be `tensorflow`.

**Scope selection**:
- `hv worker serve` prefers the selected scope's `litserve` block.
- If `litserve` is absent but `direct_workers` is present, `hv worker serve` falls back to `direct_workers` for overlapping runtime knobs.
- `--scope auto` prefers `realtime`, then `batch`.

**Interpreter resolution**:
- `hv worker serve` starts the local LitServe worker with the first available interpreter from `HOTVECT_PYTHON_EXECUTABLE`, then the selected scope's `python_executable`, then the current `sys.executable`.
- If your worker dependencies live in a different environment than the `hv` process, set `HOTVECT_PYTHON_EXECUTABLE` explicitly before starting the server.

**Startup behavior**:
- Local startup reads `startup_timeout_ms` from the selected scope config. Default: `30000` ms.
- Request handling timeout comes from `request_timeout_ms`. Default: `30000` ms.
- Increase `startup_timeout_ms` when model extraction or worker initialization is slow, and prefer passing `--scope` explicitly when you are debugging a specific runtime config.

**Endpoints**:
- `GET /health`
- `POST /predict`
- `GET /v2`
- `GET /v2/health/live`
- `GET /v2/health/ready`
- `GET /v2/models/<model>`
- `GET /v2/models/<model>/ready`
- `POST /v2/models/<model>/infer`

**Request shape**:

```json
{
  "batch": [
    {
      "feature_a": 1.0,
      "feature_b": [1, 2, 3]
    }
  ]
}
```

The native LitServe `POST /predict` response is:

```json
{
  "scores": [0.123]
}
```

When `--debug-include-tf-inputs` is enabled, the response also includes `debug`.

The compatibility `POST /v2/models/<model>/infer` response uses the existing V2 tensor envelope.

For deeper background on worker config layout and local debugging behavior, see [Direct Python Workers](../../design/direct-python-workers/index.md). For common startup failures, see the [Troubleshooting Guide](../troubleshooting/index.md#local-serve-errors).

## Common Options

Most Java-based commands (audit, performance-test, encode, predict, generate-state) share common options:

- `--algorithm-jar`: Required for direct sources. Path to the JAR file containing the algorithm implementation.
- `--algorithm-name`: Required for direct sources. Name of the algorithm to execute (e.g., `example-ranker`).
- `--composition`: Fixed-composition JSON for `encode`, `audit`, `predict`, or `performance-test`. It selects the
  root and child artifacts and their parameters. Encoding and audit prepare features without constructing the root model.
- `--algorithm-override`: Path to a JSON file with algorithm configuration overrides. When set, `hv` writes a complete effective definition JSON to `--metadata-path/effective_algorithm_definition.json` and passes that file to Java. Ordinary object fields merge recursively, scalars/arrays replace, `null` deletes fields, and `dependencies.<child>` may only target declared children.
- `--metadata-path`: Directory where operation artifacts are written (optional, auto-generated if not specified). Files include `metadata.json`, `hv.log`, `hotvect-offline-utils.log`, and `stdout-stderr.log`.
- `--source-path`: Path to the input data source for the operation (optional for some commands).
- `--dest-path`: Destination path for the operation output (optional, auto-generated if not specified). For `encode`, `predict`, and `audit`, this is a **directory** containing `part-*<ext>` files. Ordered `predict` and ordered `audit` produce a single `part-00000.jsonl`.
- `--parameter-path`: Path to the trained model parameter source directory or ZIP package. `audit`,
  `performance-test`, and full `serve` accept either form. `worker serve` requires a ZIP package. The option is
  optional for `predict` and `encode`, and required only when the selected local algorithm needs parameters. Fixed
  compositions and EMS snapshots select parameters themselves.
- `--dest-schema-path`: Path where the feature schema description will be saved (optional, used in encoding operations).
- `--samples`: Number of samples to process, useful for testing with smaller datasets (optional).
- `--max-threads`: Max worker threads for Hotvect Java execution. For `hv algorithm performance-test`, if omitted, `hv` defaults to `2` threads on machines with `>=4` physical cores (else `1`). Pass an explicit value to override, or `0` to avoid passing `--max-threads` and let the JAR decide.
- `--ordered`, `--unordered`, `--writer-num-shards`: Output controls for `audit`, `predict`, and `encode`.
  `--ordered` preserves input order and writes one part file; `--unordered` permits parallel writing of part files.
  The flags are mutually exclusive, and `--writer-num-shards > 1` cannot be combined with `--ordered`. By default,
  `audit` and `encode` write ordered output, while `predict` writes unordered output; an effective algorithm definition
  can override those task defaults. Pass `--ordered` for a row-for-row predict comparison that needs
  `part-00000.jsonl`.
- `--target-rps`: Performance-test only. Fixed target requests/sec (optional).
- `--target-throughput-fraction`: Performance-test only. Fraction of warmup mean throughput to use as target requests/sec (optional; default `0.8`, `0` disables pacing).
- JVM passthrough: for Java wrapper commands, extra JVM args must follow an explicit `--` separator. Example: `hv algorithm predict ... -- -Xmx8g -Dfoo=bar`.

For fixed-composition and pinned-EMS execution, roots must agree on the effective settings consumed by the task.
Explicit CLI values override embedded defaults before that consistency check. Task-specific settings take precedence
over shared execution defaults where supported; absent and empty task configuration objects are equivalent.
Unresolved conflicts, including differing performance-test workload modes, fail before algorithm construction.

Choose exactly one heap cap: `-Xmx...` or `-XX:MaxRAMPercentage=...`. Passing both (or repeating either style)
fails fast; when neither is set, Hotvect uses `-XX:MaxRAMPercentage=80`.

**Note**: Generally, if the command transforms data, the actual transformed output is stored in the `--dest-path`, while metadata—such as timing information, algorithm version, and other operation details—is stored in `--metadata-path/metadata.json`. Encode metadata records encoder and decoder implementation class names: named classes use canonical names, while lambda and anonymous implementations use their JVM binary names. For debugging, `--metadata-path/hv.log` contains Python CLI logs, `--metadata-path/hotvect-offline-utils.log` contains Java logs, and `--metadata-path/stdout-stderr.log` contains raw subprocess stdout/stderr.

### SageMaker one-shot mode (audit/predict/evaluate/encode/performance-test)

The following flags enable running these remote commands on SageMaker. Every listed command supports one submitted job
and returns after submission.

- With `--job-parallelism > 1`, Hotvect enables **parallel one-shot mode** for `audit`, `predict`, and `encode` only.
  In that mode:
  - shard jobs write their final files directly under `--dest-path`
  - Hotvect writes `_SUBMISSION.json` under `--dest-path` at submission time
  - Hotvect writes `_SUCCESS` under `--dest-path` only after the full run is verified complete
  - detailed manifests and shard/job bookkeeping live under `--s3-output-base`

- `--sagemaker`: Enable SageMaker execution for `audit`, `predict`, `evaluate`, `encode`, `performance-test`.
- `--sagemaker-job-prefix`: **(required)** Valid SageMaker TrainingJobName prefix (no sanitization; invalid values error).
- `--sagemaker-config`: Path to SageMaker job definition template JSON (optional; otherwise loaded from the selected shared config when `--sagemaker` is set).
- `--role-arn`: SageMaker job execution role ARN (CreateTrainingJob.RoleArn) (required for template-free mode).
- `--assume-role-arn`: AWS role ARN to assume for SageMaker submission (optional; defaults to using current AWS credentials).
- `--s3-output-base`: S3 base prefix used in template-free mode (`OutputDataConfig.S3OutputPath`).
- `--instance-type`: Primary instance type used in template-free mode (`ResourceConfig.InstanceType`). For ordered capacity fallback, use `HotvectSubmissionOptions.PreferredInstanceTypes` in the SageMaker job definition.
- `--volume-gb`: Override EBS volume size in GB (`ResourceConfig.VolumeSizeInGB`, default 30 if missing).
- `--max-runtime-seconds`: Override max runtime seconds (`StoppingCondition.MaxRuntimeInSeconds`, default 86400 if missing).
- `--training-image`: Training image override (`AlgorithmSpecification.TrainingImage`). This is the highest-precedence image setting. Declare the normal image in the algorithm's top-level `training_container`; native `sagemaker_training_job_definition.AlgorithmSpecification.TrainingImage` overrides it.
- `--source-s3-uri`: **(required)** S3 prefix to mount as the `source` channel.
- `--parameter-s3-uri`: S3 URI to a parameters ZIP (typically from `s3_uri_predict_parameters_zip` in a prior
  SageMaker train/backtest run). It is required for direct-source `audit`, optional for direct-source `predict`,
  `performance-test`, and `encode`, and not used by fixed-composition, EMS, or `evaluate` sources.
- `hv algorithm evaluate --sagemaker`: point `--source-s3-uri` at a cached prediction file or part-file directory prefix. Reusing a prior `predict` output is the easiest way to benchmark `evaluate` without paying the `predict` cost again.
- `--job-parallelism`: Parallelize SageMaker execution across `N` shard jobs. Available only for `audit`, `predict`, and
  `encode`.
- `--verify`: Verify/finalize a previously submitted parallel run. Available only for `audit`, `predict`, and `encode`;
  it checks shard jobs and writes `_SUCCESS` when all of them completed successfully.
- `--no-wait`: Available for `audit`, `predict`, `encode`, and `performance-test`. It is a no-op convenience flag for
  a single job, which already returns after submission; for a parallel run, it skips waiting/finalization.
- `--compression`: only for **parallel** `predict` and `audit` runs (`--job-parallelism > 1`). It accepts `none`
  (default) or `gzip`; single-job submissions and `encode` reject non-default compression.

One-shot execution requires a versioned Hotvect image tag at least as new as `10.41.1`. Direct algorithm sources use
the original separate JAR/definition protocol with images `10.41.1` through `10.48.x`, and use the offline-source
manifest protocol with images `10.49.0` and newer. Fixed-composition and EMS sources require `10.49.0` or newer.
Unversioned tags such as `latest`, digest-only references, and versions older than `10.41.1` are rejected before
submission. Image precedence remains template < algorithm definition/override < explicit `--training-image`; Hotvect
validates the final image after applying that precedence.

**Parallel one-shot rules**:

- `--job-parallelism > 1` requires `--sagemaker` and one of `audit`, `predict`, or `encode`.
- `--verify` requires `--sagemaker`, a prior parallel submission, and one of `audit`, `predict`, or `encode`.
- `--no-wait` requires `--sagemaker` and is not accepted by `evaluate`.
- `--ordered` cannot be combined with `--job-parallelism`. `--unordered` is allowed but redundant, and
  `--writer-num-shards` is allowed and applies within each parallel shard job.
- For parallel `predict` and `audit`, published files are written as zero-padded `part-<worker>-<localshard>.jsonl[.gz]` files such as `part-00003-00012.jsonl.gz`.

See also: [Parallel SageMaker One-Shot Runs](../../guides/parallel-sagemaker-one-shot/index.md).

## Examples

### Running an Audit

```bash
hv algorithm audit --algorithm-jar my_algorithm.jar --algorithm-name example-ranker --parameter-path parameters.zip --source-path data/input.jsonl --dest-path audit_output --ordered
```

This command performs feature transformation on the `input.jsonl` file using `example-ranker`, and saves the human-readable output under `audit_output/`, for example `audit_output/part-00000.jsonl`.

### Generating Predictions

```bash
hv algorithm predict --algorithm-jar my_algorithm.jar --algorithm-name example-ranker --source-path data/input.jsonl --dest-path predictions --parameter-path parameters.zip --ordered
```

This command generates predictions for the input data and saves them under `predictions/`, for example `predictions/part-00000.jsonl` in ordered mode.

### Evaluating Predictions

```bash
hv algorithm evaluate --source-path predictions --dest-path evaluation_results.json
```

This command evaluates the predictions in `predictions/` (or a single JSONL file) and saves the evaluation metrics to
`evaluation_results.json`. Complete online dimensions are derived from the prediction input automatically.


### Training a Model

```bash
hv algorithm train --algorithm-name example-document-ranker \
         --data-base-dir /path/to/training/data \
         --output-base-dir /path/to/output \
         --algorithm-jar my_algorithm.jar \
         --training-cutoff-time 2000-01-15T00:00:00Z \
         --algorithm-override config.json \
         --extra-jvm-args "-XX:MaxRAMPercentage=80,-XX:+UseG1GC"
```

This command trains `example-document-ranker` using the specified data, definition override, and explicit JVM
arguments.

### Running a Backtest

```bash
hv algorithm backtest --git-reference main --git-reference feature-improved-ranking \
           --algo-repo-url https://github.com/example-org/example-ranking-algorithm.git \
           --data-base-dir /path/to/test/data \
           --output-base-dir /path/to/backtest/results \
           --scratch-dir /tmp/backtest-workspace \
           --training-cutoff-time 2000-01-04T00:00:00Z \
           --sagemaker \
           --sagemaker-job-prefix example-backtest \
           --sagemaker-config sagemaker-backtest-config.json \
           --number-of-runs 3
```

This command submits one run for each of `2000-01-04`, `2000-01-03`, and `2000-01-02` per Git reference. It returns
the SageMaker job IDs without waiting for completion.

**Output Structure (local output directory):**

- Data artifacts: `--output-base-dir/out/...`
- Metadata + logs: `--output-base-dir/meta/...`
- Start here: `--output-base-dir/meta/<algorithm>@<version>/training_cutoff_time_YYYYMMDDTHHMMSSZ/result.json`
- Python orchestration logs: `--output-base-dir/meta/<algorithm>@<version>/training_cutoff_time_YYYYMMDDTHHMMSSZ/hv.log`
- Per-stage logs: `.../<stage>/hotvect-offline-utils.log` (Java) and `.../<stage>/stdout-stderr.log` (raw stdout/stderr)

Example:

```
output-base-dir/
├── out/...
└── meta/my-algorithm@1.0.0/training_cutoff_time_20000115T000000Z/
    ├── hv.log
    ├── result.json
    └── predict/
        ├── metadata.json
        ├── hotvect-offline-utils.log
        └── stdout-stderr.log
```

## Utility commands

Metrics, result management, prediction comparison, and data-dependency commands are canonical `hv` commands.
Migrated `hv-ext` commands remain available for existing scripts but print a warning with their canonical replacement.
`hv-ext compare-jsonl` and `hv-ext catboost-convert` remain low-level extension commands.

### Command map

The `hv` tool supports the following utility operations:

- **metrics**: Metrics utilities (quality + system), export, and plotting
- **config**: Show or initialize the selected shared config (default: `~/.hotvect/config.json`)
- **hv qa utils compare-predictions**: Verify predict score/rank equivalence between two JSONL outputs
- **hv-ext compare-jsonl**: Compare two arbitrary JSONL files and identify structural differences
- **results**: List and download `result.json` runs from local `meta/` dirs or S3 prefixes
- **data dependencies inspect|download**: Inspect or materialize training data required for local train/backtest operations

### Usage

The general syntax for using the utility commands is:

```bash
hv <command> [options]
```

To see the list of available commands, run:

```bash
hv --help
```

To get help on a specific command, use:

```bash
hv <command> -h
```

### Commands

### 1. `metrics`

**Description**: Metrics utilities (quality + system), plus export and plotting helpers.

**Usage**:

```bash
hv metrics <metrics-command> [options]
```

| Subcommand | Use it for | Output contract |
| --- | --- | --- |
| `compare-quality` | Fast central-value quality comparison, single-day or multi-day | Compares the central metric value; it does not turn confidence intervals into a statistical decision |
| `compare-system` | System-performance comparison | Use only when the benchmark contracts are comparable |
| `export` | Machine-readable evaluation table | Preserves structured metric estimates (`value`, optional `ci95_lower`/`ci95_upper`) |
| `plot` | Human-reviewable PDF and optional table | Requires `--relative-baseline`; includes uncertainty, evaluation/benchmark specification, provenance, and timing/cache information |

Directory discovery for all four subcommands can be narrowed with `--algorithm-name-pattern`,
`--algorithm-version-pattern`, `--from-test-date`, and `--to-test-date`. `export` additionally accepts `--versions`
and `plot` additionally accepts `--algorithm-ids`; each filters the records and defines their display order. Use
`--metrics` to select exact metric names.

For `plot`, `--relative-baseline` accepts either a plotted version or `online:<dimension>`. Optional
`--baseline-description <text>` and repeatable `--treatment-description VERSION=TEXT` values are rendered in the PDF
summary; they annotate the report and do not change the input data or calculations.

**Examples**:

```bash
# Multi-day quality comparison under meta dir
hv metrics compare-quality \
  --output-base-dir ./backtest-results/meta \
  --control my-algorithm@1.0.0 \
  --treatment my-algorithm@1.0.1 \
  --from-test-date 2000-02-01 \
  --to-test-date 2000-02-14 \
  > comparison.json

# Plot exact algorithm_ids against a chosen baseline
hv metrics plot \
  --result-glob './backtest-results/meta/**/result.json' \
  --algorithm-ids control@1.0.0 candidate@1.0.0 \
  --relative-baseline control@1.0.0 \
  --treatment-description candidate@1.0.0='Candidate with reranking enabled' \
  --metrics roc_auc p95 \
  --out metrics-plots.pdf
```

For a reproducible plot, provide explicit result files and a baseline:

```bash
hv metrics plot \
  --result-files baseline/result.json treatment/result.json \
  --relative-baseline <baseline-version> \
  --out comparison.pdf \
  --table-out comparison.json
```

If plotted records have different benchmark specifications, `plot` exits successfully but warns and omits all system
latency/throughput metrics. The remaining report is valid for quality and pipeline inspection, not a system-performance
comparison. See [Evaluation metrics and uncertainty](../evaluation-metrics/index.md).

`--assemble-latest-sections` builds a compare dataset from the latest valid quality, system-performance, and pipeline
sections for each algorithm/day under `--output-base-dir`. It is intended for `hv results download` destinations,
especially the default `runs-with-links` layout:

```bash
hv metrics plot \
  --output-base-dir ./backtest-results \
  --assemble-latest-sections \
  --algorithm-ids my-algorithm@1.0.0 my-algorithm@1.0.1 \
  --relative-baseline my-algorithm@1.0.0 \
  --out compare.pdf
```

#### `metrics export`

`export` writes a JSON table and always requires `--out`. Select input in exactly one of these ways:

- `--result-files <result.json...>` or `--result-glob <glob>` for explicit artifacts; or
- `--output-base-dir <meta-or-output-dir>` to discover results, optionally filtered by algorithm/date flags.

Explicit result files/globs take precedence over `--output-base-dir`. Structured quality estimates are preserved rather
than flattened.

```bash
hv metrics export \
  --result-files baseline/result.json treatment/result.json \
  --metrics roc_auc ndcg_at_10 \
  --out metrics.json
```

The report retains the source and override metadata for each selected section. Final validity is conservative across
all contributing sections: any supplied or missing override provenance, dirty code, or non-exact git tag makes the
algorithm result non-final. If contributing sections report different code revisions or algorithm parameters, report
generation fails instead of combining incompatible subjects.

### Low-level `hv-ext catboost-convert`

**Description**: Convert CatBoost encoded TSV data to JSONL format. Useful for inspecting CatBoost model features and transforming training data for analysis.

**Usage**:

```bash
hv-ext catboost-convert --schema-file <schema_file> --encoded-file <tsv_file> --output <output_file>
```

**Required Options**:
- `-s`, `--schema-file`: Path to the CatBoost schema file
- `-e`, `--encoded-file`: Path to the encoded TSV file
- `-o`, `--output`: Output file path

**Examples**:

```bash
# Convert to JSONL
hv-ext catboost-convert --schema-file model.schema --encoded-file encoded_data.tsv --output data.jsonl
```

### `config` → `hv config`

Show or initialize the local CLI configuration used by commands that accept directory defaults:

```bash
hv config show
hv config init \
  --data-base-dir /path/to/data \
  --output-base-dir /path/to/output \
  --scratch-dir /path/to/scratch
```

`config init` refuses to replace the selected file unless `--force` is present. Inspect and edit an existing file,
or use `--force` for an intentional replacement. For a new file, provide all three directory flags for a non-interactive
setup; omit all three to enter values interactively. The initializer also accepts the EMS defaults shown by
`hv config init --help`.

### `hv qa utils compare-predictions`

Compare two prediction JSONL outputs for score and rank equivalence. The command writes JSON to stdout and exits
nonzero when the equivalence check fails.

Each `result` item must contain a finite `score`, integer `rank`, and an action ID. Use top-level `action_id` for new
output; the comparator also accepts the older `additional_properties.action_id` shape.

```bash
hv qa utils compare-predictions baseline.predict/part-00000.jsonl treatment.predict/part-00000.jsonl \
  --score-eps 1e-6
```

Use `--allow-non-deterministic-tie-breaking` only when tied scores may legitimately change order. Add `--output <dir>`
to write `comparison.json` as an artifact.

### `hv-ext compare-jsonl`

**Description**: Compare two JSONL files and identify differences between them. Supports field renaming via configuration file to handle schema changes between algorithm versions.

**Usage**:

```bash
hv-ext compare-jsonl <file1> <file2> [options]
```

**Positional Arguments**:
- `file1`: Path to the first JSONL file to compare
- `file2`: Path to the second JSONL file to compare

**Options**:
- `-o`, `--output`: Output directory where comparison result files will be stored (default: current directory)
- `-c`, `--config`: Path to JSON configuration file for field renaming and comparison rules (optional)

**Examples**:

```bash
# Basic comparison with JSON output
hv-ext compare-jsonl predictions_old.jsonl predictions_new.jsonl

# Compare with field renaming configuration
hv-ext compare-jsonl audit_v1.jsonl audit_v2.jsonl -c field_mappings.json

# Save comparison results to specific directory
hv-ext compare-jsonl file1.jsonl file2.jsonl -o comparison_output/
```

**Field Renaming Configuration Example** (`field_mappings.json`):
```json
{
  "rename": {
    "baseline_field_01": "request_field_01",
    "baseline_field_02": "request_field_02",
    "baseline_field_03": "request_field_03",
    "baseline_field_04": "request_field_04"
  }
}
```

### 4. `results`

**Description**: Result inventory utilities. Supports:
- `hv results ls`: list matching `result.json` runs (local `meta/` dir or S3 prefix)
- `hv results download`: download selected S3 runs into a local layout

`hv results ls` is **latest-only**:
- for each `(test_data_time, algorithm_id)`, only the newest run is returned.
- S3 freshness is based on S3 `LastModified`; local freshness is based on local `result.json` mtime.

`hv results download` is also **latest-only for selection**:
- for each `(test_data_time, algorithm_id)`, only the newest matching S3 run is selected.
- selected runs are materialized in the `runs-with-links` layout.

#### 4.1 `results ls`

**Usage**:

```bash
hv results ls <location> [options]
```

- `<location>` can be:
  - local meta directory (for example `./backtest-results/meta`)
  - S3 prefix (for example `s3://example-bucket/sagemaker-output/`)

**Common options**:
- `--from-date`, `--to-date` (inclusive; `YYYY-MM-DD`)
- `--algorithm-name-regex`
- `--algorithm-version-regex`

Regex filters use search semantics on the parsed field value. Anchors therefore apply to that field alone; for example,
`^my-algorithm$` matches the exact algorithm name rather than the surrounding S3 result path.

**S3-only options**:
- `--job-name-regex`
- `--role-arn`

**Behavior**:
- Always emits JSON to stdout.
- Local mode returns filesystem paths under `result_json.path_or_key`.
- S3 mode returns S3 URI under `result_json.path_or_key` and `result_json.last_modified`.

**Examples**:

```bash
# List local meta runs (latest-only)
hv results ls ./backtest-results/meta \
  --from-date 2000-02-10 \
  --to-date 2000-02-15 \
  --algorithm-name-regex "^my-algorithm$" \
  --algorithm-version-regex "^1\\.2\\..*$"

# List S3 runs (latest-only) with job-name filter
hv results ls s3://example-bucket/sagemaker-output/ \
  --from-date 2000-02-10 \
  --to-date 2000-02-15 \
  --algorithm-name-regex "^my-algorithm$" \
  --algorithm-version-regex "^1\\.2\\..*$" \
  --job-name-regex "^example-job-.*$"
```

**JSON output schema (`results ls`)**:

```json
{
  "location": "string",
  "filters": {
    "from_date": "YYYY-MM-DD|null",
    "to_date": "YYYY-MM-DD|null",
    "algorithm_name_regex": "string|null",
    "algorithm_version_regex": "string|null",
    "job_name_regex": "string|null"
  },
  "runs": [
    {
      "test_date": "YYYY-MM-DD",
      "test_data_time": "ISO-8601 UTC cutoff",
      "algorithm_id": "name@version[-hyperparameter]",
      "algorithm_name": "name",
      "algorithm_version": "version",
      "hyperparameter": "string|null",
      "job_name": "string (S3 only)",
      "result_json": {
        "path_or_key": "local path or s3:// URI",
        "last_modified": "ISO-8601 UTC (S3 only)"
      }
    }
  ]
}
```

#### 4.2 `results download`

**Usage**:

```bash
hv results download <s3_prefix> --dest-base-dir <local_dir> [options]
```

**Required options**:
- `<s3_prefix>`: S3 base prefix where backtest results are stored
- `--dest-base-dir`: local destination root

**Optional options**:
- filters: `--from-date`, `--to-date`, `--algorithm-name-regex`, `--algorithm-version-regex`, `--job-name-regex`
- AWS: `--role-arn`
- extra artifacts: `--include-metadata`, `--include-output-data`
- `--no-skip-existing`: re-download even if provenance already matches the selected S3 object and requested archive contents

**Behavior**:
- Selection uses the same latest-only semantics as `results ls`.
- `runs-with-links` is the only supported local layout; `--layout` is not accepted.
- Canonical run data lives under `runs/<job>/...`.
- `meta/<algorithm_id>/<run-directory>/result.json` points to the newest downloaded local run for that exact UTC cutoff.
- `meta/<algorithm_id>/<run-directory>/runs/<job>` points to each downloaded run for that `(algorithm_id, test_data_time)`.
- The downloader fails fast when the destination contains the former one-result-per-day materialization.
- Downloads `result.json` for every selected run.
- Optionally downloads and extracts:
  - `output/output.tar.gz` (`--include-metadata`)
  - `output/model.tar.gz` (`--include-output-data`)
- Fails fast if any expected downloaded `result.json` is missing after completion.

**Examples**:

```bash
# Download result.json only
hv results download s3://example-bucket/sagemaker-output/ \
  --dest-base-dir ./results \
  --from-date 2000-02-10 \
  --to-date 2000-02-15 \
  --algorithm-name-regex "^my-algorithm$" \
  --algorithm-version-regex "^1\\.2\\..*$"

# Include metadata and output data artifacts
hv results download s3://example-bucket/sagemaker-output/ \
  --dest-base-dir ./results \
  --from-date 2000-02-10 \
  --to-date 2000-02-15 \
  --algorithm-name-regex "^my-algorithm$" \
  --algorithm-version-regex "^1\\.2\\..*$" \
  --job-name-regex "^example-job-.*$" \
  --include-metadata \
  --include-output-data
```

`<run-directory>` preserves the source run name: `training_cutoff_time_<UTC timestamp>` for v12, or
`last_test_date_YYYY-MM-DD` (optionally prefixed with `last_train_date_...-`) for historical results.
Equivalent midnight anchors share a `meta/` view; distinct intraday cutoffs remain separate. Date filters use UTC days.

**Materialized layout**:

```text
./results/
├── meta/
│   └── <algorithm>@<version>(-<hyperparameter>)/
│       └── <run-directory>/
│           ├── latest -> ../../../runs/<job>/meta/<algorithm>@<version>(-<hyperparameter>)/<run-directory>
│           ├── result.json -> ../../../runs/<job>/meta/<algorithm>@<version>(-<hyperparameter>)/<run-directory>/result.json
│           └── runs/
│               └── <job> -> ../../../../runs/<job>/meta/<algorithm>@<version>(-<hyperparameter>)/<run-directory>
└── runs/
    └── <job>/
        └── meta/
            └── <algorithm>@<version>(-<hyperparameter>)/
                └── <run-directory>/
                    └── result.json
```

**JSON output schema (`results download`)**:

```json
{
  "s3_prefix": "s3://...",
  "dest_base_dir": "string",
  "filters": {
    "from_date": "YYYY-MM-DD|null",
    "to_date": "YYYY-MM-DD|null",
    "algorithm_name_regex": "string|null",
    "algorithm_version_regex": "string|null",
    "job_name_regex": "string|null"
  },
  "matches": [
    {
      "test_date": "YYYY-MM-DD",
      "test_data_time": "ISO-8601 UTC cutoff",
      "algorithm_id": "name@version[-hyperparameter]",
      "algorithm_name": "name",
      "algorithm_version": "version",
      "hyperparameter": "string|null",
      "job_name": "string",
      "result_json": {
        "s3": "s3://...",
        "last_modified": "ISO-8601 UTC"
      },
      "skipped_existing": "boolean (present when skipped)"
    }
  ],
  "downloaded": {
    "result_json": { "count": 0 },
    "metadata": { "count": 0 },
    "output_data": { "count": 0 }
  }
}
```

## Extended Utility Examples

### Performance Analysis Workflow

```bash
# 1. Download backtest results for comparison
hv results download s3://example-bucket/performance-tests/ \
  --dest-base-dir "./perf-data" \
  --from-date "2000-02-01" \
  --to-date "2000-02-01"

# 2. Compare performance between two algorithm versions
hv metrics compare-system \
  ./perf-data/baseline/performance.json \
  ./perf-data/experiment/performance.json \
  > performance_comparison.json

# 3. Compare detailed prediction results
hv-ext compare-jsonl \
  ./perf-data/baseline/predictions/part-00000.jsonl \
  ./perf-data/experiment/predictions/part-00000.jsonl
```

### Data Format Conversion

```bash
# Convert CatBoost encoded data for analysis
hv-ext catboost-convert \
  --schema-file model_v2.schema \
  --encoded-file training_data.tsv \
  --output analysis_data.jsonl
```

### Algorithm Audit Comparison

```bash
# Compare audit outputs between algorithm versions with field mapping
hv-ext compare-jsonl \
  audit_v76.jsonl audit_v77.jsonl \
  -c field_renamings.json \
  -o audit_comparison_results/
```

### `hv data dependencies inspect|download`

`--name` selects the definition's `data_prefix`. Windowed inputs retain timestamp labels and the declared
`partition` format in inspection output. Downloads use `<local-dir>/<data_prefix>/<formatted partition>/`;
for example, an hourly source can produce `events/dt=2000-01-07/hour=13/`. SageMaker's generated
`hv-input-*` channel names apply only to submission and `--format sagemaker` output.
`--training-cutoff-time` accepts an ISO date as UTC midnight or an offset-aware timestamp.

**Description**: Resolve the datasets required by one algorithm revision for a target date. `inspect` is read-only:
by default it reports the declaration, `--remote` resolves the declared production S3 URI, and `--local-dir` compares
local files with those remote objects. `download` is the only operation that materializes data locally.

For remote S3 inspection and downloads, declare `uri` as an S3 URI string or a map containing the exact
`production` key. If the input omits `uri`, supply `--s3-base-dir` to use `<base>/<data_prefix>/`. A declared
map missing `production` is an error even when a base is supplied. The JSON output reports the resolved path as `s3_uri`.

**Shared required options**:

- `--repo-url`: Git repository URL for the algorithm.
- `--git-reference`: One branch, tag, or commit to inspect.
- `--scratch-dir`: Directory for temporary JAR builds and git checkouts.
- `--training-cutoff-time`: Timezone-aware training cutoff timestamp (e.g., `2000-01-04T00:00:00Z`).

**Inspect options**:

- `--remote`: Resolve each declared production S3 URI. It does not list objects.
- `--local-dir <path>`: Compare local files to the resolved remote objects. Requires `--remote` and AWS credentials.
- `--format json|sagemaker`: Emit dependency metadata (default) or a SageMaker `InputDataConfig` object. SageMaker
  format requires `--remote`.

**Download options**:

- `--local-dir <path>`: Destination directory for materialized data.
- Exactly one of `--all` or repeatable `--name <data-prefix>` selects dependencies to download.
- `--sample-ratio` and `--max-parallel-downloads` tune downloads only.

`--target`, `--algorithm-override`, `--s3-base-dir`, and `--role-arn` are available on both operations.

**Examples**:

```bash
# Inspect the declared dependency contract; no S3 access or download
hv data dependencies inspect \
  --repo-url https://github.com/example-org/example-algorithm.git \
  --git-reference v2.0.0 \
  --scratch-dir ./temp-build \
  --training-cutoff-time 2000-01-08T00:00:00Z

# Resolve the production S3 locations, or emit InputDataConfig-shaped JSON
hv data dependencies inspect --remote --format sagemaker \
  --repo-url https://github.com/example-org/example-algorithm.git \
  --git-reference v2.0.0 \
  --scratch-dir ./temp-build \
  --training-cutoff-time 2000-01-08T00:00:00Z

# Compare an existing local mirror against remote objects
hv data dependencies inspect --remote --local-dir ./training-data \
  --repo-url https://github.com/example-org/example-algorithm.git \
  --git-reference v2.0.0 \
  --scratch-dir ./temp-build \
  --training-cutoff-time 2000-01-08T00:00:00Z

# Download all dependencies, or narrow the selection and sample it
hv data dependencies download --all --local-dir ./training-data \
  --s3-base-dir s3://example-bucket/tables \
  --repo-url https://github.com/example-org/example-algorithm.git \
  --git-reference v2.0.0 \
  --scratch-dir ./temp-build \
  --training-cutoff-time 2000-01-08T00:00:00Z

hv data dependencies download --name example_training_data --local-dir ./training-data \
  --repo-url https://github.com/example-org/example-algorithm.git \
  --git-reference v2.0.0 \
  --scratch-dir ./temp-build \
  --training-cutoff-time 2000-01-08T00:00:00Z \
  --sample-ratio 0.01
```

## `hv exp`

`hv exp` inspects an experiment-management service and provides 10 typed business mutations for experiments,
algorithms, parameters, variants, and forced assignments. On a deployment that requires dual approval, each protected
write creates an EMS approval record automatically. It also inspects and downloads online evaluation results,
exports reusable active-state snapshots, and can submit initial package training. Slot creation and salt refresh are excluded from the CLI.

### Usage

```bash
hv exp <subcommand> [options]
```

Examples:

```bash
hv exp snapshot export --root-slot my-slot --output ./ems-snapshot.json
hv exp slot list
hv exp slot get --slot-name my-slot
hv exp experiment list --slot-name my-slot
hv exp experiment results list --experiment-id 42
hv exp experiment results show --experiment-id 42 --analysis-date 2000-01-15
hv exp experiment results download --experiment-id 42
hv exp algorithm list-active
hv exp algorithm list-in-use
hv exp algorithm list-in-use --slot-name my-slot
```

### Command map

Inspection and execution results emit JSON. Start with the narrowest query that answers the question. Commands marked
**approval when enabled** are sent directly first; after EMS requires approval, the CLI registers the operation and
returns its server-generated approval UUID.
Use `hv exp approval get <id>` to inspect the server record. Review and apply the request in EMS UI.

| Need | Command | Required selector |
| --- | --- | --- |
| Export active state reachable from a root slot | `hv exp snapshot export` | `--root-slot`, `--output`; optional repeatable `--domain-model-jar` |
| Export slot configuration and parameter history for a period | `hv exp history export` | `--root-slot`, `--from` (inclusive), `--through` (exclusive), `--output` |
| Discover slots | `hv exp slot list` | — |
| Inspect one slot’s default variant and active experiments | `hv exp slot get` | `--slot-name` |
| List experiments, optionally in one slot | `hv exp experiment list` | optional `--slot-name` |
| Inspect one experiment | `hv exp experiment get` | `--experiment-id` |
| Read an experiment’s ramp-up history | `hv exp experiment rampup-log` | `--experiment-id` |
| Create an experiment **(approval when enabled)** | `hv exp experiment create` | `--slot-name`, `--spec-file`, `--reason` |
| Set experiment ramp-up **(approval when enabled)** | `hv exp experiment ramp-up` | `--experiment-id`, `--percentage`, `--reason` |
| Terminate an experiment **(approval when enabled)** | `hv exp experiment terminate` | `--experiment-id`, `--reason` |
| List default variants | `hv exp default-variant list` | optional `--slot-name` |
| List all or active algorithms | `hv exp algorithm list` / `list-active` | optional `--slot-name` |
| Find algorithms actually in use | `hv exp algorithm list-in-use` | optional `--slot-name` |
| Read one algorithm definition | `hv exp algorithm get` | `--algorithm-name`, `--algorithm-version` |
| Create an algorithm **(approval when enabled)**; records its definitions from the JAR | `hv exp algorithm create` | `--spec-file`, `--reason` |
| Record JAR definitions for v12 algorithms whose EMS definitions are missing or differ **(approval when enabled)** | `hv exp algorithm backfill-definitions` | `--reason`; optional `--dry-run` |
| Change algorithm state **(approval when enabled)** | `hv exp algorithm state` | algorithm identifiers, `--state`, `--reason` |
| Promote an algorithm **(approval when enabled)** | `hv exp algorithm promote` | slot and algorithm identifiers; `--reason` |
| List an algorithm’s parameter versions | `hv exp algorithm parameter list` | `--algorithm-name`, `--algorithm-version` |
| Read one parameter artifact record | `hv exp algorithm parameter get` | `--algorithm-parameter-id` |
| Register a parameter artifact **(approval when enabled)** | `hv exp algorithm parameter create` | `--spec-file`, `--reason` |
| Change a variant’s algorithm **(approval when enabled)** | `hv exp variant algorithm` | `--variant-id`, algorithm identifiers, `--reason` |
| Set/delete a forced assignment **(approval when enabled)** | `hv exp forced-assignment set|delete` | slot/user selectors, plus variant for `set`; `--reason` |
| Inspect/download online evaluation partitions | `hv exp experiment results <list|show|download>` | `--experiment-id` |
| Inspect a stored request | `hv exp approval get` | approval UUID |
| List pending requests or approval history | `hv exp approval list` | optional `--since` ISO-8601 timestamp with timezone |

### Initial package training

Register the algorithm explicitly before training. Omit the cutoff to select the latest eligible generation, or supply
`--training-cutoff-time` as an ISO date (midnight UTC) or aware timestamp to select an exact cutoff.

| Operation | Command | Required arguments |
| --- | --- | --- |
| Submit one package training job that publishes/registers parameters | `hv exp algorithm train` | `--algorithm-name`, `--algorithm-version`; optional `--training-cutoff-time` |

The command reads the `schedule` settings, the top-level `parameter_store` and
[`experiment_management.worker_token_secret_id`](../config/index.md#experiment_management-optional). It prints
`{"ok": true, "status": "Submitted", "job_name": ..., "training_cutoff_time": ...}`, or `"status": "Ready"` without a job when the target is already
published. It submits one attempt, with no automatic compute retry or scheduler recovery-state writes. The job keeps
running if the CLI exits, and repeated submissions can duplicate unfinished work. Use
`hv status sagemaker --job-name NAME` to inspect a submitted job.

Prerequisites and effects are in
[Initial setup and ad-hoc training](../../guides/training-preparation/index.md#initial-setup-and-ad-hoc-training).

```bash
# Inspect an experiment and its current algorithm definition
hv exp experiment get --experiment-id 42
hv exp algorithm get --algorithm-name my-algorithm --algorithm-version 1.2.3

# Discover parameter records for that algorithm
hv exp algorithm parameter list \
  --algorithm-name my-algorithm \
  --algorithm-version 1.2.3
```

### `algorithm list-in-use`

List algorithms currently in use, where "in use" means:

- the slot default variant algorithm, and/or
- algorithms referenced by active (non-terminated) experiments.

Usage:

```bash
# all slots
hv exp algorithm list-in-use

# a single slot
hv exp algorithm list-in-use --slot-name my-slot
```

Output is JSON and includes per-algorithm `in_use_by` entries with the active slot and variant identifiers reported by
EMS's dedicated active-variant index.

### `experiment results`

Inspect or download online evaluation result partitions stored in S3, with partitions under:

```text
experiment_id=<id>/last_date_of_analysis=<YYYY-MM-DD>/part-*.json.gz
```

Usage:

```bash
# list available analysis dates
hv exp experiment results list --experiment-id 42

# stream one analysis date to stdout (decompressed JSONL)
hv exp experiment results show --experiment-id 42 --analysis-date 2000-01-15

# download one analysis date
hv exp experiment results download --experiment-id 42 --analysis-date 2000-01-15

# download all available analysis dates for the experiment
hv exp experiment results download --experiment-id 42
```

`list` returns JSON with available `analysis_date` values and part counts. `show` writes the selected partition to
stdout as decompressed JSONL. `download` stores raw `part-*.json.gz` files under:

```text
<output-base-dir>/meta/online-evaluation-results/experiment_id=<id>/
```

When `--output-base-dir` is omitted, `download` uses `directories.output_base_dir` from the selected shared config.
Each experiment download root also contains a `MANIFEST` file with local provenance for the downloaded partitions.
The S3 base prefix must come either from `--s3-base-prefix` or from
`experiment_management.online_results.slots.<slot>.s3_base_prefix` in your hotvect config.

### Authentication and configuration

By default, `hv exp` reads experiment-management settings from `~/.hotvect/config.json` under the
`experiment_management` section (see the config reference). Pass `hv --config-path <file> exp …` or
`hv exp --config-path <file> …` to use a different complete Hotvect config for that invocation. Both the
direct config object and a top-level `{"config": {...}}` wrapper are supported. The `exp` option takes
precedence if both placements are supplied; configuration files are not merged.

You can also override the URL, token provider, and request timeouts on the command line:

```bash
hv --config-path ./hotvect-config.json exp \
  --url https://experiments.example.com \
  --token-provider-command "printenv EXAMPLE_TOKEN" \
  --token-provider-ttl-ms 3600000 \
  --connect-timeout-seconds 5 \
  --read-timeout-seconds 15 \
  slot list
```

If no timeout overrides are provided, `hv exp` uses the values from the selected shared config when present, and
otherwise uses a 5 second connect timeout and a 15 second read timeout.

### Approval inspection

Use `hv exp approval get <approval-id>` after a typed mutation returns `"status": "approval_requested"` to inspect the
exact stored operation. EMS derives requester and reviewer identities from OAuth `uid` and enforces independent
approval, expiry, and one-time consumption.

```bash
hv exp approval get <approval-id>
hv exp approval list
hv exp approval list --since 2000-10-01T00:00:00+02:00
```

`list` returns pending requests. With a timezone-aware `--since`, it returns all statuses created since that timestamp,
including approved, executed, rejected, and expired records.

Use EMS UI for approval, execution and retries, rejection, and emergency requests. Failed writes roll back approval
consumption, so the recorded reviewer can retry the stored operation there until expiry. Changed request fields
require a new typed request. See the [dual-approved EMS mutations guide](../../guides/ems-dual-approval/index.md).

## Output and ordering notes

- **Ordering**: `encode` is ordered by default. For `audit` and `predict`, pass `--ordered` when output must preserve
  input order; otherwise output may be unordered and sharded.
- **Defaults**: If certain paths are not provided (like `--metadata-path` or `--dest-path`), the tool uses default paths based on the algorithm name and command.
- **Output Locations**:
    - **Transformed Data**: For commands that transform data (for example `audit`, `encode`, `predict`), output is
      saved under `--dest-path`, which is a directory containing `part-*` files.
    - **Metadata**: Operation metadata, including timing information, algorithm version, and other details, is saved to `--metadata-path/metadata.json` (logs: `hv.log`, `hotvect-offline-utils.log`, `stdout-stderr.log`).
- **Utility commands**: `hv` includes data analysis and management commands alongside core ML pipeline operations.
