import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from hotvect.algorithm_definition_overrides import apply_algorithm_definition_override
from hotvect.cli import sagemaker as cli_sagemaker
from hotvect.offline.task import DirectAlgorithmSource


def _make_fake_algorithm_pipeline(base_definition, captured):
    class FakeAlgorithmPipeline:
        def __init__(self, **kwargs):
            captured["algorithm_definition_arg"] = kwargs["algorithm_definition"]
            if isinstance(kwargs["algorithm_definition"], tuple):
                _, override_fragment = kwargs["algorithm_definition"]
                self.algorithm_definition = apply_algorithm_definition_override(base_definition, override_fragment)
            else:
                self.algorithm_definition = kwargs["algorithm_definition"]

        def hyperparameter_slug(self):
            return "eval-slug"

    return FakeAlgorithmPipeline


def _install_fake_backtest_module(monkeypatch):
    def _recursive_update(target, patch):
        for key, value in patch.items():
            if isinstance(target.get(key), dict) and isinstance(value, dict):
                _recursive_update(target[key], value)
            else:
                target[key] = value

    def _legacy_to_overrides(params):
        if not params:
            return None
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
        "hotvect.backtest",
        SimpleNamespace(
            apply_sagemaker_job_overrides=lambda job_definition, overrides: _recursive_update(
                job_definition, overrides
            ),
            legacy_sagemaker_params_to_overrides=_legacy_to_overrides,
        ),
    )


def _make_fake_definition_s3_client(algorithm_definition: dict) -> SimpleNamespace:
    return SimpleNamespace(
        download_file=lambda Bucket, Key, Filename: Path(Filename).write_text(json.dumps(algorithm_definition)),
        download_fileobj=lambda Bucket, Key, Fileobj: Fileobj.write(json.dumps(algorithm_definition).encode("utf-8")),
    )


def _direct_source(tmp_path: Path) -> DirectAlgorithmSource:
    return DirectAlgorithmSource(tmp_path / "algo.jar", "demo-algo")


def test_submit_one_shot_sagemaker_job_supports_evaluate_without_parameter_zip(monkeypatch, tmp_path: Path):
    captured = {}
    base_definition = {
        "algorithm_name": "demo-algo",
        "algorithm_version": "1.2.3",
        "hyperparameter_version": "eval-hp",
        "dependencies": ["child-model"],
    }

    class FakeAlgorithmPipelineContext:
        def __init__(self, **_kwargs):
            pass

    class FakeExecutor:
        def __init__(self, training_job_definition, output_slug, role_arn_to_assume):
            captured["job_def"] = training_job_definition
            captured["output_slug"] = output_slug
            captured["role_arn_to_assume"] = role_arn_to_assume
            self.hyperparameters = training_job_definition["HyperParameters"]
            self.hyperparameters["s3_uri_result_file"] = "s3://bucket/output/result.json"
            self.hyperparameters["s3_uri_metadata"] = "s3://bucket/output/metadata"
            self.training_job_name = training_job_definition["TrainingJobName"]
            self.sagemaker_output_s3_path = "s3://bucket/output/eval-job"
            self.s3_client = object()

        def run(self):
            captured["ran"] = True
            return {}

        def build_submission_manifest(self, _response):
            return {"training_job_name": self.training_job_name}

    monkeypatch.setitem(
        sys.modules,
        "hotvect.pyhotvect",
        SimpleNamespace(
            AlgorithmPipeline=_make_fake_algorithm_pipeline(base_definition, captured),
            AlgorithmPipelineContext=FakeAlgorithmPipelineContext,
        ),
    )
    monkeypatch.setitem(sys.modules, "hotvect.evaluation.evaluation", SimpleNamespace(standard_evaluation=object()))
    monkeypatch.setitem(
        sys.modules, "hotvect.sagemaker.execution", SimpleNamespace(OneShotSagemakerExecutor=FakeExecutor)
    )
    _install_fake_backtest_module(monkeypatch)
    monkeypatch.setattr(cli_sagemaker, "resolve_template_path", lambda *_args, **_kwargs: SimpleNamespace(path=None))
    monkeypatch.setattr(cli_sagemaker, "resolve_training_image", lambda **_kwargs: "registry.example/hotvect:10.49.0")
    monkeypatch.setattr(cli_sagemaker, "build_one_shot_training_job_name", lambda **_kwargs: "eval-job")
    monkeypatch.setattr(
        cli_sagemaker,
        "build_one_shot_effective_algorithm_definition",
        lambda *_args, **_kwargs: base_definition,
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "build_training_job_definition",
        lambda **_kwargs: {
            "TrainingJobName": "eval-job",
            "OutputDataConfig": {"S3OutputPath": "s3://bucket/output"},
            "AlgorithmSpecification": {"TrainingImage": "registry.example/hotvect:10.49.0"},
            "HyperParameters": {},
            "InputDataConfig": [],
        },
    )

    args = SimpleNamespace(
        sagemaker_job_prefix="ml-exp-test",
        source_s3_uri="s3://bucket/cached-prediction",
        algorithm_jar=tmp_path / "algo.jar",
        algorithm_name="demo-algo",
        algorithm_override=None,
        sagemaker_config=None,
        role_arn="arn:aws:iam::123456789012:role/TestRole",
        s3_output_base="s3://bucket/output",
        instance_type="ml.m5.large",
        volume_gb=None,
        max_runtime_seconds=None,
        training_image=None,
        parameter_s3_uri=None,
        include_feature_store_responses=False,
        samples=None,
        target_rps=None,
        target_throughput_fraction=None,
        assume_role_arn=None,
    )

    cli_sagemaker._submit_one_shot_sagemaker_job(
        task="evaluate", task_kind_short="eval", args=args, algorithm_source=_direct_source(tmp_path)
    )

    hp = captured["job_def"]["HyperParameters"]
    assert hp["hotvect_task"] == "evaluate"
    assert hp["hotvect_source_channel"] == "source"
    assert "s3_uri_parameter_zip" not in hp
    assert "hotvect_offline_source_manifest_s3_uri" not in hp
    assert captured["ran"] is True


