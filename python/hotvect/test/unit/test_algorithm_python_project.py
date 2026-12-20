import json
import shutil
import stat
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from unittest.mock import patch

import pytest

from hotvect.evaluation.configuration import resolve_evaluation
from hotvect.evaluation.conversion import evaluation_metric_values, extract_evaluation
from hotvect.evaluation.evaluation import standard_evaluation
from hotvect.extra.commands.metrics import _common_evaluation_specification, _load_evaluation_file
from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext
from hotvect.python_project import prepare_python_project

EXAMPLE = Path(__file__).resolve().parents[4] / "examples/algorithm-python-project/src/main/python"
DEFINITION = {
    "algorithm_name": "test-algo",
    "algorithm_version": "1.0.0",
    "algorithm_factory_classname": "example.Factory",
}
PREDICTIONS = {
    "example_id": "one",
    "result": [
        {
            "rank": 1,
            "score": 0.9,
            "reward": 20,
            "additional_properties": {"online": {"algorithm": {"rank": 2, "score": 0.5}}},
        },
        {
            "rank": 2,
            "score": 0.4,
            "reward": 0,
            "additional_properties": {"online": {"algorithm": {"rank": 1, "score": 0.8}}},
        },
        {
            "rank": 3,
            "score": 0.1,
            "reward": 10,
            "additional_properties": {"online": {"algorithm": {"rank": 3, "score": 0.1}}},
        },
    ],
}


def make_jar(path, files=None, definition=None, *, include_project=True):
    content = (
        {f"python/{p.relative_to(EXAMPLE)}": p.read_bytes() for p in EXAMPLE.rglob("*") if p.is_file()}
        if include_project
        else {}
    )
    content["test-algo-algorithm-definition.json"] = json.dumps(definition or DEFINITION)
    content.update(files or {})
    with zipfile.ZipFile(path, "w") as jar:
        for name, value in content.items():
            jar.writestr(name, value)
    return path


def run(**kwargs):
    subprocess.run(kwargs.pop("cmd"), check=True, **kwargs)


@pytest.fixture(autouse=True)
def uv_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    monkeypatch.setenv("UV_OFFLINE", "1")


def pipeline(tmp_path, evaluation, files=None, *, extra_definition=None, include_project=True):
    definition = DEFINITION | {"evaluation": evaluation} | (extra_definition or {})
    jar = make_jar(tmp_path / "algorithm.jar", files, definition, include_project=include_project)
    ctx = AlgorithmPipelineContext(jar, tmp_path / "data", tmp_path / "meta", tmp_path / "out")
    result = AlgorithmPipeline(ctx, "test-algo", date(2000, 1, 1), evaluation_func=None)
    dest = Path(result.test_result_file_path())
    dest.mkdir(parents=True)
    (dest / "part-00000.jsonl").write_text(json.dumps(PREDICTIONS) + "\n")
    return result


def test_add_replace_disable_and_report(tmp_path):
    p = pipeline(
        tmp_path,
        {
            "functions": [
                {"function": "evaluation/custom_metrics.py:sum_reward", "arguments": {"multiplier": 2}},
                "replacement.py:custom_auc",
            ],
            "metrics": {
                "roc_auc": {"enabled": False},
                "pr_auc": {"enabled": False},
                "ndcg_at_10": {"enabled": False},
            },
        },
        {"python/replacement.py": "def custom_auc(path): return {'roc_auc': {'value': 30}}"},
    )
    with (
        patch(
            "hotvect.evaluation.evaluation.MetricRocAuc",
            side_effect=AssertionError("must not compute"),
        ),
        patch(
            "hotvect.evaluation.evaluation.MetricPrAuc",
            side_effect=AssertionError("must not compute"),
        ),
    ):
        metrics = p.evaluate(True)
    assert metrics["sum_reward"] == {"value": 60}
    assert metrics["roc_auc"] == {"value": 30}
    assert "pr_auc" not in metrics and "ndcg_at_10" not in metrics
    assert "roc_auc" not in metrics["online"]["algorithm"]
    assert "ndcg_at_50" in metrics
    result = {
        "algorithm_id": "test-algo@1.0.0",
        "test_data_time": "2000-01-01",
        "evaluate": metrics,
    }
    assert extract_evaluation(result)["sum_reward"] == {"value": 60}
    result_path = tmp_path / "result.json"
    result_path.write_text(json.dumps(result))
    assert _load_evaluation_file(str(result_path))["sum_reward"] == {"value": 60}
    assert not any(
        "python_project" in name or "evaluation_policy" in name for name in _load_evaluation_file(str(result_path))
    )


