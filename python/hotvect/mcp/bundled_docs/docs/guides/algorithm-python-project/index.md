---
title: Python projects for training and evaluation
description: Run training code and metrics from bundled or pinned external Python projects.
tags: [python, training, evaluation, metrics, uv]
---

# Python projects for training and evaluation

Training scripts and custom metrics can use a Python project bundled in the algorithm
JAR, a local directory or archive, a shared Git repository, or an S3/HTTPS archive. Each project owns its
implementation and locked Python dependencies. Hotvect prepares its environment,
invokes the training command or metric function, and collects the outputs.

## Bundled algorithm project

This is a minimal project to copy into an algorithm repository's `src/main/python`.
Hotvect discovers the project at the fixed `python/` directory inside the algorithm JAR.
This example contains a locked, dependency-free custom metric. Training scripts can live
beside `pyproject.toml` and use the same environment.

Add this resource alongside your existing Maven resources:

```xml
<resource>
    <directory>src/main/python</directory>
    <targetPath>python</targetPath>
    <filtering>false</filtering>
    <excludes>
        <exclude>.venv/**</exclude>
        <exclude>**/__pycache__/**</exclude>
    </excludes>
</resource>
```

Add to the algorithm definition:

```json
{
  "evaluation": {
    "include_defaults": true,
    "metrics": {"roc_auc": {"enabled": false}},
    "functions": ["evaluation/custom_metrics.py:sum_reward"]
  }
}
```

`evaluation/custom_metrics.py` is relative to the Python project root (`src/main/python` in
the repository). Hotvect calls `sum_reward` with the prediction path. It returns
`{"sum_reward": {"value": total}}`. Every function returns a non-empty dictionary
of metric names and estimates. Each key becomes a metric in the report.
To replace a built-in metric, disable it in `evaluation.metrics` and return its
name from the function. Set `include_defaults` to `false` to select built-ins individually.

Run a normal `hv algorithm backtest` or `hv algorithm train` with this algorithm
artifact. No custom job or Hotvect source change is needed for a new metric.
To run the same metrics on saved predictions, select the algorithm by JAR and name.

```bash
hv algorithm evaluate --source-path predictions --dest-path evaluation.json \
  --algorithm-jar algorithm.jar --algorithm-name my-ranker
```

Use the same `--algorithm-override` as the backtest if it changes the evaluation.
With only `--source-path` and `--dest-path`, Hotvect runs its default built-in metrics.

For training, add a script and refer to the prepared interpreter:

```json
{
  "training": {
    "command": "\"{{ python_executable }}\" train.py --input \"{{ encoded_data_file_path }}\" --output \"{{ parameter_output_path }}\""
  }
}
```

Hotvect runs this command from the extracted project directory. Template paths
are absolute, and `python_project_path` is also available. Write model files to
`parameter_output_path` and temporary files to `scratch_dir`; the project directory
and environment are reused across dates and can be shared by concurrent folds.

Add dependencies to `pyproject.toml`, then run `uv lock` from `src/main/python` and
commit `uv.lock`. Every imported third-party library must be declared, including
Hotvect if your scripts import it. The project does not inherit Hotvect's installed
packages. A compatible interpreter and `uv` must already be on the execution image;
Hotvect does not download another Python version. Runtime index access must allow
installing the locked dependencies. Keep credentials out of the project and lockfile.

Java's `RewardFunction` converts outcomes into per-action rewards before predictions
are written. The `sum_reward` metric only aggregates those emitted values;
outcome-to-reward rules belong in the Java reward function. To group a metric by
device or category, read the saved request or action `additional_properties` with
`iter_records()`. If prediction omitted a required attribute, expose it in the
appropriate properties and regenerate the predictions. Changing the Java reward
function also requires fresh predictions.

## External training project

Use `training.project` to select an independent trainer and `training.command` to invoke it:

```json
{
  "training": {
    "project": "git+https://github.com/your-team/model-training.git@v1.2.3#subdirectory=python",
    "command": "\"{{ python_executable }}\" train.py --input \"{{ encoded_data_file_path }}\" --output \"{{ parameter_output_path }}\""
  }
}
```