def test_submit_one_shot_sagemaker_job_uses_override_fragment_for_evaluate(monkeypatch, tmp_path: Path):
    captured = {}
    base_definition = {
        "algorithm_name": "demo-algo",
        "algorithm_version": "1.2.3",
        "hyperparameter_version": "eval-hp",
        "dependencies": ["child-model"],
    }
    override_path = tmp_path / "override.json"
    override_path.write_text(json.dumps({"training_lag_days": 7}))

    class FakeAlgorithmPipelineContext:
        def __init__(self, **_kwargs):
            pass

    class FakeExecutor:
        def __init__(self, training_job_definition, output_slug, role_arn_to_assume):
            captured["job_def"] = training_job_definition
            captured["output_slug"] = output_slug
            self.hyperparameters = training_job_definition["HyperParameters"]
            self.hyperparameters["s3_uri_result_file"] = "s3://bucket/output/result.json"
            self.hyperparameters["s3_uri_metadata"] = "s3://bucket/output/metadata"
            self.training_job_name = training_job_definition["TrainingJobName"]
            self.sagemaker_output_s3_path = "s3://bucket/output/eval-job"
            self.s3_client = object()

        def run(self):
            captured["ran"] = True
            return {}

        def build_submission_manifest(self, _response):
            return {"training_job_name": self.training_job_name}

    monkeypatch.setitem(
        sys.modules,
        "hotvect.pyhotvect",
        SimpleNamespace(
            AlgorithmPipeline=_make_fake_algorithm_pipeline(base_definition, captured),
            AlgorithmPipelineContext=FakeAlgorithmPipelineContext,
        ),
    )
    monkeypatch.setitem(sys.modules, "hotvect.evaluation.evaluation", SimpleNamespace(standard_evaluation=object()))
    monkeypatch.setitem(
        sys.modules, "hotvect.sagemaker.execution", SimpleNamespace(OneShotSagemakerExecutor=FakeExecutor)
    )
    _install_fake_backtest_module(monkeypatch)
    monkeypatch.setattr(cli_sagemaker, "resolve_template_path", lambda *_args, **_kwargs: SimpleNamespace(path=None))
    monkeypatch.setattr(cli_sagemaker, "resolve_training_image", lambda **_kwargs: "registry.example/hotvect:10.49.0")
    monkeypatch.setattr(cli_sagemaker, "build_one_shot_training_job_name", lambda **_kwargs: "eval-job")
    monkeypatch.setattr(
        cli_sagemaker,
        "build_one_shot_effective_algorithm_definition",
        lambda *_args, **_kwargs: {
            **base_definition,
            "training_lag_days": 7,
        },
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "build_training_job_definition",
        lambda **_kwargs: {
            "TrainingJobName": "eval-job",
            "OutputDataConfig": {"S3OutputPath": "s3://bucket/output"},
            "AlgorithmSpecification": {"TrainingImage": "registry.example/hotvect:10.49.0"},
            "HyperParameters": {},
            "InputDataConfig": [],
        },
    )

    args = SimpleNamespace(
        sagemaker_job_prefix="ml-exp-test",
        source_s3_uri="s3://bucket/cached-prediction",
        algorithm_jar=tmp_path / "algo.jar",
        algorithm_name="demo-algo",
        algorithm_override=str(override_path),
        sagemaker_config=None,
        role_arn="arn:aws:iam::123456789012:role/TestRole",
        s3_output_base="s3://bucket/output",
        instance_type="ml.m5.large",
        volume_gb=None,
        max_runtime_seconds=None,
        training_image=None,
        parameter_s3_uri=None,
        include_feature_store_responses=False,
        samples=None,
        target_rps=None,
        target_throughput_fraction=None,
        assume_role_arn=None,
    )

    cli_sagemaker._submit_one_shot_sagemaker_job(
        task="evaluate", task_kind_short="eval", args=args, algorithm_source=_direct_source(tmp_path)
    )

    assert captured["output_slug"] == "demo-algo@1.2.3-eval-hp"
    assert captured["ran"] is True