def test_standalone_cli_uses_backtest_metrics_and_override(tmp_path):
    from hotvect.test.unit.test_hv_cli_validation import _run_hv

    function = "evaluation/custom_metrics.py:sum_reward"
    config = {"include_defaults": False, "metrics": {"mean_score": {"enabled": True}}, "functions": [function]}
    p = pipeline(tmp_path, config)
    override = {"evaluation": {"functions": [{"function": function, "arguments": {"multiplier": 2}}]}}
    override_path = tmp_path / "override.json"
    override_path.write_text(json.dumps(override))
    backtest = AlgorithmPipeline(
        p.algorithm_pipeline_context, ("test-algo", override), date(2000, 1, 1), evaluation_func=None
    )
    shutil.copytree(p.test_result_file_path(), backtest.test_result_file_path())
    expected = backtest.evaluate(True)
    dest = tmp_path / "metrics.json"
    args = ("algorithm", "evaluate", "--source-path", p.test_result_file_path(), "--dest-path", str(dest))

    result = _run_hv(
        *args,
        "--algorithm-jar",
        str(p.algorithm_jar_path()),
        "--algorithm-name",
        "test-algo",
        "--algorithm-override",
        str(override_path),
    )
    assert result.returncode == 0, result.stderr
    actual = json.loads(dest.read_text())
    assert actual["sum_reward"] == {"value": 60}
    assert evaluation_metric_values(actual) == evaluation_metric_values(expected)
    assert actual["evaluation_policy"] == expected["evaluation_policy"]

    result = _run_hv(*args)
    assert result.returncode == 0, result.stderr
    builtins = json.loads(dest.read_text())
    assert "roc_auc" in builtins and "sum_reward" not in builtins
    assert builtins["mean_score"] == actual["mean_score"]


def test_standalone_evaluation_honors_legacy_function_arguments(tmp_path):
    from hotvect.evaluation.runner import evaluate_saved_predictions

    definition = {
        "hotvect_execution_parameters": {
            "evaluation_function": {
                "name": "real_numbers_reward_evaluation",
                "arguments": {"ks": [2]},
            }
        }
    }
    source = tmp_path / "predictions.jsonl"
    source.write_text(json.dumps(PREDICTIONS))
    actual = evaluate_saved_predictions(source, definition, tmp_path / "algorithm.jar")
    assert set(evaluation_metric_values(actual)) == {"ndcg_at_2"}


@pytest.mark.parametrize("option", ["--algorithm-jar", "--algorithm-name", "--algorithm-override"])
def test_standalone_cli_requires_complete_algorithm_selection(tmp_path, option):
    from hotvect.test.unit.test_hv_cli_validation import _run_hv

    source = tmp_path / "predictions.jsonl"
    source.write_text(json.dumps(PREDICTIONS))
    dest = tmp_path / "metrics.json"
    result = _run_hv("algorithm", "evaluate", "--source-path", str(source), "--dest-path", str(dest), option, "demo")
    assert result.returncode != 0
    assert "both --algorithm-jar and --algorithm-name" in result.stderr + result.stdout
    assert not dest.exists()


def test_custom_only_does_not_read_standard_prediction_fields(tmp_path):
    p = pipeline(
        tmp_path,
        {
            "include_defaults": False,
            "functions": ["evaluation/custom_metrics.py:sum_reward"],
        },
    )
    (Path(p.test_result_file_path()) / "part-00000.jsonl").write_text('{"result":[{"reward":7}]}\n')
    with patch(
        "hotvect.evaluation.evaluation.PredictionReader",
        side_effect=AssertionError("must not read"),
    ):
        assert p.evaluate(True)["sum_reward"] == {"value": 7}


