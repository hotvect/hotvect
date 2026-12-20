---
title: Configuration reference
description: Reference for ~/.hotvect/config.json used by the unified hv CLI and compatibility commands
tags: [reference, config]
---

# Configuration reference (`~/.hotvect/config.json`)

The unified `hv` CLI reads `~/.hotvect/config.json` for common defaults such as paths, SageMaker template location,
experiment-management settings, and QA workflow defaults. The legacy `hv-ext` and `hv-qa` commands read
the same file; migrated invocations print a warning to use the canonical `hv` command.

Select one complete config for any invocation with the root option:

~~~bash
hv --config-path /etc/hotvect/dev.json schedule training tick
hv --config-path /etc/hotvect/dev.json algorithm train …
hv --config-path /etc/hotvect/dev.json exp algorithm list
hv --config-path /etc/hotvect/dev.json config show
~~~

The global `--config-path` goes before the command. `hv exp` also accepts the option immediately
after `exp`, before its subcommand:

~~~bash
hv exp --config-path /etc/hotvect/dev.json slot list
~~~

If both placements are supplied, the `exp` option selects the file. The selected file replaces
the default file; files are not merged.
Explicit command flags take precedence over corresponding config settings. The same selected file
supplies directories, SageMaker defaults, QA defaults, EMS settings and scheduler deployment settings.
QA passes the selection to child `hv` processes.

Configuration is loaded only when a command needs it. Commands such as `docs` do not require a file.
An explicitly selected missing or malformed file fails when read. An absent default file is allowed
for commands whose configuration is optional. `config init` writes to the selected path.

Algorithm definitions, compositions, generation requests and SageMaker job templates are task inputs;
`--sagemaker-config` selects a job template, not another shared Hotvect configuration.

An explicit `--config-path` takes precedence over `HOTVECT_CONFIG`, which takes precedence over
`~/.hotvect/config.json`. Set `HOTVECT_CONFIG` to use a task-local file. Use an absolute path so subprocesses
launched from another directory read the same configuration:

```bash
export HOTVECT_CONFIG="$PWD/qa-config.json"
hv config show
```

The selected file replaces the user configuration; the two files are not merged. Reading a missing file or using an
empty explicit path is an error. Child `hv` commands inherit this selection, including commands launched by `hv qa`.

## Create the file (recommended)

For a new config, initialize all directory values together:

```bash
test ! -e ~/.hotvect/config.json
hv config init \
  --data-base-dir /path/to/data \
  --output-base-dir /path/to/output \
  --scratch-dir /path/to/scratch
```

`hv config init` refuses to overwrite an existing file. Inspect and edit that file, or pass `--force` only when you
intend to replace the whole configuration; the command does not merge. Running `config init` without the three
directory flags prompts for them interactively.

You can optionally also configure experiment-management defaults at the same time:

```bash
hv config init \
  --data-base-dir /path/to/data \
  --output-base-dir /path/to/output \
  --scratch-dir /path/to/scratch \
  --experiment-management-url https://experiments.example.com \
  --experiment-management-token-provider-command "printenv EXAMPLE_TOKEN" \
  --experiment-management-token-provider-ttl-ms 3600000 \
  --experiment-management-online-results-slot example-slot-a=s3://example-bucket-a/path/to/results/ \
  --experiment-management-online-results-slot example-slot-b=s3://example-bucket-b/path/to/results/
```

!!! note "Config existence"
    For local execution, `hv algorithm train` and `hv algorithm backtest` read directory defaults from the selected config
    only when a required directory is not supplied explicitly. `train` can read `data_base_dir` and `output_base_dir`;
    `backtest` can also read `scratch_dir`. SageMaker execution can additionally read the default template path.
    No config file is required when all settings the command needs are supplied on the command line.

## Canonical JSON shape

Use the config object directly:

```json
{
  "directories": {
    "data_base_dir": "/path/to/data",
    "output_base_dir": "/path/to/output",
    "scratch_dir": "/path/to/scratch"
  }
}
```

Hotvect also accepts a top-level `config` object, including the status envelope returned by `hv config show`:

```json
{
  "config": {
    "directories": {
      "data_base_dir": "/path/to/data",
      "output_base_dir": "/path/to/output",
      "scratch_dir": "/path/to/scratch"
    }
  }
}
```

When `config` is an object, that object supplies the complete configuration; other outer fields are ignored.
Only this top-level wrapper is unwrapped. Otherwise, Hotvect uses the top-level object directly.
`hv config init` writes the direct shape.

## `databricks` (optional)

Install `hotvect[databricks]` for managed Spark generation. The CLI and periodic training tick use the same job for Spark snapshot and patch factories.