def test_submit_one_shot_sagemaker_job_applies_algorithm_job_overrides(monkeypatch, tmp_path: Path):
    captured = {}
    base_definition = {
        "algorithm_name": "demo-algo",
        "algorithm_version": "1.2.3",
        "hyperparameter_version": "eval-hp",
        "dependencies": ["child-model"],
        "sagemaker_training_job_definition": {
            "EnableManagedSpotTraining": True,
            "StoppingCondition": {"MaxWaitTimeInSeconds": 172800},
        },
        "sagemaker_execution_parameters": {
            "instance_type": "ml.m6i.4xlarge",
            "volume_size_in_gb": 64,
            "max_runtime": 7200,
        },
    }

    class FakeAlgorithmPipelineContext:
        def __init__(self, **_kwargs):
            pass

    class FakeExecutor:
        def __init__(self, training_job_definition, output_slug, role_arn_to_assume):
            del output_slug, role_arn_to_assume
            captured["job_def"] = training_job_definition
            self.hyperparameters = training_job_definition["HyperParameters"]
            self.hyperparameters["s3_uri_result_file"] = "s3://bucket/output/result.json"
            self.hyperparameters["s3_uri_metadata"] = "s3://bucket/output/metadata"
            self.training_job_name = training_job_definition["TrainingJobName"]
            self.sagemaker_output_s3_path = "s3://bucket/output/eval-job"
            self.s3_client = object()

        def run(self):
            captured["ran"] = True
            return {}

        def build_submission_manifest(self, _response):
            return {"training_job_name": self.training_job_name}

    monkeypatch.setitem(
        sys.modules,
        "hotvect.pyhotvect",
        SimpleNamespace(
            AlgorithmPipeline=_make_fake_algorithm_pipeline(base_definition, captured),
            AlgorithmPipelineContext=FakeAlgorithmPipelineContext,
        ),
    )
    monkeypatch.setitem(sys.modules, "hotvect.evaluation.evaluation", SimpleNamespace(standard_evaluation=object()))
    monkeypatch.setitem(
        sys.modules, "hotvect.sagemaker.execution", SimpleNamespace(OneShotSagemakerExecutor=FakeExecutor)
    )
    _install_fake_backtest_module(monkeypatch)
    monkeypatch.setattr(cli_sagemaker, "resolve_template_path", lambda *_args, **_kwargs: SimpleNamespace(path=None))
    monkeypatch.setattr(cli_sagemaker, "resolve_training_image", lambda **_kwargs: "registry.example/hotvect:10.49.0")
    monkeypatch.setattr(cli_sagemaker, "build_one_shot_training_job_name", lambda **_kwargs: "eval-job")
    monkeypatch.setattr(
        cli_sagemaker,
        "build_one_shot_effective_algorithm_definition",
        lambda *_args, **_kwargs: base_definition,
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "build_training_job_definition",
        lambda **_kwargs: {
            "TrainingJobName": "eval-job",
            "OutputDataConfig": {"S3OutputPath": "s3://bucket/output"},
            "AlgorithmSpecification": {
                "TrainingImage": "registry.example/hotvect:10.49.0",
                "TrainingInputMode": "FastFile",
            },
            "HyperParameters": {},
            "InputDataConfig": [],
            "ResourceConfig": {"InstanceType": "ml.t3.medium", "InstanceCount": 1, "VolumeSizeInGB": 30},
            "StoppingCondition": {"MaxRuntimeInSeconds": 3600},
        },
    )

    args = SimpleNamespace(
        sagemaker_job_prefix="ml-exp-test",
        source_s3_uri="s3://bucket/cached-prediction",
        algorithm_jar=tmp_path / "algo.jar",
        algorithm_name="demo-algo",
        algorithm_override=None,
        sagemaker_config=None,
        role_arn="arn:aws:iam::123456789012:role/TestRole",
        s3_output_base="s3://bucket/output",
        instance_type="ml.t3.medium",
        volume_gb=None,
        max_runtime_seconds=None,
        training_image=None,
        parameter_s3_uri=None,
        include_feature_store_responses=False,
        samples=None,
        target_rps=None,
        target_throughput_fraction=None,
        assume_role_arn=None,
    )

    cli_sagemaker._submit_one_shot_sagemaker_job(
        task="evaluate", task_kind_short="eval", args=args, algorithm_source=_direct_source(tmp_path)
    )

    assert captured["job_def"]["EnableManagedSpotTraining"] is True
    assert captured["job_def"]["StoppingCondition"]["MaxWaitTimeInSeconds"] == 172800
    assert captured["job_def"]["StoppingCondition"]["MaxRuntimeInSeconds"] == 7200
    assert captured["job_def"]["ResourceConfig"]["InstanceType"] == "ml.t3.medium"
    assert captured["job_def"]["ResourceConfig"]["VolumeSizeInGB"] == 64
    assert captured["ran"] is True