def test_one_evaluator_pass_supplies_multiple_metrics(tmp_path):
    p = pipeline(
        tmp_path,
        {
            "include_defaults": False,
            "functions": [
                "metric.py:evaluate",
                {"function": "metric.py:baseline", "arguments": {"value": 60}},
            ],
        },
        {
            "python/metric.py": """import json
import shutil

estimate = {}
calls = 0

def evaluate(path):
    global calls
    calls += 1
    assert calls == 1
    total = count = 0
    with (path / "part-00000.jsonl").open() as predictions:
        for line in predictions:
            count += 1
            total += sum(action["reward"] for action in json.loads(line)["result"])
    estimate["value"] = total
    return {"total": estimate, "rows": {"value": count, "ci95_lower": count, "ci95_upper": count}}

def baseline(path, value):
    estimate["value"] = value
    return {"baseline": estimate}
""",
        },
    )
    result = evaluation_metric_values(p.evaluate(True))
    assert result == {
        "total": {"value": 30},
        "rows": {"value": 1, "ci95_lower": 1, "ci95_upper": 1},
        "baseline": {"value": 60},
    }


def test_same_function_with_different_arguments_reports_its_own_names(tmp_path):
    functions = [{"function": "metric.py:at_k", "arguments": {"k": k}} for k in (5, 10)]
    p = pipeline(
        tmp_path,
        {"include_defaults": False, "functions": functions},
        {"python/metric.py": "def at_k(path, k): return {f'score_at_{k}': {'value': k}}"},
    )
    first = p.evaluate(True)
    assert evaluation_metric_values(first) == {"score_at_5": {"value": 5}, "score_at_10": {"value": 10}}
    p.algorithm_definition["evaluation"] = {"include_defaults": False, "functions": list(reversed(functions))}
    reordered = p.evaluate(True)
    common = _common_evaluation_specification([first, reordered])
    assert common["evaluation_policy"]["definition_sha256"] == first["evaluation_policy"]["definition_sha256"]
    assert first["evaluation_policy"]["metrics"]["functions"] == functions
    assert _common_evaluation_specification([first])["evaluation_policy"] == first["evaluation_policy"]

    p.algorithm_definition["evaluation"] = {"include_defaults": False, "functions": functions[:1]}
    with pytest.raises(ValueError, match="evaluation specification differs"):
        _common_evaluation_specification([first, p.evaluate(True)])


def test_custom_fingerprint_tracks_returned_names_independently_of_values_and_order(tmp_path):
    p = pipeline(
        tmp_path,
        {"include_defaults": False, "functions": ["metric.py:evaluate"]},
        {
            "python/metric.py": """import json
import shutil
def evaluate(path):
    values = json.loads((path / "part-00000.jsonl").read_text())
    return {name: {"value": value} for name, value in values.items()}
""",
        },
    )

    def evaluate(values):
        (Path(p.test_result_file_path()) / "part-00000.jsonl").write_text(json.dumps(values))
        return p.evaluate(True)

    original = evaluate({"gmv": 1, "orders": 2})["evaluation_policy"]["definition_sha256"]
    assert evaluate({"orders": 3, "gmv": 4})["evaluation_policy"]["definition_sha256"] == original
    assert evaluate({"gmv": 1, "clicks": 2})["evaluation_policy"]["definition_sha256"] != original


def test_all_metrics_off_needs_no_project_or_predictions(tmp_path):
    p = pipeline(tmp_path, {"include_defaults": False}, include_project=False)
    with patch.object(p, "_prepare_python_project", side_effect=AssertionError("must not prepare")):
        assert p.evaluate(True) == {"evaluation_policy": {"metrics": {"include_defaults": False}}}


def test_custom_metrics_require_packaged_project(tmp_path):
    p = pipeline(
        tmp_path,
        {"include_defaults": False, "functions": ["evaluation/custom_metrics.py:sum_reward"]},
        include_project=False,
    )
    with pytest.raises(ValueError, match="Custom metrics require src/main/python"):
        p.evaluate(True)