`training.command` runs from the selected project's directory using its prepared
interpreter. All template paths are absolute. Write model files to
`parameter_output_path` and temporary files to `scratch_dir`. The trainer can expose
its own CLI and needs no Hotvect import. Hotvect's image provides Python, CUDA and
system libraries; the project declares and locks its Python dependencies.
`training.project` requires `training.command`.

When `training.project` is omitted, training uses the bundled project when present.
Training and evaluation select sources independently. Identical project contents
reuse one prepared environment. Each dependency retains its own training declaration.

The top-level `training_command` remains supported but is deprecated starting in v11
11.6.0. Definitions and override fragments normalize it to `training.command` before
merging, so either spelling can override the other. Supplying both command spellings
in the same definition or fragment is an error. Use `training.command` in new definitions.
SageMaker sends command-only trainers as `training_command` so older workers can run
them. Bundled or external Python project training and algorithm-declared evaluation
require Hotvect 11.6.0 or later on v11, or 12.2.0 or later on v12. When a dependency JAR embeds
overrides, the submitter checks that an older worker can rebuild the same trainers
before dispatching the job.

Use an algorithm-definition override to select a trainer for an experiment, including
an appropriate `hyperparameter_version` when changing training behaviour. Existing
model cache identities still apply. A local cache hit skips project preparation;
SageMaker submission resolves declared external projects before dispatch.

## Project source URLs

`training.project` and every `evaluation.projects.<name>` accept the same source string,
following uv/pip direct-URL conventions:

| Source | Example |
| --- | --- |
| Local directory | `./trainer` or `file:///absolute/path/trainer` |
| Local ZIP or tar archive | `./trainer.tar.gz` or `file:///absolute/path/trainer.zip` |
| Git over HTTPS | `git+https://github.com/team/trainer.git@v1.2.3` |
| Git over SSH | `git+ssh://git@github.com/team/trainer.git@main` |
| Local Git repository | `git+file:///absolute/path/repo@main` |
| HTTPS archive | `https://example.org/trainer.zip` |
| S3 archive | `s3://your-bucket/trainers/trainer.tar.gz` |

Git accepts a commit, tag or branch after `@`; omitting it selects `HEAD`. Append
`#subdirectory=python` for a nested project. Archives optionally accept
`#sha256=<64-character checksum>`; combine options with `&`. Without `subdirectory`,
an archive with one wrapper directory uses that directory as the project root.
The selected root must contain `pyproject.toml` and `uv.lock`.
Relative local paths resolve from the submission process's working directory.
Git and downloads use normal runtime credentials; do not embed secrets in URLs.

Each source is resolved once per local output cache and reused across dates and workers
sharing that cache. Use a fresh output base to pick up a moved branch, tag or changed
local project. Source provenance records the resolved Git commit.
Before SageMaker dispatch, Git URLs are pinned to resolved commits and local sources
(including local Git) are staged as S3 archives. HTTPS/S3 archive URLs are used as
addressed; use a versioned URI or `#sha256=` when the bytes behind a URL may change.
This includes dependency algorithms' selected projects. Submitting hosts need source
credentials; jobs need access to remote sources and dependency indexes.

## Evaluation configuration

`evaluation.default_arguments` accepts the standard evaluator's `ks`, `diversity_ks`,
and `missing_reward_policy`. Metric names such as `ndcg_at_10` refer to individual
outputs, not whole families. To enable only one built-in, set `include_defaults: false`
and declare its name with `{"enabled": true}` in `evaluation.metrics`.
Hotvect validates these names against its built-in metrics.
Use `null` in `ks` to request the full-ranking metrics `ndcg_at_all` and `map_at_all`.

List each custom evaluator in `evaluation.functions` as a project-relative
`"file.py:function"` string. Use an object with `function` when supplying
`arguments` (keyword arguments), `project` (a named external project) or `enabled`.
The bundled algorithm project is the default. Each function receives an absolute
`pathlib.Path` and returns its own metric names.
It can import helpers from the project root or installed project packages. Use absolute
imports for helper modules. Each estimate must contain a finite JSON number in `value`, with
optional paired `ci95_lower` and `ci95_upper` bounds containing the value. Exceptions,
missing code, and invalid estimates fail the evaluate stage. Prints and tracebacks go
to the stage log; the worker exchanges results through JSON files.