def test_declared_evaluate_stages_project_and_runs_on_saved_predictions(monkeypatch, tmp_path: Path):
    import argparse
    import shutil
    from unittest.mock import Mock

    import boto3

    from hotvect.cli.offline import EvaluateCommand
    from hotvect.evaluation.conversion import evaluation_metric_values
    from hotvect.sagemaker.tasks import run_one_shot_from_sagemaker_env
    from hotvect.test.unit.test_algorithm_python_project import EXAMPLE, pipeline

    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    monkeypatch.setenv("UV_OFFLINE", "1")
    local_project = tmp_path / "evaluator"
    shutil.copytree(EXAMPLE, local_project)
    config = {
        "include_defaults": False,
        "metrics": {"mean_score": {"enabled": True}},
        "projects": {"shop": str(local_project)},
        "functions": [{"project": "shop", "function": "evaluation/custom_metrics.py:sum_reward"}],
    }
    p = pipeline(tmp_path, config, include_project=False)
    expected = p.evaluate(True)
    # The worker can access only uploaded artifacts and its input channel.
    objects = {}

    def upload_file(Bucket, Key, Filename):
        objects[f"s3://{Bucket}/{Key}"] = Path(Filename).read_bytes()

    def download_file(Bucket, Key, Filename):
        Path(Filename).write_bytes(objects[f"s3://{Bucket}/{Key}"])

    s3 = SimpleNamespace(upload_file=upload_file, download_file=download_file)
    sagemaker = Mock()
    clients = {"s3": s3, "sagemaker": sagemaker}
    monkeypatch.setattr(boto3, "Session", lambda **_: SimpleNamespace(client=clients.__getitem__))
    monkeypatch.setattr(boto3, "client", clients.__getitem__)

    monkeypatch.setattr(cli_sagemaker, "resolve_template_path", lambda *_args: SimpleNamespace(path=None))
    cmd = EvaluateCommand()
    parser = argparse.ArgumentParser()
    cmd.add_arguments(parser)
    args = parser.parse_args(
        [
            "--sagemaker",
            "--algorithm-jar",
            str(p.algorithm_jar_path()),
            "--algorithm-name",
            "test-algo",
            "--sagemaker-job-prefix",
            "test-eval",
            "--source-s3-uri",
            "s3://bucket/predictions",
            "--s3-output-base",
            "s3://bucket/out",
            "--instance-type",
            "ml.m5.large",
            "--role-arn",
            "arn:aws:iam::123456789012:role/TestRole",
            "--training-image",
            "registry.example/hotvect:11.6.0",
        ]
    )
    for unsupported in ("11.5.0", "12.1.0"):
        with pytest.raises(ValueError, match="Algorithm-declared evaluation requires"):
            cmd.execute(
                argparse.Namespace(**(vars(args) | {"training_image": f"registry.example/hotvect:{unsupported}"}))
            )
        sagemaker.create_training_job.assert_not_called()
        assert not objects
    cmd.execute(args)
    hp = sagemaker.create_training_job.call_args.kwargs["HyperParameters"]
    assert "s3_uri_parameter_zip" not in hp
    local_project.rename(tmp_path / "unavailable-project")
    Path(p.algorithm_jar_path()).rename(tmp_path / "unavailable.jar")
    shutil.copytree(p.test_result_file_path(), tmp_path / "input/data/source")
    output = tmp_path / "output"
    output.mkdir()
    env = SimpleNamespace(hyperparameters=hp, input_dir=tmp_path / "input", output_data_dir=output, output_dir=output)
    monkeypatch.setitem(sys.modules, "sagemaker_training.environment", SimpleNamespace(Environment=lambda: env))

    run_one_shot_from_sagemaker_env()
    uri = json.loads(hp["hotvect_task_output"])["s3_uri"]
    actual = json.loads(objects[f"{uri}/evaluation.json"])
    assert actual["sum_reward"] == {"value": 30}
    assert evaluation_metric_values(actual) == evaluation_metric_values(expected)
    assert actual["evaluation_policy"]["definition_sha256"] == expected["evaluation_policy"]["definition_sha256"]
    assert actual["python_projects"]["shop"]["source"]["url"].startswith("s3://")
    assert json.loads(objects[hp["s3_uri_result_file"]])["task"] == "evaluate"


def test_run_task_evaluate_writes_evaluation_output(monkeypatch, tmp_path: Path):
    import hotvect.sagemaker.tasks as st
    from hotvect.evaluation import evaluation

    source_dir = tmp_path / "source"
    metadata_dir = tmp_path / "meta"
    output_dir = tmp_path / "out"
    source_dir.mkdir()
    metadata_dir.mkdir()
    output_dir.mkdir()
    (source_dir / "part-00000.jsonl").write_text('{"example_id":"example-1","result":[]}\n')

    req = st.OneShotTaskRequest(
        task="evaluate",
        source_dir=source_dir,
        metadata_dir=metadata_dir,
        output_dir=output_dir,
        task_output_s3_uri="s3://bucket/output",
        samples=None,
        target_rps=None,
        target_throughput_fraction=None,
        algorithm_source=None,
    )

    captured = {}

    def _fake_standard_evaluation(path):
        captured["path"] = path
        return {"roc_auc": {"mean": 0.5}, "ndcg_at_10": 0.4}

    monkeypatch.setattr(evaluation, "standard_evaluation", _fake_standard_evaluation)

    task_metadata = st._run_task(req)

    result_path = output_dir / "evaluation.json"
    metadata_path = metadata_dir / "evaluate" / "metadata.json"
    assert captured["path"] == str(source_dir)
    assert result_path.is_file()
    assert metadata_path.is_file()
    assert json.loads(result_path.read_text()) == {"roc_auc": {"mean": 0.5}, "ndcg_at_10": 0.4}
    assert task_metadata["destination_file"] == str(result_path)
    assert task_metadata["evaluated_source_path"] == str(source_dir)