def test_no_packaged_project_needs_no_environment(tmp_path):
    jar = make_jar(tmp_path / "algo.jar", include_project=False)
    with patch("subprocess.run", side_effect=AssertionError("must not prepare an environment")):
        assert prepare_python_project(jar, tmp_path / "cache", run) is None


@pytest.mark.parametrize("missing", ["pyproject.toml", "uv.lock"])
def test_incomplete_packaged_project_fails(tmp_path, missing):
    files = {
        f"python/{name}": (EXAMPLE / name).read_bytes() for name in ("pyproject.toml", "uv.lock") if name != missing
    }
    jar = make_jar(tmp_path / "algo.jar", files, include_project=False)
    with pytest.raises(ValueError, match=f"missing {missing}"):
        prepare_python_project(jar, tmp_path / "cache", run)


def test_selected_builtin_computes_only_requested_k(tmp_path):
    path = tmp_path / "predictions.jsonl"
    path.write_text(json.dumps(PREDICTIONS) + "\n")
    with patch(
        "hotvect.evaluation.evaluation.MetricMap",
        side_effect=AssertionError("must not compute"),
    ):
        metrics = standard_evaluation(path, metric_names={"ndcg_at_50"})
    assert set(metrics) == {"ndcg_at_50", "online", "evaluation_policy"}
    assert set(metrics["online"]["algorithm"]) == {"ndcg_at_50"}


def test_full_ranking_metrics_use_declared_names(tmp_path):
    p = pipeline(
        tmp_path,
        {
            "include_defaults": False,
            "default_arguments": {"ks": [None]},
            "metrics": {
                "ndcg_at_all": {"enabled": True},
                "map_at_all": {"enabled": True},
            },
        },
        include_project=False,
    )
    metrics = p.evaluate(True)
    assert set(metrics) == {"ndcg_at_all", "map_at_all", "online", "evaluation_policy"}
    assert set(metrics["online"]["algorithm"]) == {"ndcg_at_all", "map_at_all"}
    result = {
        "algorithm_id": "test-algo@1.0.0",
        "test_data_time": "2000-01-01",
        "evaluate": metrics,
    }
    assert extract_evaluation(result)["ndcg_at_all"] == metrics["ndcg_at_all"]


def test_parent_metric_declarations_do_not_leak_to_dependencies(tmp_path):
    definitions = {
        name: DEFINITION
        | {
            "algorithm_name": name,
            "hotvect_execution_parameters": {"evaluate": {"enabled": True}},
        }
        for name in ("child", "grandchild")
    }
    definitions["child"]["dependencies"] = ["grandchild"]
    parent_definition = DEFINITION | {
        "dependencies": ["child"],
        "evaluation": {
            "include_defaults": False,
            "functions": ["evaluation/custom_metrics.py:sum_reward"],
        },
    }
    jar = make_jar(
        tmp_path / "algorithm.jar",
        {f"{name}-algorithm-definition.json": json.dumps(definition) for name, definition in definitions.items()},
        parent_definition,
    )
    parent = AlgorithmPipeline(
        AlgorithmPipelineContext(jar, tmp_path / "data", tmp_path / "meta", tmp_path / "out"),
        "test-algo",
        date(2000, 1, 1),
        evaluation_func=standard_evaluation,
    )
    owner = parent
    for name in ("child", "grandchild"):
        child = owner.dependency_pipelines[name]
        child.run_target = owner._target_for_dependency(child)
        assert child.run_target == "evaluate"
        predictions = Path(child.test_result_file_path())
        predictions.mkdir(parents=True)
        (predictions / "part-00000.jsonl").write_text(json.dumps(PREDICTIONS) + "\n")
        metrics = child.evaluate(True)
        assert "roc_auc" in metrics
        assert "sum_reward" not in metrics
        assert "python_projects" not in metrics
        owner = child


