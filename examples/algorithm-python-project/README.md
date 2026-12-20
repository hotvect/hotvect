# Algorithm-owned Python project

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

## Read predictions with the algorithm SDK

The SDK version of the example is in `sdk_metrics.py`. From this example directory,
copy it into the project and add the released SDK from an accessible package index.
Set `HOTVECT_PACKAGE_INDEX` to the index URL before running:

```bash
cp sdk_metrics.py src/main/python/evaluation/
cd src/main/python
uv add --index "$HOTVECT_PACKAGE_INDEX" hotvect-sdk
```

List `evaluation/sdk_metrics.py:sum_reward` in `evaluation.functions`. Commit the
updated `pyproject.toml` and `uv.lock` with the evaluator. The SDK shares shard
selection and gzip support with the built-in evaluator. Its raw records include
the saved action IDs and any custom properties emitted by the algorithm.

For an unreleased checkout, build the wheel with `uv build --package hotvect-sdk
--wheel` from Hotvect's `python/` directory. Copy the wheel into the evaluator's
`src/main/python/` and pass that relative wheel path to `uv add`. Include the
wheel when bundling the project so that the lock also works after extraction.

## Share the project outside an algorithm JAR

This project can also live in a standalone Git
repository or ZIP archive. Add a named source and select it for a metric:

```json
{
  "evaluation": {
    "projects": {
      "shared": "git+https://github.com/your-team/offline-evaluation.git@v1.2.3"
    },
    "functions": [
      {"project": "shared", "function": "evaluation/custom_metrics.py:sum_reward"}
    ]
  }
}
```

The selected project root must contain `pyproject.toml` and `uv.lock`. Append
`#subdirectory=python` for a nested project. Git URLs accept tags, branches, commits
or default HEAD. Local directories, local ZIP/tar archives, and S3/HTTPS archives use
the same source-string interface; archive `#sha256=...` checksums are optional.
Function references without a project use the bundled code.

To use an independent trainer, select its source separately with `training.project`:

```json
{
  "training": {
    "project": "git+https://github.com/your-team/model-training.git@v1.2.3",
    "command": "\"{{ python_executable }}\" train.py --input \"{{ encoded_data_file_path }}\" --output \"{{ parameter_output_path }}\""
  }
}
```

The trainer project must contain its own `pyproject.toml`, `uv.lock` and `train.py`.
Omitting `training.project` uses the bundled project when present. Training and
evaluation select their sources independently; the image supplies Python, CUDA and
system libraries. The top-level `training_command` remains supported but is deprecated
in v11 11.6.0. Use `training.command` in new definitions; do not supply both spellings
in one definition or override fragment.

See the [project guide](../../python/hotvect/mcp/bundled_docs/docs/guides/algorithm-python-project/index.md)
for source configuration, standalone invocation, caching, and provenance.