def test_run_task_evaluate_accepts_root_level_part_files_with_control_sidecar(monkeypatch, tmp_path: Path):
    import hotvect.sagemaker.tasks as st
    from hotvect.evaluation import evaluation

    source_dir = tmp_path / "source"
    metadata_dir = tmp_path / "meta"
    output_dir = tmp_path / "out"
    source_dir.mkdir()
    metadata_dir.mkdir()
    output_dir.mkdir()
    (source_dir / "_SUCCESS").write_text("")
    (source_dir / "part-00000.jsonl").write_text('{"example_id":"example-1","result":[]}\n')

    req = st.OneShotTaskRequest(
        task="evaluate",
        source_dir=source_dir,
        metadata_dir=metadata_dir,
        output_dir=output_dir,
        task_output_s3_uri="s3://bucket/output",
        samples=None,
        target_rps=None,
        target_throughput_fraction=None,
        algorithm_source=None,
    )

    captured = {}

    def _fake_standard_evaluation(path):
        captured["path"] = path
        return {"roc_auc": {"mean": 0.5}}

    monkeypatch.setattr(evaluation, "standard_evaluation", _fake_standard_evaluation)

    st._run_task(req)

    assert captured["path"] == str(source_dir)


def test_run_task_evaluate_accepts_predict_task_root_with_out_prediction(monkeypatch, tmp_path: Path):
    import hotvect.sagemaker.tasks as st
    from hotvect.evaluation import evaluation

    source_dir = tmp_path / "source"
    prediction_dir = source_dir / "out" / "prediction"
    metadata_dir = tmp_path / "meta"
    output_dir = tmp_path / "out"
    prediction_dir.mkdir(parents=True)
    metadata_dir.mkdir()
    output_dir.mkdir()
    (source_dir / "meta").mkdir()
    (prediction_dir / "part-00000.jsonl").write_text('{"example_id":"example-1","result":[]}\n')

    req = st.OneShotTaskRequest(
        task="evaluate",
        source_dir=source_dir,
        metadata_dir=metadata_dir,
        output_dir=output_dir,
        task_output_s3_uri="s3://bucket/output",
        samples=None,
        target_rps=None,
        target_throughput_fraction=None,
        algorithm_source=None,
    )

    captured = {}

    def _fake_standard_evaluation(path):
        captured["path"] = path
        return {"roc_auc": {"mean": 0.5}}

    monkeypatch.setattr(evaluation, "standard_evaluation", _fake_standard_evaluation)

    st._run_task(req)

    assert captured["path"] == str(prediction_dir)


def test_run_task_evaluate_rejects_multiple_root_level_non_part_prediction_files(tmp_path: Path):
    import hotvect.sagemaker.tasks as st

    source_dir = tmp_path / "source"
    metadata_dir = tmp_path / "meta"
    output_dir = tmp_path / "out"
    source_dir.mkdir()
    metadata_dir.mkdir()
    output_dir.mkdir()
    (source_dir / "shard_0.jsonl").write_text('{"example_id":"example-1","result":[]}\n')
    (source_dir / "shard_1.jsonl").write_text('{"example_id":"example-2","result":[]}\n')

    req = st.OneShotTaskRequest(
        task="evaluate",
        source_dir=source_dir,
        metadata_dir=metadata_dir,
        output_dir=output_dir,
        task_output_s3_uri="s3://bucket/output",
        samples=None,
        target_rps=None,
        target_throughput_fraction=None,
        algorithm_source=None,
    )

    with pytest.raises(FileNotFoundError, match="Could not locate prediction input"):
        st._run_task(req)


def test_upload_single_public_output_writes_predict_parts_at_public_prefix(monkeypatch, tmp_path: Path):
    import hotvect.sagemaker.tasks as st

    output_dir = tmp_path / "out"
    prediction_dir = output_dir / "prediction"
    prediction_dir.mkdir(parents=True)
    (prediction_dir / "part-00000.jsonl").write_text('{"example_id":"a"}\n', encoding="utf-8")
    (prediction_dir / "part-00001.jsonl").write_text('{"example_id":"b"}\n', encoding="utf-8")

    req = st.OneShotTaskRequest(
        task="predict",
        source_dir=tmp_path / "source",
        metadata_dir=tmp_path / "meta",
        output_dir=output_dir,
        task_output_s3_uri="s3://bucket/output",
        samples=None,
        target_rps=None,
        target_throughput_fraction=None,
        algorithm_source=_direct_source(tmp_path),
    )

    uploads = []

    def _capture_upload(local_path: str, s3_uri: str, _s3_client, *, fail_fast: bool = False) -> None:
        uploads.append((Path(local_path).name, s3_uri, fail_fast))

    monkeypatch.setattr(st, "_upload_file_to_s3", _capture_upload)

    st._upload_single_public_output(req, object())

    assert uploads == [
        ("part-00000.jsonl", "s3://bucket/output/part-00000.jsonl", True),
        ("part-00001.jsonl", "s3://bucket/output/part-00001.jsonl", True),
    ]