def test_environment_isolated_shared_with_training_and_reused_across_dates(tmp_path, monkeypatch):
    ambient = tmp_path / "ambient"
    ambient.mkdir()
    (ambient / "host_only.py").write_text("value = 42")
    monkeypatch.setenv("PYTHONPATH", str(ambient))
    source = """import importlib.util
import json
import shutil
import sys
from pathlib import Path
from helper import total
assert importlib.util.find_spec("host_only") is None
assert importlib.util.find_spec("hotvect") is None
if __name__ == "__main__":
    Path(sys.argv[1]).mkdir(parents=True)
    Path(sys.argv[1], "model.json").write_text(json.dumps({"python": sys.executable, "total": total}))
def metric(prediction_path):
    return {"total": {"value": total}}
"""
    p = pipeline(
        tmp_path,
        {
            "include_defaults": False,
            "functions": ["train.py:metric"],
        },
        {"python/train.py": source, "python/helper.py": "total = 17"},
        extra_definition={
            "training_command": '"{{ python_executable }}" train.py "{{ parameter_output_path }}"',
        },
    )
    Path(p.encoded_data_file_path()).mkdir(parents=True)
    train = p.train()
    params = json.loads((Path(p.parameter_file_path()) / "model.json").read_text())
    evaluation = p.evaluate(True)
    assert evaluation["total"] == {"value": 17}
    assert params["python"] == evaluation["python_projects"]["algorithm"]["python_executable"]
    assert train["python_project"] == evaluation["python_projects"]["algorithm"]
    python = Path(params["python"])
    marker = python.parents[2] / ".hotvect-ready"
    prepared = marker.stat().st_mtime_ns
    p.parameter_version = "last_test_date_2000-01-02"
    Path(p.test_result_file_path()).mkdir(parents=True)
    assert p.evaluate(True)["total"] == {"value": 17}
    assert marker.stat().st_mtime_ns == prepared


def test_correct_additional_jar_owns_python_project(tmp_path):
    main = make_jar(tmp_path / "main.jar", definition=DEFINITION | {"algorithm_name": "main"})
    # Remove test-algo's definition from the primary artifact.
    with zipfile.ZipFile(main, "w") as jar:
        jar.writestr(
            "main-algorithm-definition.json",
            json.dumps(DEFINITION | {"algorithm_name": "main"}),
        )
    definition = DEFINITION | {
        "evaluation": {
            "include_defaults": False,
            "functions": ["metric.py:metric"],
        }
    }
    child = make_jar(
        tmp_path / "child.jar",
        {"python/metric.py": "def metric(path): return {'answer': {'value': 42}}"},
        definition,
    )
    ctx = AlgorithmPipelineContext(
        main,
        tmp_path / "data",
        tmp_path / "meta",
        tmp_path / "out",
        additional_jar_files=[child],
    )
    p = AlgorithmPipeline(ctx, "test-algo", date(2000, 1, 1), evaluation_func=None)
    assert p.evaluate(True)["answer"] == {"value": 42}


def test_concurrent_preparation_syncs_once(tmp_path):
    jar = make_jar(tmp_path / "algo.jar")
    calls = []

    def record(**kwargs):
        calls.append(kwargs["cmd"])
        run(**kwargs)

    with ThreadPoolExecutor(max_workers=2) as executor:
        projects = list(
            executor.map(
                lambda _: prepare_python_project(jar, tmp_path / "cache", record),
                range(2),
            )
        )
    assert projects[0] == projects[1]
    assert len(calls) == 1


def test_changed_source_invalidates_environment(tmp_path):
    jar = make_jar(tmp_path / "algo.jar")
    first = prepare_python_project(jar, tmp_path / "cache", run)
    make_jar(jar, {"python/added.py": "value = 1"})
    second = prepare_python_project(jar, tmp_path / "cache", run)
    assert first.path != second.path


@pytest.mark.parametrize("initial_mode, updated_mode", [(0o644, 0o755), (0o755, 0o644)])
def test_executable_mode_change_invalidates_environment(tmp_path, initial_mode, updated_mode):
    helper = zipfile.ZipInfo("python/helper.sh")
    helper.create_system = 3
    helper.external_attr = (stat.S_IFREG | initial_mode) << 16
    files = {helper: "#!/bin/sh\nprintf 42\n"}
    jar = make_jar(tmp_path / "algo.jar", files)
    first = prepare_python_project(jar, tmp_path / "cache", run)

    helper.external_attr = (stat.S_IFREG | updated_mode) << 16
    make_jar(jar, files)
    second = prepare_python_project(jar, tmp_path / "cache", run)

    assert first.digest != second.digest
    assert first.path != second.path
    assert (first.path / "helper.sh").read_bytes() == (second.path / "helper.sh").read_bytes()
    for project, mode in ((first, initial_mode), (second, updated_mode)):
        assert (project.path / "helper.sh").stat().st_mode & 0o111 == mode & 0o111
    executable = first if initial_mode == 0o755 else second
    assert subprocess.check_output([str(executable.path / "helper.sh")]) == b"42"


