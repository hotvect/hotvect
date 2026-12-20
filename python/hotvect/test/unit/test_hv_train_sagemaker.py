import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hotvect.cli import train as cli_train
from hotvect.offline.task import EmsSnapshotSource, FixedCompositionSource


def _recursive_update(target, patch):
    for key, value in patch.items():
        if isinstance(target.get(key), dict) and isinstance(value, dict):
            _recursive_update(target[key], value)
        else:
            target[key] = value


def _source_options(tmp_path: Path, source_kind: str | None):
    if source_kind is None:
        return [], None
    domain_jars = (tmp_path / "domain.jar", tmp_path / "shared.jar")
    flags = ["--domain-model-jar", str(domain_jars[0]), "--domain-model-jar", str(domain_jars[1])]
    if source_kind == "fixed":
        document = tmp_path / "composition.json"
        document.write_text("{}")
        return flags + ["--composition", str(document)], FixedCompositionSource(document, domain_jars)
    document = tmp_path / "state.json"
    return flags + [
        "--ems-slot",
        "root-slot",
        "--ems-state",
        str(document),
        "--assignment-key-json-pointer",
        "/customer/id",
    ], EmsSnapshotSource("root-slot", document, "/customer/id", domain_jars)


@pytest.mark.parametrize("target", ["parameters", "predict", "evaluate"])
@pytest.mark.parametrize("source_kind", [None, "fixed", "ems"])
def test_train_command_local_uses_pipeline_target_and_source(monkeypatch, tmp_path: Path, target, source_kind):
    from hotvect import pyhotvect

    pipeline = MagicMock()
    pipeline_factory = MagicMock(return_value=pipeline)
    monkeypatch.setattr(pyhotvect, "AlgorithmPipeline", pipeline_factory)
    parser = argparse.ArgumentParser()
    command = cli_train.TrainCommand()
    command.add_arguments(parser)
    arguments = [
        "--algorithm-name",
        "example-algorithm",
        "--algorithm-jar",
        str(tmp_path / "algo.jar"),
        "--training-cutoff-time",
        "2000-01-01T00:00:00Z",
        "--data-base-dir",
        str(tmp_path / "data"),
        "--output-base-dir",
        str(tmp_path / "output"),
        "--target",
        target,
    ]

    source_flags, expected_source = _source_options(tmp_path, source_kind)
    command.execute(parser.parse_args(arguments + source_flags))

    assert pipeline_factory.call_args.kwargs["run_target"] == target
    context = pipeline_factory.call_args.kwargs["algorithm_pipeline_context"]
    assert context.algorithm_source == expected_source
    assert context.algorithm_jar_path == tmp_path / "algo.jar"
    pipeline.run_all.assert_called_once_with()