def test_run_task_evaluate_accepts_single_prediction_file_in_source_channel(monkeypatch, tmp_path: Path):
    import hotvect.sagemaker.tasks as st
    from hotvect.evaluation import evaluation

    source_dir = tmp_path / "source"
    metadata_dir = tmp_path / "meta"
    output_dir = tmp_path / "out"
    source_dir.mkdir()
    metadata_dir.mkdir()
    output_dir.mkdir()
    prediction_file = source_dir / "prediction.jsonl"
    prediction_file.write_text('{"example_id": "example-1", "result": []}\n')

    req = st.OneShotTaskRequest(
        task="evaluate",
        source_dir=source_dir,
        metadata_dir=metadata_dir,
        output_dir=output_dir,
        task_output_s3_uri="s3://bucket/output",
        samples=None,
        target_rps=None,
        target_throughput_fraction=None,
        algorithm_source=None,
    )

    captured = {}

    def _fake_standard_evaluation(path):
        captured["path"] = path
        return {"roc_auc": {"mean": 0.5}}

    monkeypatch.setattr(evaluation, "standard_evaluation", _fake_standard_evaluation)

    st._run_task(req)

    assert captured["path"] == str(prediction_file)


def test_run_task_evaluate_accepts_single_prediction_file_with_underscore_sidecar(monkeypatch, tmp_path: Path):
    import hotvect.sagemaker.tasks as st
    from hotvect.evaluation import evaluation

    source_dir = tmp_path / "source"
    metadata_dir = tmp_path / "meta"
    output_dir = tmp_path / "out"
    source_dir.mkdir()
    metadata_dir.mkdir()
    output_dir.mkdir()
    (source_dir / "_metadata.json").write_text('{"job": "metadata"}\n')
    prediction_file = source_dir / "prediction.jsonl"
    prediction_file.write_text('{"example_id": "example-1", "result": []}\n')

    req = st.OneShotTaskRequest(
        task="evaluate",
        source_dir=source_dir,
        metadata_dir=metadata_dir,
        output_dir=output_dir,
        task_output_s3_uri="s3://bucket/output",
        samples=None,
        target_rps=None,
        target_throughput_fraction=None,
        algorithm_source=None,
    )

    captured = {}

    def _fake_standard_evaluation(path):
        captured["path"] = path
        return {"roc_auc": {"mean": 0.5}}

    monkeypatch.setattr(evaluation, "standard_evaluation", _fake_standard_evaluation)

    st._run_task(req)

    assert captured["path"] == str(prediction_file)


def test_run_task_evaluate_rejects_underscore_metadata_without_prediction(tmp_path: Path):
    import hotvect.sagemaker.tasks as st

    source_dir = tmp_path / "source"
    metadata_dir = tmp_path / "meta"
    output_dir = tmp_path / "out"
    source_dir.mkdir()
    metadata_dir.mkdir()
    output_dir.mkdir()
    (source_dir / "_metadata.json").write_text('{"job": "metadata"}\n')

    req = st.OneShotTaskRequest(
        task="evaluate",
        source_dir=source_dir,
        metadata_dir=metadata_dir,
        output_dir=output_dir,
        task_output_s3_uri="s3://bucket/output",
        samples=None,
        target_rps=None,
        target_throughput_fraction=None,
        algorithm_source=None,
    )

    with pytest.raises(FileNotFoundError, match="Could not locate prediction input"):
        st._run_task(req)


