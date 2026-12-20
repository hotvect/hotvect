---
title: Data dependencies
description: Resolve Hotvect data dependencies, partition dates, and local download plans
tags: [patterns, data, dependencies, training, dates, calculation]
difficulty: intermediate
estimated_time: 15 minutes
prerequisites:
  - Understanding of hotvect training workflow
  - Knowledge of parent-child algorithm pattern
  - Familiarity with partitioned data formats
related_docs:
  - ../parent-child/index.md
  - ../override-files/index.md
  - ../../../reference/faq/index.md
  - ../../../reference/cli/index.md
related_commands:
  - hv algorithm train
  - hv data dependencies inspect
---

# Data dependencies

Hotvect algorithm definitions declare train, test, prediction, and source-data inputs. Resolve them with the same
target, override, and `training_cutoff_time` as the intended run; changing any of those inputs can change the dependency
plan.

For committed v12 inputs, training/state reads `[C - lag - window, C - lag)` and held-out tests read
`[C, C + window)`, where C is `training_cutoff_time` and test lag is zero. See the
[committed-input specification](../../training-preparation/index.md#declare-input-readiness-and-output-cadence).

## Data Dependency Specification

### Training and held-out tests

```json
{
  "train_data_spec": {
    "data_prefix": "example_training_data",
    "uri": {"production": "s3://example-bucket/tables/example_training_data/"},
    "window": "P7D",
    "lag": "PT0S",
    "partition_duration": "P1D"
  },
  "test_data_spec": {
    "data_prefix": "example_test_data",
    "uri": {"production": "s3://example-bucket/test-data/"},
    "window": "P1D",
    "lag": "PT0S",
    "partition_duration": "P1D"
  }
}
```

For explicit post-train inference, algorithms may also declare:

```json
{
  "prediction_spec": {
    "data_prefix": "example_prediction_input",
    "window": "P1D",
    "lag": "PT0S",
    "partition_duration": "P1D",
    "uri": {
      "production": "s3://example-bucket/tables/example_prediction_input/"
    },
    "output_uri": {
      "production": "s3://example-bucket-output/predictions/{{ parameter_version }}/dt={{ training_cutoff_time.strftime('%Y-%m-%d') }}/"
    }
  }
}
```

Set an input's `uri` to a string for a shared location or a map for environment-specific locations. Each input map
and each `prediction_spec.output_uri` map must contain the exact, case-sensitive `data_environment` key.
For remote inspection and downloads, the key is `production`. An input that omits `uri` can use `--s3-base-dir`
for the conventional `<base>/<data_prefix>/` layout. A declared map missing its key fails even with a base.

### Migrate input locations to 12.9

Rename the input field `s3_uri` to `uri` in `train_data_spec`, `test_data_spec`, `prediction_spec`,
`performance_data_spec` and every `source_data` entry. Apply the same edit in dependency overrides.
Hotvect rejects an input containing both keys. Keep the output field `prediction_spec.output_uri` and the
S3-specific names used for JARs and artifacts. The rename applies to **input declarations**.

| Input location | Where the run reads it |
| --- | --- |
| `s3://example-bucket/records/` | A SageMaker job mounts the selected S3 data. Local execution can use data already downloaded under the input's `data_prefix`. |
| `file:///tmp/example/records/` | A local run reads this absolute directory directly. The Spark submitter can stage local fixtures. An existing `file:///Volumes/...` input stays on its Unity Catalog volume. |
| `table:example_catalog.example_schema.records` | A Spark state factory opens the SQL table or view and filters the requested intervals. Use a percent-encoded identifier for quoted SQL names, such as `table:%60example-catalog%60.example_schema.records`. |

A `uri` map can use different schemes in different environments. Match the selected location to both the runner
and the generator's implementation. For example, a generator used across files and tables must handle both
`SourceLocation.File` and `SourceLocation.Table`. SageMaker data channels accept S3 inputs, while the managed
Spark state job takes table identifiers or files. See the [Spark state guide](../../spark-state-generation/index.md).

### Key Fields

| Field | Description | Example |
|-------|-------------|---------|
| `train_data_spec.data_prefix` | Training data directory name under `data_base_dir` | `example_training_data` |
| `test_data_spec.data_prefix` | Test data directory name under `data_base_dir` | `example_test_data` |
| `prediction_spec.data_prefix` | Non-test prediction input directory name used by `hv algorithm train --target predict` | `example_prediction_input` |
| `train_data_spec.window` | Duration of the training input window | `P7D` |
| `train_data_spec.lag` | Delay from the cutoff to the end of the training window | `PT0S` |
| `train_data_spec.uri.production` | Production S3 input prefix for remote inspection and downloads | `s3://example-bucket/tables/example_training_data/` |
| `prediction_spec.output_uri.production` | Final destination for prediction artifacts from `target=predict` | `s3://example-bucket-output/predictions/...` |

## Migrating legacy daily date calculations

These formulas describe v11 daily fields. In v12, a legacy `training_lag_days = L >= 1` becomes `lag = L - 1`
days. The seven-day training example above selects January 1 through 7 for a cutoff of January 8 at midnight UTC.

### Training Data Dates

```
start_date = training_cutoff_time - training_lag_days - (number_of_training_days - 1)
end_date = training_cutoff_time - training_lag_days

Required dates: [start_date, start_date+1, ..., end_date]
```

### Examples

#### Example 1: Standard 7-Day Training

**Given**:
- `training_cutoff_time`: 2000-01-08
- `training_lag_days`: 1
- `number_of_training_days`: 7

**Calculation**:
```
end_date = 2000-01-08 - 1 = 2000-01-07
start_date = 2000-01-07 - (7 - 1) = 2000-01-01

Required dates: 2000-01-01, 2000-01-02, ..., 2000-01-07 (7 days)
```

#### Example 2: Fast 2-Day Training (Override)

**Given**:
- `training_cutoff_time`: 2000-01-08
- `training_lag_days`: 1
- `number_of_training_days`: 2 (from override)

**Calculation**:
```
end_date = 2000-01-08 - 1 = 2000-01-07
start_date = 2000-01-07 - (2 - 1) = 2000-01-06

Required dates: 2000-01-06, 2000-01-07 (2 days)
```

### Test Data Dates

Test data typically uses `training_cutoff_time` directly (no lag):

```
test_date = training_cutoff_time
```

## Prediction input window (`prediction_spec`)

`hv algorithm train --target predict` selects committed inputs using the shared UTC-window rules:

```text
prediction_end = training_cutoff_time - lag
prediction_start = prediction_end - window
input_window = [prediction_start, prediction_end)
```

For `training_cutoff_time: 2000-01-08T00:00:00Z`, `window: P1D`, `lag: PT0S`, and
`partition_duration: P1D`, the prediction input partition is labelled `2000-01-07`.
It must have a `_SUCCESS` marker. An optional `partition` declares its directory layout.
Subdaily partitions use the same rule; cutoff and window boundaries must align with the declared UTC grid.

## Data Directory Structure

### Expected Layout

```
data-base-dir/
├── data_prefix_1/
│   ├── dt=2000-01-01/
│   │   ├── part-00000.json.gz
│   │   ├── part-00001.json.gz
│   │   ├── # or extensionless Spark text shards like part-00000 / part-00000.gz
│   │   └── ...
│   ├── dt=2000-01-02/
│   │   └── ...
│   └── ...
├── test_data_prefix/
│   └── dt=2000-01-08/
│       └── ...
└── ...
```

### Partition Format

The default whole-day file layout is `dt=YYYY-MM-DD`. Subdaily defaults add `hour=HH`, `minute=MM` and
`second=SS` down to the resolution of `partition_duration`. To use a producer's existing directory convention,
set `partition` to a relative `strftime` pattern that preserves the complete UTC partition start. For example,
`"partition": "date=%Y%m%d"` reads `date=20000107/` for a daily source. Table partitions carry their time
intervals directly.

## Downloading Data

### Automated Download with hv

The recommended way to inspect and download data:

```bash
# Inspect declared dependencies without accessing S3
hv data dependencies inspect \
  --repo-url https://github.com/example-org/example-algorithm.git \
  --git-reference v2.0.0 \
  --scratch-dir ./temp \
  --training-cutoff-time 2000-01-08T00:00:00Z

# Download all dependencies
hv data dependencies download --all \
  --local-dir /path/to/data \
  --repo-url https://github.com/example-org/example-algorithm.git \
  --git-reference v2.0.0 \
  --scratch-dir ./temp \
  --training-cutoff-time 2000-01-08T00:00:00Z

# Download specific dependency with sampling
hv data dependencies download --name example_training_data \
  --local-dir /path/to/data \
  --repo-url https://github.com/example-org/example-algorithm.git \
  --git-reference v2.0.0 \
  --scratch-dir ./temp \
  --training-cutoff-time 2000-01-08T00:00:00Z \
  --sample-ratio 0.01
```

**What it does**:
1. Clones algorithm repo
2. Builds algorithm JAR
3. Reads algorithm-definition.json
4. Calculates required dates
5. Resolves declared S3 locations or downloads data (depending on the operation)
6. Organizes in correct directory structure

**Options**:
- `--all`: Download all dependencies (required to download)
- `--name <name>`: Download specific dependency (repeatable)
- `--sample-ratio 0.01`: Download 1% of files for testing
- `--role-arn`: Assume AWS role for S3 access

### Manual Download

For specific dates:

```bash
# Ensure AWS credentials are configured for your environment.
# (Org-specific: SSO, device auth, credential helper, etc.)
aws sts get-caller-identity

# Download single date
aws s3 sync \
  s3://example-bucket/tables/example_training_data/dt=2000-01-07 \
  /path/to/data/example_training_data/dt=2000-01-07

# Download multiple dates
for date in 2000-01-01 2000-01-02 2000-01-03 2000-01-04 2000-01-05 2000-01-06 2000-01-07; do
  aws s3 sync \
    s3://example-bucket/tables/example_training_data/dt=$date \
    /path/to/data/example_training_data/dt=$date
done
```

## Multiple Data Dependencies

State generators declare their inputs under `source_data`, each with its own window or as static data. A trainable
definition accepts only static entries there (`uri` and optional `data_prefix`); its `training.command` reads them
through `source_data_paths`.

```json
{
  "source_data": {
    "context_records": {
      "data_prefix": "example_context_records",
      "uri": "s3://example-bucket/context-records/",
      "window": "P1D",
      "lag": "PT0S",
      "partition_duration": "P1D"
    },
    "reference_data": {
      "data_prefix": "example_reference_data",
      "uri": "s3://example-bucket/reference-data/",
      "window": "P1D",
      "lag": "P1D",
      "partition_duration": "P1D"
    },
    "static_lookup": {
      "data_prefix": "example_static_lookup",
      "uri": "s3://example-bucket/static-lookup/"
    }
  }
}
```

The example is a **state generator** definition fragment. Hotvect selects each windowed input independently
and supplies the static lookup in full. For a trainable algorithm, keep only static entries in `source_data`;
then a command can read a file such as `{{ source_data_paths.static_lookup }}/schema.json`. Time-windowed
model data belongs in `train_data_spec` or `test_data_spec`. See the
[training command reference](../../../reference/algorithm-definition/index.md).

## `target=predict` uses `prediction_spec`, not `test_data_spec`

When the pipeline target is `predict`:

- Hotvect reads prediction input from `prediction_spec`
- Hotvect does **not** silently fall back to `test_data_spec`
- `AlgorithmPipeline.data_dependencies()` reports the `prediction_spec` input dependency instead of the test dependency
- in SageMaker mode, `--auto-attach-data` will therefore mount the prediction input channel rather than the test slice

The final prediction artifact is published to `prediction_spec.output_uri`; metadata and `result.json` still remain
under the normal hv-managed output directory.

## Parent-Child Data Dependencies

Parent and child algorithms have independent data dependencies:

**Parent** (`example-parent-algorithm`):
- Test data: `example_parent_test_data`
- Date: `dt=2000-01-08` (training_cutoff_time)

**Child** (`example-parent-algorithm-child-model`):
- Training data: `example_child_training_data`
- Dates: `dt=2000-01-01` through `dt=2000-01-07` (7 days)
- Test data: `example_child_test_data` **only when the child is evaluated**
- Test date: `dt=2000-01-08` (training_cutoff_time) when required

**Download both**:
```bash
hv data dependencies download --all \
  --local-dir /path/to/data \
  --repo-url https://github.com/example-org/example-algorithm.git \
  --git-reference v2.0.0 \
  --scratch-dir ./temp \
  --training-cutoff-time 2000-01-08T00:00:00Z
```

The tool automatically follows parent and child dependencies, but it does not download a child's test slice merely
because the parent has one. A child gets target `evaluate` (and therefore needs test data) only when that child enables
`predict`, `evaluate`, or `performance-test`; otherwise it gets target `parameters`. A parent using a pre-v10 training
image is the compatibility exception and forces child evaluation. See
[Parent and child algorithms](../parent-child/index.md#dependency-targets-and-data).

## Troubleshooting Data Issues

### Issue: FileNotFoundException during training

**Check**:
1. Required dates calculated correctly
2. Data exists for those dates
3. Data in correct directory structure
4. Partitions named correctly (`dt=YYYY-MM-DD`)

**Verify**:
```bash
# List available dates
ls -la /path/to/data-base-dir/data_prefix/

# Check specific date
ls -lh /path/to/data-base-dir/data_prefix/dt=2000-01-07/

# Count files
find /path/to/data-base-dir/data_prefix/dt=2000-01-07/ -type f | wc -l
```

### Issue: Wrong dates downloaded

**Problem**: Misunderstanding date calculation

**Solution**: Use the formula carefully:
```
Training end = training_cutoff_time - training_lag_days
Training start = Training end - (number_of_days - 1)
```

**Example**:
```
training_cutoff_time = 2000-01-08
training_lag_days = 1
number_of_days = 7

end = 2000-01-08 - 1 = 2000-01-07
start = 2000-01-07 - 6 = 2000-01-01

Dates: [2000-01-01, ..., 2000-01-07]  # 7 days total
```

### Issue: Partial data (some files missing)

**Check**:
```bash
# Compare with S3
aws s3 ls s3://example-bucket/tables/example_training_data/dt=2000-01-07/ | wc -l
find /path/to/data/example_training_data/dt=2000-01-07/ -type f | wc -l
```

**Fix**: Re-download (partial downloads automatically resume)

## Sample only for smoke testing

Use `--sample-ratio` to download a fraction of files from every required date partition:

```bash
hv data dependencies download --all \
  --sample-ratio 0.01 \
  [other options]
```
`0.01` means roughly 1% of files per date, not 1% of rows. A sampled dataset is suitable for build and pipeline smoke
tests, not a final quality comparison.

Before training, compare the resolved plan with the local `dt=...` directories. Keep the same `training_cutoff_time` and
override across dependency resolution, download, and execution.

## See Also

- [Parent-Child Algorithms](../parent-child/index.md) - Multiple data dependencies
- [Override Files](../override-files/index.md) - Changing number_of_training_days
- [FAQ: Data](../../../reference/faq/index.md#data)
- [CLI: hv data dependencies inspect](../../../reference/cli/index.md)