@pytest.mark.parametrize("source_kind", [None, "fixed", "ems"])
def test_train_command_remote_uses_override_payload_and_applies_job_overrides(monkeypatch, tmp_path: Path, source_kind):
    from hotvect.pyhotvect import AlgorithmPipelineContext

    captured = {}

    override_path = tmp_path / "override.json"
    override_path.write_text(
        json.dumps(
            {
                "hyperparameter_version": "remote-test",
                "dependencies": {
                    "example-ranking-algorithm-engagement-model": {
                        "number_of_training_days": 1,
                        "dependencies": {
                            "example-feature-state": {"source_data": {"training_data": {"number_of_days": 1}}}
                        },
                    }
                },
                "sagemaker_training_job_definition": {
                    "EnableManagedSpotTraining": True,
                    "StoppingCondition": {"MaxWaitTimeInSeconds": 172800},
                },
            }
        )
    )

    def fake_context(**kwargs):
        captured["jvm_options"] = kwargs["jvm_options"]
        captured["algorithm_source"] = kwargs["algorithm_source"]
        return AlgorithmPipelineContext(**kwargs)

    class FakeAlgorithmPipeline:
        def __init__(self, **kwargs):
            algorithm_definition_arg = kwargs["algorithm_definition"]
            captured["algorithm_definition_arg"] = algorithm_definition_arg
            if isinstance(algorithm_definition_arg, tuple):
                self.algorithm_name = algorithm_definition_arg[0]
                self.algorithm_definition_override = algorithm_definition_arg[1]
            else:
                self.algorithm_name = algorithm_definition_arg
                self.algorithm_definition_override = None
            self.algorithm_version = "1.1.13"
            self.algorithm_definition = {
                "algorithm_name": self.algorithm_name,
                "algorithm_version": "1.1.13",
                "hyperparameter_version": "remote-test",
                "sagemaker_training_job_definition": {
                    "EnableManagedSpotTraining": True,
                    "StoppingCondition": {"MaxWaitTimeInSeconds": 172800},
                },
                "sagemaker_execution_parameters": {
                    "instance_type": "ml.m6i.12xlarge",
                    "volume_size_in_gb": 40,
                    "max_runtime": 86400,
                },
            }

    class FakeExecutor:
        def __init__(self, algorithm_pipeline, training_job_definition, session):
            captured["payload"] = algorithm_pipeline.algorithm_definition_override
            captured["job_def"] = training_job_definition
            captured["session"] = session
            self.hyperparameters = training_job_definition["HyperParameters"]
            self.training_job_name = training_job_definition["TrainingJobName"]

        def run(self):
            captured["ran"] = True

    def _legacy_to_overrides(params):
        overrides = {}
        if "instance_type" in params or "volume_size_in_gb" in params:
            overrides["ResourceConfig"] = {}
            if "instance_type" in params:
                overrides["ResourceConfig"]["InstanceType"] = params["instance_type"]
            if "volume_size_in_gb" in params:
                overrides["ResourceConfig"]["VolumeSizeInGB"] = params["volume_size_in_gb"]
        if "max_runtime" in params:
            overrides["StoppingCondition"] = {"MaxRuntimeInSeconds": params["max_runtime"]}
        return overrides

    monkeypatch.setitem(
        sys.modules,
        "hotvect.pyhotvect",
        SimpleNamespace(
            AlgorithmPipeline=FakeAlgorithmPipeline,
            AlgorithmPipelineContext=fake_context,
        ),
    )
    monkeypatch.setitem(sys.modules, "hotvect.evaluation.evaluation", SimpleNamespace(standard_evaluation=object()))
    monkeypatch.setitem(
        sys.modules, "hotvect.sagemaker.execution", SimpleNamespace(SagemakerTrainingExecutor=FakeExecutor)
    )
    monkeypatch.setitem(
        sys.modules,
        "hotvect.backtest",
        SimpleNamespace(
            attach_input_data_config_for_dependencies=lambda **_kwargs: None,
            apply_sagemaker_job_overrides=lambda job_definition, overrides: _recursive_update(
                job_definition, overrides
            ),
            legacy_sagemaker_params_to_overrides=_legacy_to_overrides,
        ),
    )
    monkeypatch.setattr(cli_train, "resolve_template_path", lambda *_args, **_kwargs: SimpleNamespace(path=None))
    monkeypatch.setattr(cli_train, "resolve_training_image", lambda **_kwargs: "training-image")
    monkeypatch.setattr(cli_train, "build_one_shot_training_job_name", lambda **_kwargs: "train-job")
    monkeypatch.setattr(
        cli_train,
        "build_training_job_definition",
        lambda **_kwargs: {
            "TrainingJobName": "train-job",
            "RoleArn": "arn:aws:iam::123456789012:role/TestRole",
            "OutputDataConfig": {"S3OutputPath": "s3://bucket/output"},
            "AlgorithmSpecification": {"TrainingImage": "training-image", "TrainingInputMode": "FastFile"},
            "HyperParameters": {},
            "InputDataConfig": [],
            "ResourceConfig": {"InstanceType": "ml.m5.large", "InstanceCount": 1, "VolumeSizeInGB": 30},
            "StoppingCondition": {"MaxRuntimeInSeconds": 3600},
        },
    )

    source_flags, expected_source = _source_options(tmp_path, source_kind)
    command = cli_train.TrainCommand()
    parser = argparse.ArgumentParser()
    command.add_arguments(parser)
    command.execute(
        parser.parse_args(
            [
                "--sagemaker",
                "--sagemaker-job-prefix",
                "ml-exp-test",
                "--algorithm-jar",
                str(tmp_path / "algo.jar"),
                "--algorithm-name",
                "example-algorithm",
                "--algorithm-override",
                str(override_path),
                "--training-cutoff-time",
                "2000-01-01T00:00:00Z",
                "--data-base-dir",
                str(tmp_path / "data"),
                "--role-arn",
                "arn:aws:iam::123456789012:role/TestRole",
                "--s3-output-base",
                "s3://bucket/output",
                "--instance-type",
                "ml.m5.large",
                *source_flags,
            ]
        )
    )

    assert captured["ran"] is True
    assert captured["algorithm_source"] == expected_source
    assert captured["payload"] == {
        "hyperparameter_version": "remote-test",
        "dependencies": {
            "example-ranking-algorithm-engagement-model": {
                "number_of_training_days": 1,
                "dependencies": {"example-feature-state": {"source_data": {"training_data": {"number_of_days": 1}}}},
            }
        },
        "sagemaker_training_job_definition": {
            "EnableManagedSpotTraining": True,
            "StoppingCondition": {"MaxWaitTimeInSeconds": 172800},
        },
    }
    assert captured["job_def"]["EnableManagedSpotTraining"] is True
    assert captured["job_def"]["StoppingCondition"]["MaxWaitTimeInSeconds"] == 172800
    assert captured["job_def"]["ResourceConfig"]["InstanceType"] == "ml.m5.large"
    assert captured["job_def"]["ResourceConfig"]["VolumeSizeInGB"] == 40
    assert captured["job_def"]["StoppingCondition"]["MaxRuntimeInSeconds"] == 86400
    assert captured["jvm_options"] == ["-XX:MaxRAMPercentage=80"]


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize(
    "flags, message",
    [
        (["--composition", "composition.json", "--ems-slot", "root"], "mutually exclusive"),
        (["--composition", "composition.json", "--ems-state", "state.json"], "EMS composition options"),
        (["--composition", "composition.json", "--assignment-key-json-pointer", "/id"], "EMS composition options"),
        (["--ems-slot", "root"], "ems-state is required"),
        (["--ems-slot", "root", "--ems-state", "state.json"], "assignment-key-json-pointer is required"),
        (["--ems-slot", "root", "--ems-state", "state.json", "--assignment-key-json-pointer", "id"], "RFC 6901"),
        (["--ems-state", "state.json"], "require a composed source"),
        (["--assignment-key-json-pointer", "/id"], "require a composed source"),
    ],
)
def test_train_rejects_invalid_composed_sources_before_starting_work(monkeypatch, tmp_path, remote, flags, message):
    from hotvect import pyhotvect

    pipeline_factory = MagicMock()
    monkeypatch.setattr(pyhotvect, "AlgorithmPipeline", pipeline_factory)
    command = cli_train.TrainCommand()
    parser = argparse.ArgumentParser()
    command.add_arguments(parser)
    args = parser.parse_args(
        [
            "--algorithm-name",
            "root",
            "--algorithm-jar",
            str(tmp_path / "root.jar"),
            "--training-cutoff-time",
            "2000-01-01T00:00:00Z",
            "--data-base-dir",
            str(tmp_path / "data"),
            "--output-base-dir",
            str(tmp_path / "out"),
            *(["--sagemaker"] if remote else []),
            *flags,
        ]
    )
    with pytest.raises(ValueError, match=message):
        command.execute(args)
    pipeline_factory.assert_not_called()