def test_run_one_shot_from_sagemaker_env_supports_evaluate_without_parameter_zip(monkeypatch, tmp_path: Path):
    import hotvect.sagemaker.tasks as st

    captured = {}
    downloads = []

    class FakeEnvironment:
        def __init__(self):
            self.hyperparameters = {
                "hotvect_task": "evaluate",
                "hotvect_task_output": json.dumps({"s3_uri": "s3://bucket/output", "compression": "none"}),
                "s3_uri_metadata": "s3://bucket/meta",
                "s3_uri_result_file": "s3://bucket/result.json",
                "hotvect_source_channel": "source",
            }
            self.input_dir = str(tmp_path / "input")
            self.output_data_dir = str(tmp_path / "output_data")
            self.output_dir = str(tmp_path / "output")

    env_module = ModuleType("sagemaker_training.environment")
    env_module.Environment = FakeEnvironment
    monkeypatch.setitem(sys.modules, "sagemaker_training", ModuleType("sagemaker_training"))
    monkeypatch.setitem(sys.modules, "sagemaker_training.environment", env_module)
    monkeypatch.setattr(
        st.boto3, "client", lambda *_args, **_kwargs: _make_fake_definition_s3_client({"algorithm_name": "demo-algo"})
    )
    monkeypatch.setattr(st, "_upload_directory_to_s3", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(st, "_upload_file_to_s3", lambda *_args, **_kwargs: None)

    def _capture_run_task(req, **_kwargs):
        captured["req"] = req
        return {"ok": True}

    monkeypatch.setattr(st, "_run_task", _capture_run_task)

    input_source_dir = tmp_path / "input" / "data" / "source"
    input_source_dir.mkdir(parents=True)
    (tmp_path / "output").mkdir()

    st.run_one_shot_from_sagemaker_env()

    req = captured["req"]
    assert req.task == "evaluate"
    assert req.source_dir == input_source_dir
    assert req.task_output_s3_uri == "s3://bucket/output"
    assert downloads == []


def test_run_one_shot_from_sagemaker_env_does_not_use_predict_parameter_output_as_input(monkeypatch, tmp_path: Path):
    import hotvect.sagemaker.tasks as st

    captured = {}
    downloads = []

    class FakeEnvironment:
        def __init__(self):
            self.hyperparameters = {
                "hotvect_task": "encode",
                "hotvect_task_output": json.dumps({"s3_uri": "s3://bucket/output", "compression": "none"}),
                "hotvect_offline_source_manifest_s3_uri": "s3://bucket/offline-source/manifest.json",
                "s3_uri_metadata": "s3://bucket/meta",
                "s3_uri_result_file": "s3://bucket/result.json",
                "s3_uri_predict_parameters_zip": "s3://bucket/predict-params.zip",
                "hotvect_source_channel": "source",
            }
            self.input_dir = str(tmp_path / "input")
            self.output_data_dir = str(tmp_path / "output_data")
            self.output_dir = str(tmp_path / "output")

    env_module = ModuleType("sagemaker_training.environment")
    env_module.Environment = FakeEnvironment
    monkeypatch.setitem(sys.modules, "sagemaker_training", ModuleType("sagemaker_training"))
    monkeypatch.setitem(sys.modules, "sagemaker_training.environment", env_module)
    monkeypatch.setattr(
        st.boto3, "client", lambda *_args, **_kwargs: _make_fake_definition_s3_client({"algorithm_name": "demo-algo"})
    )
    monkeypatch.setattr(
        st,
        "materialize_offline_algorithm_source",
        lambda s3_uri, **_kwargs: downloads.append(s3_uri) or _direct_source(tmp_path),
    )
    monkeypatch.setattr(st, "_upload_directory_to_s3", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(st, "_upload_file_to_s3", lambda *_args, **_kwargs: None)

    def _capture_run_task(req, **_kwargs):
        captured["req"] = req
        return {"ok": True}

    monkeypatch.setattr(st, "_run_task", _capture_run_task)

    input_source_dir = tmp_path / "input" / "data" / "source"
    input_source_dir.mkdir(parents=True)
    (tmp_path / "output").mkdir()

    st.run_one_shot_from_sagemaker_env()

    req = captured["req"]
    assert req.task == "encode"
    assert req.source_dir == input_source_dir
    assert req.task_output_s3_uri == "s3://bucket/output"
    assert downloads == ["s3://bucket/offline-source/manifest.json"]


def test_run_one_shot_from_sagemaker_env_skips_legacy_output_upload_for_parallel_worker(monkeypatch, tmp_path: Path):
    import hotvect.sagemaker.tasks as st

    captured = {"directory_uploads": []}

    class FakeEnvironment:
        def __init__(self):
            self.hyperparameters = {
                "hotvect_task": "predict",
                "hotvect_offline_source_manifest_s3_uri": "s3://bucket/offline-source/manifest.json",
                "s3_uri_metadata": "s3://bucket/meta",
                "s3_uri_result_file": "s3://bucket/result.json",
                "hotvect_task_output": json.dumps({"s3_uri": "s3://bucket/final/", "compression": "none"}),
                "hotvect_parallel_execution": json.dumps({"worker_count": 4, "worker_index": 1}),
                "hotvect_source_channel": "source",
                "hotvect_unordered": "true",
            }
            self.input_dir = str(tmp_path / "input")
            self.output_data_dir = str(tmp_path / "output_data")
            self.output_dir = str(tmp_path / "output")

    env_module = ModuleType("sagemaker_training.environment")
    env_module.Environment = FakeEnvironment
    monkeypatch.setitem(sys.modules, "sagemaker_training", ModuleType("sagemaker_training"))
    monkeypatch.setitem(sys.modules, "sagemaker_training.environment", env_module)
    monkeypatch.setattr(
        st.boto3, "client", lambda *_args, **_kwargs: _make_fake_definition_s3_client({"algorithm_name": "demo-algo"})
    )
    monkeypatch.setattr(
        st,
        "materialize_offline_algorithm_source",
        lambda *_args, **_kwargs: _direct_source(tmp_path),
    )
    monkeypatch.setattr(
        st,
        "_upload_directory_to_s3",
        lambda local_dir, s3_uri, _client, **_kwargs: captured["directory_uploads"].append((local_dir, s3_uri)),
    )
    monkeypatch.setattr(st, "_upload_file_to_s3", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        st,
        "_upload_parallel_public_output",
        lambda req, _client: captured.setdefault("parallel_upload_req", req),
    )
    monkeypatch.setattr(st, "_run_task", lambda *_args, **_kwargs: {"ok": True})

    input_source_dir = tmp_path / "input" / "data" / "source"
    input_source_dir.mkdir(parents=True)
    (tmp_path / "output").mkdir()

    st.run_one_shot_from_sagemaker_env()

    assert captured["parallel_upload_req"].parallel_worker_index == 1
    assert captured["parallel_upload_req"].task_output_s3_uri == "s3://bucket/final/"
    assert [upload[1] for upload in captured["directory_uploads"]] == ["s3://bucket/meta"]


def test_run_one_shot_from_sagemaker_env_skips_public_output_upload_for_skipped_parallel_worker(
    monkeypatch, tmp_path: Path
):
    import hotvect.sagemaker.tasks as st

    captured = {"directory_uploads": [], "file_uploads": []}

    class FakeEnvironment:
        def __init__(self):
            self.hyperparameters = {
                "hotvect_task": "predict",
                "hotvect_offline_source_manifest_s3_uri": "s3://bucket/offline-source/manifest.json",
                "s3_uri_metadata": "s3://bucket/meta",
                "s3_uri_result_file": "s3://bucket/result.json",
                "hotvect_task_output": json.dumps({"s3_uri": "s3://bucket/final/", "compression": "none"}),
                "hotvect_parallel_execution": json.dumps({"worker_count": 4, "worker_index": 1}),
                "hotvect_source_channel": "source",
                "hotvect_unordered": "true",
            }
            self.input_dir = str(tmp_path / "input")
            self.output_data_dir = str(tmp_path / "output_data")
            self.output_dir = str(tmp_path / "output")
            self.job_name = "oneshot-job"

    env_module = ModuleType("sagemaker_training.environment")
    env_module.Environment = FakeEnvironment
    monkeypatch.setitem(sys.modules, "sagemaker_training", ModuleType("sagemaker_training"))
    monkeypatch.setitem(sys.modules, "sagemaker_training.environment", env_module)
    monkeypatch.setattr(
        st.boto3, "client", lambda *_args, **_kwargs: _make_fake_definition_s3_client({"algorithm_name": "demo-algo"})
    )
    monkeypatch.setattr(
        st,
        "materialize_offline_algorithm_source",
        lambda *_args, **_kwargs: _direct_source(tmp_path),
    )
    monkeypatch.setattr(
        st,
        "_upload_directory_to_s3",
        lambda local_dir, s3_uri, _client, **_kwargs: captured["directory_uploads"].append((local_dir, s3_uri)),
    )
    monkeypatch.setattr(
        st,
        "_upload_file_to_s3",
        lambda local_path, s3_uri, _client, **_kwargs: captured["file_uploads"].append((local_path, s3_uri)),
    )
    monkeypatch.setattr(
        st,
        "_upload_parallel_public_output",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("public output upload should be skipped")),
    )
    monkeypatch.setattr(st, "_run_task", lambda *_args, **_kwargs: {"skipped": True, "source_files_assigned": 0})

    input_source_dir = tmp_path / "input" / "data" / "source"
    input_source_dir.mkdir(parents=True)
    (tmp_path / "output").mkdir()

    st.run_one_shot_from_sagemaker_env()

    assert [upload[1] for upload in captured["directory_uploads"]] == ["s3://bucket/meta"]
    assert [upload[1] for upload in captured["file_uploads"]] == ["s3://bucket/result.json"]
    result = json.loads(Path(captured["file_uploads"][0][0]).read_text())
    assert result["sagemaker_training_job_name"] == "oneshot-job"
    assert result["s3_uri_result_file"] == "s3://bucket/result.json"


def test_run_one_shot_from_sagemaker_env_requires_hotvect_task_output(monkeypatch, tmp_path: Path):
    import hotvect.sagemaker.tasks as st

    class FakeEnvironment:
        def __init__(self):
            self.hyperparameters = {
                "hotvect_task": "evaluate",
                "s3_uri_algorithm_jar": "s3://bucket/algo.jar",
                "s3_uri_algorithm_definition": "s3://bucket/algo-def.json",
                "s3_uri_metadata": "s3://bucket/meta",
                "s3_uri_result_file": "s3://bucket/result.json",
                "s3_uri_task_output": "s3://bucket/output",
                "hotvect_source_channel": "source",
            }
            self.input_dir = str(tmp_path / "input")
            self.output_data_dir = str(tmp_path / "output_data")
            self.output_dir = str(tmp_path / "output")

    env_module = ModuleType("sagemaker_training.environment")
    env_module.Environment = FakeEnvironment
    monkeypatch.setitem(sys.modules, "sagemaker_training", ModuleType("sagemaker_training"))
    monkeypatch.setitem(sys.modules, "sagemaker_training.environment", env_module)

    with pytest.raises(ValueError, match="Missing: hotvect_task_output"):
        st.run_one_shot_from_sagemaker_env()


def test_run_one_shot_from_sagemaker_env_requires_offline_source_manifest(monkeypatch, tmp_path: Path):
    import hotvect.sagemaker.tasks as st

    class FakeEnvironment:
        def __init__(self):
            self.hyperparameters = {
                "hotvect_task": "predict",
                "hotvect_task_output": json.dumps({"s3_uri": "s3://bucket/output", "compression": "none"}),
                "s3_uri_metadata": "s3://bucket/meta",
                "s3_uri_result_file": "s3://bucket/result.json",
                "hotvect_source_channel": "source",
            }
            self.input_dir = str(tmp_path / "input")
            self.output_data_dir = str(tmp_path / "output_data")
            self.output_dir = str(tmp_path / "output")

    env_module = ModuleType("sagemaker_training.environment")
    env_module.Environment = FakeEnvironment
    monkeypatch.setitem(sys.modules, "sagemaker_training", ModuleType("sagemaker_training"))
    monkeypatch.setitem(sys.modules, "sagemaker_training.environment", env_module)
    monkeypatch.setattr(st.boto3, "client", lambda *_args, **_kwargs: object())

    with pytest.raises(ValueError, match="Missing: hotvect_offline_source_manifest_s3_uri"):
        st.run_one_shot_from_sagemaker_env()