Names use letters, digits, underscores, hyphens or `@`, start with a letter, and must
not collide with report metadata or system metrics. Custom metrics flow through
quality export, comparison, and plotting without a Hotvect metric-name allowlist.

Do not combine `evaluation` with an explicit
`hotvect_execution_parameters.evaluation_function`. Existing algorithms without
`evaluation` retain their existing evaluation behavior.

## Shared evaluation projects

Register sources under `evaluation.projects`, then select a project for each shared
metric. Bundled metrics and standard metrics can run alongside them:

```json
{
  "evaluation": {
    "include_defaults": true,
    "projects": {
      "shared": "git+https://github.com/your-team/offline-evaluation.git@v1.2.3#subdirectory=python"
    },
    "functions": [
      {
        "function": "metrics/revenue.py:retained_revenue",
        "project": "shared",
        "arguments": {"cutoff": 10}
      },
      "evaluation/custom_metrics.py:sum_reward"
    ]
  }
}
```

Sources use the [same URL syntax as training](#project-source-urls), including local
paths, Git refs, archives and optional subdirectories and archive checksums.

Project names start with a letter and contain letters, digits, underscores or hyphens.
The name `algorithm` is reserved for the bundled project. A metric cannot select an
undeclared project. A disabled metric does not download or prepare its project.
Each algorithm, including dependencies, retains its own project declarations.

Supply the same `evaluation.projects` and metric declarations through the existing
algorithm-definition override to compare different algorithms with one evaluator
revision. The declaration pins the implementation and its arguments. For a fair
comparison, the inputs and Java reward functions must also have the intended common
semantics: selecting a shared Python project does not change rewards already emitted
in prediction files.

Declared evaluations record `evaluation_policy.definition_sha256`, a fingerprint of
the effective standard metric selection and Hotvect version, missing-reward policy,
and custom functions, arguments, named outputs and project contents (including the dependency lock).
Project aliases, cache paths and unrelated algorithm settings do not affect it.
`hv metrics compare-quality` rejects differing fingerprints, or a missing fingerprint
when another contributing result has one. In multi-day comparisons, the check applies
only to records contributing the compared quality metrics on the paired dates;
performance-only runs and unrelated diagnostics do not block the comparison.
This check covers the evaluation definition;
dataset and Java reward semantics remain the experiment owner's responsibility.
Raw metric files without fingerprints can still be compared, without this verification.
`hv metrics plot` also uses the fingerprint when runs declare the same functions in a
different order. Each result file retains the original declaration.

Overrides use the normal [definition merge rules](../../reference/algorithm-definition/index.md#override-semantics).
An override that supplies `evaluation.functions` replaces the whole list. Use an empty
list to clear inherited functions. Omitting the field retains the existing functions.

### Use the evaluator independently

From the evaluator project directory, add the released SDK from an accessible package index.
Set `HOTVECT_PACKAGE_INDEX` to the index URL before running:

```bash
uv add --index "$HOTVECT_PACKAGE_INDEX" hotvect-sdk
```

Commit `pyproject.toml` and `uv.lock` so the evaluator uses the same SDK source and version.
The SDK's only runtime dependency is `orjson`.
`PredictionReader.iter_records()` yields full JSON objects, including requests with
empty results, action IDs and algorithm-specific properties. `iter_rows()` yields
the same typed ranking rows used by the standard evaluator. Both methods handle
single prediction files, shard directories and gzip.

```python
from pathlib import Path

from hotvect_sdk.evaluation import MetricEstimate
from hotvect_sdk.predictions import PredictionReader


def sum_reward(prediction_path: Path) -> dict[str, MetricEstimate]:
    records = PredictionReader(prediction_path).iter_records()
    total = sum(action["reward"] for record in records for action in record["result"])
    return {"sum_reward": {"value": total}}
```

The `sum_reward` estimate contains `value` and can also include both 95% confidence bounds.
A shared evaluation project can expose its own CLI or call the function directly.

```bash
uv sync --locked --no-dev
uv run --no-sync python -c \
  'from pathlib import Path; from evaluation.custom_metrics import sum_reward; print(sum_reward(Path("/absolute/predictions")))'
```

Run this from the example project's root. An existing evaluator with a different
CLI or input format needs an adapter function in that project. Source resolution,
environment preparation, and metric execution are Hotvect infrastructure; metric
definitions and domain logic stay in the evaluator project.

### Compute multiple metrics in one pass

Register the function once. Hotvect calls it with the prediction path and reports each
key in the returned dictionary as a separate metric.

```json
{
  "evaluation": {
    "include_defaults": false,
    "functions": ["evaluation/custom_metrics.py:summarize_predictions"]
  }
}
```

```python
from pathlib import Path

from hotvect_sdk.evaluation import MetricEstimate
from hotvect_sdk.predictions import PredictionReader


def summarize_predictions(prediction_path: Path) -> dict[str, MetricEstimate]:
    reward = 0.0
    requests = 0
    for record in PredictionReader(prediction_path).iter_records():
        requests += 1
        reward += sum(action["reward"] for action in record["result"])
    return {"total_reward": {"value": reward}, "request_count": {"value": requests}}
```

This evaluates `total_reward` and `request_count` in one read of the predictions.
Returned names follow the same rules as declared metric names. Each name must be
unique across custom evaluators and enabled standard metrics.

## Runtime and reproducibility

Hotvect discovers the fixed `python/` directory in the same canonical JAR that supplies
the algorithm **definition**, including definitions supplied by additional JARs. Its
contents come from `src/main/python`. Every packaged project requires `pyproject.toml`
and `uv.lock`; incomplete projects fail setup. `uv sync --locked --no-dev` prepares a private
virtual environment using the Hotvect process's Python interpreter. Stale locks and
incompatible interpreter requirements fail. External projects use the same locked
environment preparation. Built-in metrics run in Hotvect's environment; each custom
project runs in its own prepared environment. `training.project` selects the training
environment independently of evaluation projects.

Prepared environments live under `<output_base>/.python-projects`, keyed by project
content, executable bits and interpreter/platform. Executable bits recorded in Unix
ZIP entries are preserved for project scripts and helpers. A process lock serializes
setup; a failed setup is not reused. Reuse is within that local output base (including backtest dates on the
same host), not across separate SageMaker instances. Resolved source archives are cached
under its `sources/` directory, with a separate lock serializing downloads. Failed
downloads, invalid checksums, and missing project files fail without using another
source. Evaluation metadata records `python_projects` by project name, including the
source, archive hash for external sources, project and lock hashes, and interpreter.
The same provenance is retained in quality exports and report source metadata.
Training metadata records its selected project's provenance under `python_project`.

Dependencies are still installed at runtime by `uv`. Selecting an S3 source does not
restrict dependency downloads to S3 or remove the need for index access. Projects can
use dependencies already present in a runtime's uv cache, but must still declare and
lock them. A virtual environment isolates Python dependencies; it is not a security
sandbox. Built-in metric implementations remain part of Hotvect in this change.

This is an offline Python extension, with no Java serving API change. The v11 addition
can be ported to v12 with the same algorithm declaration and function contract.

## Testing an unreleased Hotvect build

Build a wheel from the reviewed branch. A SageMaker custom payload can install that
wheel and invoke the normal pipeline inside an existing training image. Include the
algorithm JAR and test input with the payload, and record the commit and artifact
hashes. This tests the change without merging, publishing a package, or replacing an
image. Custom jobs are a development test route; released support runs through the
normal Hotvect pipeline.

### Remote source bindings

Regular SageMaker submission and scheduled training freeze every selected external Python source once per job
attempt. The offline source manifest carries `python_project_sources`, mapping declared sources to pinned Git
commits or checksummed archives. Local projects are staged as archives. Definitions retain their declared sources,
and shared children retain independent ownership. Workers use the manifest bindings for training and evaluation.
Recovering an existing scheduled attempt reuses its original manifest even if a mutable source has since changed.
