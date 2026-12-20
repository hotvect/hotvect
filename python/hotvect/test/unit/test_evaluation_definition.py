import copy
import json
from types import SimpleNamespace

import pytest

from hotvect.evaluation.configuration import EvaluatorDeclaration, evaluation_definition_sha256, resolve_evaluation
from hotvect.extra.commands.metrics import MetricsCompareQualityCommand


def fingerprint(config):
    selected, _, arguments = resolve_evaluation(config)
    return evaluation_definition_sha256(selected, {}, arguments, {})


def test_equivalent_effective_standard_definitions_have_same_fingerprint():
    assert fingerprint({}) == fingerprint(
        {
            "include_defaults": True,
            "default_arguments": {
                "ks": [100, 50, 10],
                "diversity_ks": [30, 10, 5],
                "missing_reward_policy": "error",
            },
        }
    )
    assert fingerprint({}) != fingerprint({"metrics": {"roc_auc": {"enabled": False}}})
    assert fingerprint({}) != fingerprint({"default_arguments": {"missing_reward_policy": "zero"}})


@pytest.mark.parametrize(
    "entry",
    ["metric.py:metric", {"function": "metric.py:metric", "project": "algorithm", "arguments": {}, "enabled": True}],
)
def test_evaluator_defaults_preserve_saved_fingerprint(entry):
    _, functions, _ = resolve_evaluation({"functions": [entry]})
    assert functions == [EvaluatorDeclaration(function="metric.py:metric")]
    projects = {"algorithm": {"project_sha256": "a" * 64}}
    assert (
        evaluation_definition_sha256(set(), {"objective": functions[0]}, {}, projects)
        == "592e00d2c82d06b0fc5e191fabeff877302835310032a200599a7151d1bb881f"
    )


def test_custom_fingerprint_tracks_function_arguments_and_project_contents():
    declaration = EvaluatorDeclaration(function="metric.py:metric", arguments={"k": 10})
    outputs = {"objective": declaration}
    projects = {"algorithm": {"project_sha256": "a" * 64, "python_executable": "/host-a/.venv/bin/python"}}
    original = evaluation_definition_sha256(set(), outputs, {}, projects)
    relocated = copy.deepcopy(projects)
    relocated["algorithm"]["python_executable"] = "/host-b/.venv/bin/python"
    assert evaluation_definition_sha256(set(), outputs, {}, relocated) == original
    changed_source = {"algorithm": {"project_sha256": "b" * 64}}
    assert evaluation_definition_sha256(set(), outputs, {}, changed_source) != original
    for change in ({"function": "metric.py:other"}, {"arguments": {"k": 20}}):
        changed = {"objective": declaration.model_copy(update=change)}
        assert evaluation_definition_sha256(set(), changed, {}, projects) != original


@pytest.mark.parametrize("input_mode", ["files", "records"])
@pytest.mark.parametrize("treatment_fingerprint", ["same", "different", None])
def test_compare_checks_recorded_evaluation_definitions(tmp_path, capsys, input_mode, treatment_fingerprint):
    control_policy = {"definition_sha256": "same"}
    treatment_policy = {} if treatment_fingerprint is None else {"definition_sha256": treatment_fingerprint}
    evaluations = [
        {"objective": {"value": 10}, "evaluation_policy": control_policy},
        {"objective": {"value": 0}, "evaluation_policy": treatment_policy},
    ]
    if input_mode == "files":
        paths = [tmp_path / "control.json", tmp_path / "treatment.json"]
        for path, evaluation in zip(paths, evaluations):
            path.write_text(json.dumps({"evaluate": evaluation, "test_data_time": "2000-01-01"}))
        args = SimpleNamespace(
            output_base_dir=None,
            control_file=str(paths[0]),
            treatment_file=str(paths[1]),
            output=None,
        )
    else:

        def write_result(algorithm_id, parameter_version, **fields):
            path = tmp_path / algorithm_id / parameter_version / "result.json"
            path.parent.mkdir(parents=True)
            path.write_text(
                json.dumps(
                    {
                        "algorithm_id": algorithm_id,
                        "test_data_time": "2000-01-01",
                        **fields,
                    }
                )
            )

        for name, evaluation in zip(["control@1", "treatment@1"], evaluations):
            write_result(name, "last_test_date_2000-01-01", evaluate=evaluation)
        # Another cutoff on the same day contributes neither quality values nor a fingerprint.
        write_result(
            "control@1",
            "training_cutoff_time_20000101T120000Z-unpaired",
            test_data_time="2000-01-01T12:00:00Z",
            evaluate={
                "objective": {"value": 100},
                "evaluation_policy": {"definition_sha256": "unpaired"},
            },
        )
        # An unmatched date is outside the comparison and must not affect its contract.
        write_result(
            "control@1",
            "last_test_date_2000-01-02",
            test_data_time="2000-01-02",
            evaluate={"objective": {"value": 100}},
        )
        # Same-date runs without any compared quality values must not require matching fingerprints.
        write_result(
            "control@1",
            "last_train_date_1999-12-31-last_test_date_2000-01-01",
            evaluate={"skipped": "performance-only run"},
            performance_test={"max_memory_usage": 100, "mean_throughput": 200},
        )
        write_result(
            "control@1",
            "last_train_date_1999-12-30-last_test_date_2000-01-01",
            evaluate={
                "diagnostic": {"value": 50},
                "evaluation_policy": {"definition_sha256": "unrelated"},
            },
        )
        args = SimpleNamespace(
            output_base_dir=str(tmp_path),
            control_file=None,
            treatment_file=None,
            control="control@1",
            treatment="treatment@1",
            from_test_date=None,
            to_test_date=None,
            algorithm_name_pattern=".*",
            algorithm_version_pattern=".*",
            output=None,
        )
    if treatment_fingerprint == "same":
        MetricsCompareQualityCommand().execute(args)
        result = json.loads(capsys.readouterr().out)
        assert result["dates_used"] == ["2000-01-01"]
        assert set(result["metrics"]) == {"objective"}
        assert result["metrics"]["objective"]["control_mean"] == 10
        assert result["metrics"]["objective"]["treatment_mean"] == 0
    else:
        with pytest.raises(SystemExit, match="1"):
            MetricsCompareQualityCommand().execute(args)
        assert "Evaluation definitions differ" in capsys.readouterr().err