def test_stale_lock_fails_and_never_marks_ready(tmp_path):
    jar = make_jar(
        tmp_path / "algo.jar",
        {
            "python/pyproject.toml": (EXAMPLE / "pyproject.toml")
            .read_text()
            .replace('version = "0.1.0"', 'version = "0.2.0"')
        },
    )
    with pytest.raises(subprocess.CalledProcessError):
        prepare_python_project(jar, tmp_path / "cache", run)
    assert not list((tmp_path / "cache").rglob(".hotvect-ready"))
    make_jar(jar)
    assert prepare_python_project(jar, tmp_path / "cache", run).python.exists()


@pytest.mark.parametrize(
    "entry",
    [
        "python/../escape.py",
        "python/part/../../escape.py",
        "python/.venv/file",
        "python/.hotvect-ready",
    ],
)
def test_unsafe_project_entries_rejected(tmp_path, entry):
    jar = make_jar(tmp_path / "algo.jar", {entry: ""})
    with pytest.raises(ValueError):
        prepare_python_project(jar, tmp_path / "cache", run)


@pytest.mark.parametrize(
    "expression",
    [
        "{}",
        "{'value': 42}",
        "{'score': {'value': float('nan')}}",
        "{'score': {'value': True}}",
        "1",
        "{'score': {'value': 1, 'ci95_lower': 0}}",
    ],
)
def test_invalid_metric_results_fail(tmp_path, expression):
    p = pipeline(
        tmp_path,
        {
            "include_defaults": False,
            "functions": ["bad.py:metric"],
        },
        {"python/bad.py": f"def metric(path): return {expression}"},
    )
    with pytest.raises(Exception, match="failed|exit|return"):
        p.evaluate(True)


@pytest.mark.parametrize("function", ["missing.py:metric", "evaluation/custom_metrics.py:missing"])
def test_missing_function_fails(tmp_path, function):
    p = pipeline(
        tmp_path,
        {"include_defaults": False, "functions": [function]},
    )
    with pytest.raises(Exception):
        p.evaluate(True)


@pytest.mark.parametrize(
    "config",
    [
        {"include_defaults": "false"},
        {"metrics": {"typo": {"enabled": False}}},
        {"metrics": {"roc_auc": {"function": "metric.py:metric"}}},
        {"functions": "metric.py:metric"},
        {"functions": [42]},
        {"functions": [{}]},
        {"functions": [{"function": "metric.py:metric", "arguments": 1}]},
        {"functions": [{"function": "metric.py:metric", "enabled": "false"}]},
        {"functions": [{"function": "metric.py:metric", "enabled": 1}]},
        {"functions": [{"function": "metric.py:metric", "output": "score"}]},
        {"functions": [{"function": "metric.py:metric", "project": "unknown", "enabled": False}]},
        {"functions": ["/metric.py:metric"]},
        {"functions": ["../metric.py:metric"]},
        {"metrics": {"roc_auc": {"enabled": "false"}}},
    ],
)
def test_invalid_declarations_fail_early(config):
    with pytest.raises(ValueError):
        resolve_evaluation(config)


@pytest.mark.parametrize(
    "expression",
    ["{'score': 1}", "{'score': {'value': float('nan')}}", "{1: {'value': 2}}"],
)
def test_invalid_named_metric_result_fails(tmp_path, expression):
    p = pipeline(
        tmp_path,
        {"include_defaults": False, "functions": ["metric.py:evaluate"]},
        {"python/metric.py": f"def evaluate(path): return {expression}"},
    )
    with pytest.raises(Exception, match="failed|exit|return"):
        p.evaluate(True)


