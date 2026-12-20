---
title: Automatic SageMaker InputDataConfig
description: Design reference for automatically constructing SageMaker InputDataConfig entries from algorithm metadata
tags: [design, sagemaker, data-dependencies]
difficulty: advanced
estimated_time: 10 minutes
related_docs:
  - ../../guides/sagemaker-backtests/index.md
  - ../sagemaker-configuration/index.md
---

# Automatic SageMaker InputDataConfig

This is an internal design reference. For the workflow, see
[Run backtests on SageMaker](../../guides/sagemaker-backtests/index.md).

## Current Solution (Framework-Integrated)

Hotvect now owns InputDataConfig construction for flows that enable auto-attach. Whenever you run in SageMaker mode with auto-attach enabled, the framework automatically:

1. Builds the algorithm JAR (as before)
2. Uses `AlgorithmPipeline.data_dependencies()` to discover required datasets
3. Resolves the S3 URI for each dependency
4. Appends missing channels to the provided SageMaker config (in-memory copy)

This leverages information already available inside the backtest pipeline and avoids extra repo clones or CLI scripting.

### CLI Options

| Option | Purpose |
|--------|---------|
| `--auto-attach-data-default-s3-base <uri>` | S3 base for inputs that omit `uri`, such as `s3://example-bucket/tables/`. |
| `--auto-attach-data-environment <env>` | Exact, case-sensitive key in each input `uri` map. The default is `production`. |

These options are documented in `hv algorithm backtest --help`, `hv algorithm train --help`, and in the CLI docs under `reference/cli/index.md`.

### Flow In BacktestPipeline

1. Options are stored when `BacktestPipeline` is constructed.
2. During `_execute_on_sagemaker`, for each scheduled training job:
   - Dependencies are fetched via `algorithm_pipeline.data_dependencies()`.
   - `_attach_input_data_config()` deduplicates channel names and resolves S3 URIs.
   - Each auto-attached channel is logged (`channel`, `S3Uri`).
3. The job-specific copy of the SageMaker config is mutated; the original template remains untouched.

### `target=predict` note

When `hv algorithm train --target predict` is used:

- `AlgorithmPipeline.data_dependencies()` reports the `prediction_spec` input dependency instead of the normal test
  dependency
- SageMaker auto-attach therefore mounts the prediction input slice, not the evaluation test slice
- the final prediction artifact is still written by the pipeline itself to `prediction_spec.output_uri`
- if `prediction_spec.output_uri` is a map, the selected environment key must match exactly

### S3 URI Resolution Rules

SageMaker input channels require an S3 source. Resolution depends on what the input declares.

| Input declaration | Resolution |
| --- | --- |
| `"uri": "s3://example-bucket/offers/"` | Use this S3 prefix directly. |
| `"uri": {"production": "s3://example-bucket/offers/", "test": "s3://example-test-bucket/offers/"}` | Select the exact environment key. With `--auto-attach-data-environment test`, the channel reads `s3://example-test-bucket/offers/`. A missing key fails even when a default S3 base is supplied. |
| No `uri` field | Require `--auto-attach-data-default-s3-base` and append `<data_prefix>/`. |

`hv data dependencies inspect --remote` uses the same rules with the `production` key and `--s3-base-dir` as its base option.

### Logging

For each newly created channel we emit:

```
Auto-attach InputDataConfig channel 'hv-input-0' with S3 URI 's3://example-bucket/tables/example_test_data/'
```

If a dependency’s channel is already present in the template, we skip it without logging an addition (ensuring templates with hand-crafted channels remain intact).

## Optional: Inspecting Dependencies

Use `hv data dependencies inspect --remote --format sagemaker` as an **optional diagnostic tool**:

```bash
hv data dependencies inspect --remote --format sagemaker \
  --repo-url https://github.com/example-org/example-algorithm.git \
  --git-reference v2.0.0 \
  --scratch-dir ./temp \
  --training-cutoff-time 2000-01-08T00:00:00Z \
  > deps.json
```

This can be useful for auditing the discovered dependencies or sharing them in reviews, but it is no longer a required step in the backtest workflow.

## Updated Workflow

1. Copy the SageMaker template to the scratch directory (configuration protection policy still applies).
2. Invoke `hv algorithm backtest` with `--sagemaker`, a valid `--sagemaker-job-prefix`, and `--sagemaker-config <copied-file>`. Example:

```bash
hv algorithm backtest \
  --git-reference v2.0.0 \
  --git-reference v1.0.0 \
  --algo-repo-url ${repo_url} \
  --output-base-dir ${output_dir} \
  --scratch-dir ${scratch_dir} \
  --training-cutoff-time ${test_date} \
  --sagemaker \
  --sagemaker-job-prefix example-backtest \
  --sagemaker-config ${scratch_dir}/sagemaker-config.json \
  --auto-attach-data-default-s3-base s3://example-bucket/tables/
```

3. The framework augments the config before each job submission. There is no longer any need to edit JSON files manually.