```json
{
  "databricks": {
    "job_id": 12345,
    "volume_root": "/Volumes/example_catalog/example_schema/example_volume/state-jobs"
  }
}
```

`job_id` is the positive integer ID of an existing JAR job, and `volume_root` is an absolute
`/Volumes/<catalog>/<schema>/<volume>` path with an optional subdirectory. Supply workspace credentials through
the Databricks SDK. The CLI stages the JARs, request and any local fixture files on the volume and downloads
the result. The periodic training tick records the run ID and reconciles publication on a later pass.
See the [Spark state guide](../../guides/spark-state-generation/index.md#configure-the-managed-job) for the driver
assembly, main class, exact task parameters and required access.

## `input_readiness` (optional)

Training tick uses this provider for sources that declare `readiness` instead of `_SUCCESS` markers.

```json
{
  "input_readiness": {
    "provider": "example_readiness:PublicationClient",
    "url": "https://publications.example.com"
  }
}
```

`provider` names an importable factory as `module:attribute`; tick calls it with the remaining keys as keyword
arguments. The returned object implements `ready(readiness, labels)`, which returns the ready subset of the given UTC
partition labels, and `published(readiness)`, which returns every ready label for discovery without a lower bound.
`readiness` is the source's object, passed unchanged. Install the adapter into the Python environment that
runs the tick. Provider arguments such as `url` and source fields such as `{"stream": "example_records"}`
belong to that adapter. For a publication registry, the adapter translates UTC partition starts
to the producer's version format and returns timezone-aware datetimes. Omitting a label from `ready` marks
that partition pending for this pass. Let provider errors propagate so the operator can distinguish a service
failure from an unpublished partition. See the
[worked readiness example](../../guides/training-preparation/index.md#declare-input-readiness-and-output-cadence).

## `experiment_management` (optional)

Used when Hotvect needs to call an experiment-management service and you want to provide
an external token provider (a command that prints a bearer token). `hv exp experiment results ...` also uses
this section to resolve slot-specific online-results S3 prefixes.

Example:

```json
{
  "experiment_management": {
    "url": "https://experiments.example.com",
    "token_provider_command": "printenv EXAMPLE_TOKEN",
    "token_provider_ttl_ms": 3600000,
    "worker_token_secret_id": "dev/ems/token",
    "connect_timeout_seconds": 5.0,
    "read_timeout_seconds": 15.0,
    "online_results": {
      "slots": {
        "example-slot-a": {
          "s3_base_prefix": "s3://example-bucket-a/path/to/results/"
        },
        "example-slot-b": {
          "s3_base_prefix": "s3://example-bucket-b/path/to/results/"
        }
      }
    }
  }
}
```

The timeout fields are optional. If omitted, Hotvect uses a 5 second connect timeout and a 15 second read timeout
for service calls.

`worker_token_secret_id` is required for `hv exp algorithm train` and manual `hv schedule training retry/backfill`.
It names the Secrets Manager token secret
readable by the SageMaker execution role, so the job can register its completed parameters after the CLI exits.
Only the secret reference is sent to the job; `token_provider_command` still authenticates the invoking CLI.

The `online_results.slots` mapping is optional unless you want to use `hv exp experiment results ...` without
passing `--s3-base-prefix`. In that case, Hotvect resolves `experiment_id -> slot ->
experiment_management.online_results.slots.<slot>.s3_base_prefix`.

## `directories`

- `data_base_dir`: used by local execution (`hv algorithm train`, local `hv algorithm backtest`) to locate training/test data
- `output_base_dir`: used as default output destination for local runs
- `scratch_dir`: used by `hv algorithm backtest` for temp checkouts/builds and staging artifacts

## `sagemaker`

Optional SageMaker defaults:

- `sagemaker.sagemaker_config_template`: default path used when `--sagemaker-config` is omitted in `hv algorithm train --sagemaker` / `hv algorithm backtest --sagemaker`.

Example:

```json
{
  "directories": {
    "data_base_dir": "/path/to/data",
    "output_base_dir": "/path/to/output",
    "scratch_dir": "/path/to/scratch"
  },
  "sagemaker": {
    "sagemaker_config_template": "~/.hotvect/sagemaker-template.json"
  }
}
```

## `parameter_store`

The top-level S3 prefix for parameter discovery and publication, shared by `hv algorithm train`, `hv algorithm backtest`
(including QA backtests) and `hv schedule training tick`. `train` and `backtest` accept `--parameter-store` to override
it for one invocation; writes outside scheduled jobs require `--publish`.

## `schedule`

Deployment settings for `hv schedule training tick` and `hv schedule evaluation tick`, in the same file as the
top-level `parameter_store` for training; evaluation-only commands do not require it. Training input roots, windows, lags and cadence stay in algorithm definitions. Unknown keys are rejected. The
[guide](../../guides/training-preparation/index.md#configuration) has an example and the semantics.

| Key | Requirement |
| --- | --- |
| `data_environment` | Required. Each input `uri` map must contain this exact, case-sensitive key. |
| `control_prefix` | Required S3 prefix; neither it nor `parameter_store` may be a bucket root, and they must not overlap. |
| `job_name_prefix` | Required; 1-24 alphanumeric or hyphen characters. |
| `sagemaker_training_job_definition` | Object, required unless top-level `databricks` is configured. Can be empty. Shared-config fields override the algorithm's SageMaker settings. Every SageMaker job's merged configuration must supply native requirements such as `RoleArn`. |
| `sagemaker_training_job_overrides` | Optional map from `algorithm@version-specifier` to a SageMaker job-definition fragment, for example `ranker@>=9.3,<10` or `ranker@==9.3.4`. Uses PEP 440 matching; multiple matching entries fail. Applied after algorithm and schedule-wide settings; attempts to replace Hotvect-owned execution fields are rejected. |
| `max_attempts` | Automatic scheduled attempts per job; integer of at least 1, default 2. Manual commands submit each ready job once, without recovery state. |
| `max_running_jobs` | Optional integer of at least 1. Caps automatic jobs separately in training and evaluation, or submissions within one manual invocation. |
| `domain_model_jar_s3_uris` | Optional list of unique S3 URIs. |
| `slot_evaluation` | Optional object; required for evaluation commands. Contains `report_prefix` and a nonempty `slots` map. |

Each evaluation slot requires `request_data_spec` (`uri`, `window`, `lag`, `partition_duration`, optional
`partition`, `debug_data_json_pointer` and `assignment_key_json_pointer`; required `request_time_json_pointer`), `history_prefix`, `evaluation_interval`, `evaluation`, and a
`sagemaker_training_job_definition` object, which may be empty. `debug_data_json_pointer` locates the debug object
or JSON-encoded object containing `__serving_selection`; it defaults to `""` (the whole record).
The merged shared/slot definition supplies the image, role and other native SageMaker settings. The result prefix must not overlap
`control_prefix`. See [Evaluate serving slots](../../guides/slot-evaluation/index.md#configure-the-schedule) for a
complete example and the committed state contract. `evaluation: {}` selects the default metrics; custom metrics use
named `evaluation.projects` independent of candidate algorithms. Training and evaluation have separate ticks and
recovery records, with shared submission and retry rules.

### Slot request debug data

`debug_data_json_pointer` belongs to each slot's `request_data_spec`, not an algorithm definition. For example:

```json
{
  "uri": "s3://example-bucket/requests/search/",
  "window": "P1D",
  "lag": "PT0S",
  "partition_duration": "PT1H",
  "debug_data_json_pointer": "/metadata/debug",
  "request_time_json_pointer": "/occurred_at",
  "assignment_key_json_pointer": "/customer_id"
}
```

The RFC 6901 debug pointer selects the entire payload containing `__serving_selection`, when logged. The payload can be
an object or a JSON string encoding one. With a nonempty pointer, the decoder receives the original request line,
including debug data and outcomes. With the default `""`, it receives the whole record minus top-level
`__serving_selection`. Missing/null selections use historical estimation when request time and variants/assignment key permit; otherwise they count as coverage gaps. Malformed payloads fail. A configured
path never falls back to a top-level selection. The worker uses the pointers from the frozen target. Export does not read request rows.

See the [payload examples](../../guides/slot-evaluation/index.md#locate-the-requests-debug-payload) and
[coverage contract](../../guides/slot-evaluation/index.md#coverage-gaps-and-input-errors).

### Ordered instance choices

Job definitions support `HotvectSubmissionOptions.PreferredInstanceTypes` for ordered instance choices. Higher-priority
scalar/list choices replace inherited choices; fallback occurs only after a `ResourceLimitExceeded` creation rejection,
within one scheduler attempt. See the [configuration guide](../../guides/training-preparation/index.md#configuration).

## `qa` (optional)

Workflow-specific defaults for `hv qa` live under `qa.run`. They keep release execution mechanics out of ordinary
algorithm settings. For the workflow and criteria model, see
[Release QA validation with hv qa](../../guides/hv-qa-release-validation/index.md).

This is a safe minimal local configuration:

```json
{
  "directories": {
    "data_base_dir": "/path/to/backtest-data",
    "output_base_dir": "/path/to/hotvect-output",
    "scratch_dir": "/path/to/hotvect-scratch"
  },
  "qa": {
    "run": {
      "defaults": {
        "backtest_days": 7,
        "evaluation_criteria": "noninferiority"
      },
      "execution": {
        "algo_repo_url": "/path/to/algorithm-repository",
        "data_base_dir": "/path/to/backtest-data",
        "scratch_dir": "/path/to/hv-qa-scratch"
      },
      "system_performance": {
        "runner": "local",
        "max_threads": 2,
        "trials": 7
      },
      "backtest": {
        "runner": "local"
      }
    }
  }
}
```

### Defaults and execution context

- `qa.run.defaults.backtest_days`, `evaluation_criteria`: optional defaults for `hv qa candidate start`.
  `backtest_days` otherwise defaults to 7. `hv qa` discovers the latest contiguous control test-data window unless
  `--last-test-date` explicitly selects one. Use the versioned built-in criteria `exact`, `noninferiority`, or
  `superiority`.
- `qa.run.execution.algo_repo_url`: shared default repository. `control_algo_repo_url` and
  `treatment_algo_repo_urls` select per-arm repositories; the treatment list must follow `--treatment` order.
- `qa.run.execution.parameter_source`: shared fixed-parameter source for parameter-backed stages, including `exact`.
  When omitted, the first parameter-backed stage derives the control parameter from experiment management.
- `qa.run.execution.algorithm_name`, `encode_algorithm_name`: optional names; `hv-qa` derives them from the control
  artifact when needed. `--encode-algorithm-name` selects the audit or encoding target directly.
- `qa.run.execution.source_path`, `predict_source_path`, `performance_source_path`, `encode_source_path`: shared
  input paths. Stage-specific paths fall back to `source_path` and then to the relevant test-data specification.
  `--source-path` supplies the shared input directly. Automatic source and date discovery runs only when a
  requested stage needs it.
- `qa.run.execution.data_base_dir`, `scratch_dir`: defaults for local realistic backtests; the top-level
  `directories` values are fallback defaults.

Per-reference parameters and system-performance sources are intentionally CLI-only. Pass
`--control-parameter-source` plus one `--treatment-parameter-source` per treatment, and likewise for
`--control-performance-source-path` / `--treatment-performance-source-path`.

### System performance

`qa.run.system_performance` accepts:

- `runner` (`auto`, `local`, or `sagemaker`), `trials` (default `7`), `max_threads`, and `poll_seconds` (default `60`);
- `sagemaker_job_prefix`, `sagemaker_config`, `role_arn`, `assume_role_arn`, `s3_output_base`, `instance_type`,
  `volume_gb`, `max_runtime_seconds`, and `training_image` for remote execution; and
- `samples`, `sample_pool_size`, `target_rps`, `target_throughput_fraction`, and `workload_mode` only when they
  exactly match each compared algorithm's committed performance-test specification.

The committed algorithm definition remains authoritative for those last five comparison fields. Omit them from
ordinary config so an accidental mismatch fails clearly rather than silently changing the benchmark.

### Realistic backtests

`qa.run.backtest` accepts `runner`, `algorithm_overrides`, `no_performance_test`,
`performance_test_samples`, `performance_test_sample_pool_size`, and the same SageMaker transport fields as system
performance, plus `auto_attach_data_default_s3_base`, `auto_attach_data_environment`, and `poll_seconds`.
`domain_model_jars` is a list of local common domain-contract JAR paths, staged automatically for SageMaker.
`retrain: true` forces root training for each comparison run. QA backtests use the top-level `parameter_store`
for reuse and do not publish new final parameters.

QA's production-default control mode explicitly pins historical ZIPs using `with_parameter`. That mode cannot be
combined with store-backed discovery; use a config without `parameter_store` for those pinned-control comparisons.

For a standard noninferiority or multi-day QA run, leave `no_performance_test` unset (its default is `false`) and do
not set the two performance-test override fields unless they exactly match the committed specification. Backtest
overrides can be omitted, supplied once for every arm, or supplied once per arm in control-then-treatment order.

### Run-state location and precedence

- These values are used by `hv qa candidate start`; `hv qa evaluate` intentionally requires `--proof-dir`,
  `--last-test-date`, `--days`, and `--criteria` explicitly.
- Public `hv qa candidate start` flags override matching defaults, while execution mechanics remain in this namespace.
- Without `--work-dir`, run state is written beneath `directories.output_base_dir` at
  `meta/hv-qa/runs/<run-id>/`.
- Top-level `sagemaker.sagemaker_config_template` is the fallback template when the corresponding QA SageMaker
  template is omitted.

## Environment variables (common in automation)

- `AWS_DEFAULT_REGION`: region used for SageMaker APIs
- `AWS_PROFILE`: select a named profile (if you have multiple roles/accounts configured)

Related: [Install Hotvect](../../guides/quickstart/index.md) for initial setup and
[Command-line interfaces](../cli/index.md) for precedence and command-specific flags.