def test_dict_can_report_a_metric_named_value(tmp_path):
    p = pipeline(
        tmp_path,
        {"include_defaults": False, "functions": ["metric.py:evaluate"]},
        {"python/metric.py": "def evaluate(path): return {'value': {'value': 4}}"},
    )
    assert evaluation_metric_values(p.evaluate(True)) == {"value": {"value": 4}}


@pytest.mark.parametrize(
    ("key", "message"),
    [("online", "reserved"), ("bad.name", "Invalid"), ("roc_auc", "roc_auc"), ("other", "other")],
)
def test_returned_names_cannot_overwrite_metrics_or_metadata(tmp_path, key, message):
    p = pipeline(
        tmp_path,
        {"functions": ["summary.py:evaluate", "other.py:evaluate"]},
        {
            "python/summary.py": f"def evaluate(path): return {{{key!r}: {{'value': 2}}}}",
            "python/other.py": "def evaluate(path): return {'other': {'value': 1}}",
        },
    )
    with pytest.raises(ValueError, match=message):
        p.evaluate(True)


def test_sagemaker_reconstruction_uses_declared_metrics(tmp_path):
    from types import SimpleNamespace

    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder

    original = pipeline(
        tmp_path,
        {
            "include_defaults": False,
            "functions": ["evaluation/custom_metrics.py:sum_reward"],
        },
    )
    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(hyperparameters={"s3_uri_algorithm_jar": "s3://bucket/algo.jar"})
    rebuilder._download_algorithm_jar = lambda *_: None
    rebuilder._get_algorithm_definition = lambda *_: original.algorithm_definition
    rebuilder._rebuild_algorithm_pipeline_context = lambda *_: original.algorithm_pipeline_context
    rebuilder._load_algorithm_pipeline_hyperparameter = lambda: {
        "params": {
            "training_cutoff_time": "2000-01-01T00:00:00+00:00",
            "parameter_version": original.parameter_version,
            "execute_performance_test": False,
            "encode_test_data": False,
            "execute_audit": False,
            "run_target": "evaluate",
            "data_environment": "production",
            "ran_at": original.ran_at,
        }
    }
    rebuilt = rebuilder.rebuild_algorithm_pipeline()
    assert rebuilt.evaluate(True)["sum_reward"] == {"value": 30}


def test_compare_quality_includes_custom_metric(tmp_path, capsys):
    from types import SimpleNamespace

    from hotvect.extra.commands.metrics import MetricsCompareQualityCommand

    paths = []
    for name, value in [("control", 100), ("treatment", 80)]:
        path = tmp_path / f"{name}.json"
        path.write_text(
            json.dumps(
                {
                    "sum_example_value": {"value": value},
                    "missing_reward": {"total_results": 25},
                }
            )
        )
        paths.append(str(path))
    MetricsCompareQualityCommand().execute(
        SimpleNamespace(
            output_base_dir=None,
            control_file=paths[0],
            treatment_file=paths[1],
            output=None,
        )
    )
    metrics = json.loads(capsys.readouterr().out)["metrics"]
    assert metrics["sum_example_value"]["percent_change"] == -20
    assert set(metrics) == {"sum_example_value"}


def test_evaluation_supported_by_definition_overrides(tmp_path):
    jar = make_jar(tmp_path / "algo.jar")
    p = AlgorithmPipeline(
        AlgorithmPipelineContext(jar, tmp_path / "data", tmp_path / "meta", tmp_path / "out"),
        ("test-algo", {"evaluation": {"include_defaults": False}}),
        date(2000, 1, 1),
        evaluation_func=None,
    )
    assert p.evaluate(True) == {"evaluation_policy": {"metrics": {"include_defaults": False}}}


def test_custom_metric_on_empty_predictions_is_not_marked_skipped(tmp_path):
    p = pipeline(tmp_path, {"functions": ["evaluation/custom_metrics.py:sum_reward"]})
    (Path(p.test_result_file_path()) / "part-00000.jsonl").write_text('{"result": []}\n')
    result = p.evaluate(True)
    assert result["sum_reward"] == {"value": 0}
    assert "skipped" not in result
