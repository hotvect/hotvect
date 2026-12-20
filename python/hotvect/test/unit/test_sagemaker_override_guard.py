import json
import zipfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import hotvect.sagemaker.execution as sagemaker_module
from hotvect.offline.task import EmsSnapshotSource, FixedCompositionSource
from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext
from hotvect.sagemaker.execution import SagemakerTrainingExecutor
from hotvect.test.unit.test_algorithm_python_project import DEFINITION, make_jar


@pytest.fixture(params=["fixed", "ems"])
def composed_pipeline(tmp_path, request):
    source = (
        FixedCompositionSource(tmp_path / "composition.json")
        if request.param == "fixed"
        else EmsSnapshotSource("root", tmp_path / "state.json", "/customer")
    )
    return SimpleNamespace(
        algorithm_pipeline_context=AlgorithmPipelineContext(
            algorithm_jar_path=tmp_path / "root.jar",
            data_base_path=tmp_path / "data",
            metadata_base_path=tmp_path / "meta",
            output_base_path=tmp_path / "out",
            algorithm_source=source,
        ),
        _cache_refresh_enabled=lambda: False,
        dependency_pipelines={},
    )


@pytest.mark.parametrize(
    "image",
    [
        "repo/hotvect:11.2.5",
        "repo/hotvect:11.2.5.dev999-cpu-tensorflow",
        "repo/hotvect:11.2.6",
        "repo/hotvect:11.2.99",
        "repo/hotvect:11.3.0",
        "repo/hotvect:11.3.0.dev999-cpu-torch",
        "repo/hotvect:11.3.1",
        "repo/hotvect:11.3.99",
        "repo/hotvect:10.99.0",
        "repo/hotvect:12.0.0",
        "repo/hotvect:12.1.9",
        "repo/hotvect:13.0.0",
        "repo/hotvect:latest",
        "repo/hotvect",
        "repo/hotvect@sha256:" + "a" * 64,
        None,
    ],
)
def test_composed_training_rejects_unsupported_images_before_aws_access(monkeypatch, composed_pipeline, image):
    session = MagicMock(side_effect=AssertionError("AWS must not be contacted for an unsupported image"))
    monkeypatch.setattr(sagemaker_module.boto3, "Session", session)

    with pytest.raises(ValueError, match=r"Composed SageMaker training requires.*>= 11\.4\.0"):
        SagemakerTrainingExecutor(
            algorithm_pipeline=composed_pipeline,
            training_job_definition={"AlgorithmSpecification": {"TrainingImage": image}},
        )
    session.assert_not_called()


def test_composed_training_rejects_old_script_image_before_assuming_role(monkeypatch, composed_pipeline):
    assume_role = MagicMock(side_effect=AssertionError("AWS must not be contacted for an unsupported image"))
    monkeypatch.setattr(sagemaker_module, "aws_session", assume_role)

    with pytest.raises(ValueError, match=r"Composed SageMaker training requires.*>= 11\.4\.0"):
        SagemakerTrainingExecutor(
            algorithm_pipeline=composed_pipeline,
            training_job_definition={
                "AlgorithmSpecification": {"TrainingImage": "repo/hotvect:11.2.5"},
                "HyperParameters": {"s3_uri_custom_jar": "s3://bucket/payload.zip"},
            },
            role_arn_to_assume="arn:aws:iam::123456789012:role/Training",
        )
    assume_role.assert_not_called()


@pytest.mark.parametrize(
    "tag",
    [
        "11.4.0",
        "11.4.0-cpu-tensorflow",
        "11.4.0.dev123-cpu-torch",
        "11.4.1",
        "11.5.0",
        "12.2.0",
        "12.2.0.dev123-cpu-torch",
        "12.3.0",
    ],
)
def test_composed_training_accepts_supported_images(composed_pipeline, tag):
    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.algorithm_pipeline = composed_pipeline
    executor.training_job_definition = {"AlgorithmSpecification": {"TrainingImage": f"repo/hotvect:{tag}"}}

    executor._fail_if_algorithm_source_would_be_ignored()


def test_source_image_requirement_does_not_apply_to_direct_training(composed_pipeline):
    composed_pipeline.algorithm_pipeline_context = composed_pipeline.algorithm_pipeline_context._replace(
        algorithm_source=None
    )
    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.algorithm_pipeline = composed_pipeline
    executor.training_job_definition = {"AlgorithmSpecification": {"TrainingImage": "repo/hotvect:11.2.5"}}

    executor._fail_if_algorithm_source_would_be_ignored()


def _write_test_jar(path: Path, *, algo_name: str, algo_def: dict) -> None:
    with zipfile.ZipFile(path, "w") as z:
        z.writestr(f"{algo_name}-algorithm-definition.json", json.dumps(algo_def).encode("utf-8"))


@pytest.mark.parametrize("tag", ["11.3.0", "11.4.0", "11.5.0", "11.6.0"])
def test_sagemaker_uploads_one_command_spelling_for_root_and_dependencies(tmp_path, tag):
    root = DEFINITION | {
        "training_command": "base",
        "dependencies": {"child@1.0.0": {"scope": "shared"}, "disabled": {"training_command": None}},
    }
    child = DEFINITION | {
        "algorithm_name": "child",
        "training": {"command": "train-child"},
        "dependencies": {"leaf": {"training": {"command": "overridden-leaf"}}},
    }
    leaf = DEFINITION | {"algorithm_name": "leaf", "training_command": "base-leaf"}
    disabled = DEFINITION | {"algorithm_name": "disabled", "training_command": "base-disabled"}
    jar = make_jar(
        tmp_path / "algorithm.jar",
        {f"{d['algorithm_name']}-algorithm-definition.json": json.dumps(d) for d in (child, leaf, disabled)},
        root,
        include_project=False,
    )
    ctx = AlgorithmPipelineContext(
        jar, tmp_path / "data", tmp_path / "meta", tmp_path / "out", shared_algorithm_jars={"child@1.0.0": jar}
    )
    pipeline = AlgorithmPipeline(ctx, ("test-algo", {"training": {"command": "train-root"}}), date(2000, 1, 1), None)
    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.algorithm_pipeline = pipeline
    executor.training_job_definition = {
        "AlgorithmSpecification": {"TrainingImage": f"repo/hotvect:{tag}"},
        "TrainingJobName": "job",
        "OutputDataConfig": {"S3OutputPath": "s3://bucket/out"},
        "HyperParameters": {"s3_uri_metadata": "s3://bucket/metadata"},
    }
    objects = {}
    executor._s3_client = MagicMock()
    executor._s3_client.upload_file.side_effect = lambda *, Filename, Bucket, Key: objects.update(
        {f"s3://{Bucket}/{Key}": Path(Filename).read_bytes()}
    )
    if executor._supports_training_source_manifest():
        executor._prepare_algorithm_source_for_sagemaker_execution()
        manifest = json.loads(
            objects[executor.hyperparameters[sagemaker_module.OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER]]
        )
        payload = manifest["source"]["algorithm_definition"]
    else:
        executor._prepare_algorithm_definition_for_sagemaker_execution()
        payload = json.loads(objects[executor.hyperparameters["s3_uri_algorithm_definition"]])
    assert json.loads(objects["s3://bucket/metadata/effective_algorithm_definition.json"]) == payload
    assert payload["training_command"] == "train-root"
    assert "training" not in payload
    assert pipeline.algorithm_definition["training"] == {"command": "train-root"}
    assert payload["dependencies"]["disabled"] == {"training_command": None}
    child_patch = payload["dependencies"]["child@1.0.0"]
    assert child_patch["scope"] == "shared"
    if tag == "11.6.0":
        rebuilt = AlgorithmPipeline(ctx, payload, date(2000, 1, 1), None)
        assert rebuilt.algorithm_definition["training"]["command"] == "train-root"
        assert (
            rebuilt.dependency_pipelines["child"].algorithm_definition
            == pipeline.dependency_pipelines["child"].algorithm_definition
        )
        assert not rebuilt.dependency_pipelines["disabled"].should_train()
    else:
        assert child_patch["training_command"] == "train-child"
        assert child_patch["dependencies"]["leaf"] == {"training": None, "training_command": "overridden-leaf"}


@pytest.mark.parametrize("location", ["external", "bundled", "dependency", "evaluation"])
def test_unsupported_python_stages_fail_before_opening_aws_clients(tmp_path, monkeypatch, location):
    training = {"command": "train", "project": "https://example.test/source.zip"}
    root = (
        DEFINITION
        | {
            "external": {"training": training},
            "bundled": {"training": {"command": "train"}},
            "dependency": {"dependencies": ["child"]},
            "evaluation": {"evaluation": {"include_defaults": False}},
        }[location]
    )
    child = DEFINITION | {"algorithm_name": "child", "training": training}
    jar = make_jar(
        tmp_path / "algorithm.jar",
        {"child-algorithm-definition.json": json.dumps(child)},
        root,
        include_project=location == "bundled",
    )
    ctx = AlgorithmPipelineContext(jar, tmp_path / "data", tmp_path / "meta", tmp_path / "out")
    pipeline = AlgorithmPipeline(ctx, "test-algo", date(2000, 1, 1), None)
    session = MagicMock()
    monkeypatch.setattr(sagemaker_module.boto3, "Session", session)
    name = "child" if location == "dependency" else "test-algo"
    with pytest.raises(ValueError, match=rf"for {name} requires a v11 Hotvect training image >= 11\.6\.0"):
        SagemakerTrainingExecutor(
            algorithm_pipeline=pipeline,
            training_job_definition={"AlgorithmSpecification": {"TrainingImage": "repo/hotvect:11.5.0"}},
        )
    session.assert_not_called()


@pytest.mark.parametrize(
    "leaf_training,leaf_dependency,error",
    [
        ({"training": {"command": "original"}}, {"leaf": {"training": {"command": "selected"}}}, None),
        ({"training_command": "original"}, {"leaf": {"training": {"command": "selected"}}}, "Unknown.*training"),
        ({"training": {"command": "selected"}}, {"leaf@1.0.0": {"scope": "shared"}}, "scoped dependency"),
    ],
)
def test_legacy_worker_checks_overrides_embedded_in_deeper_dependency_jars(
    tmp_path, leaf_training, leaf_dependency, error
):
    root = DEFINITION | {"dependencies": ["first"]}
    first = DEFINITION | {"algorithm_name": "first", "dependencies": ["second"]}
    second = DEFINITION | {"algorithm_name": "second", "dependencies": leaf_dependency}
    leaf = DEFINITION | {"algorithm_name": "leaf"} | leaf_training
    jar = make_jar(
        tmp_path / "algorithm.jar",
        {f"{d['algorithm_name']}-algorithm-definition.json": json.dumps(d) for d in (first, second, leaf)},
        root,
        include_project=False,
    )
    ctx = AlgorithmPipelineContext(jar, tmp_path / "data", tmp_path / "meta", tmp_path / "out")
    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    ctx = ctx._replace(shared_algorithm_jars={"leaf@1.0.0": jar})
    executor.algorithm_pipeline = AlgorithmPipeline(ctx, "test-algo", date(2000, 1, 1), None)
    executor.training_job_definition = {"AlgorithmSpecification": {"TrainingImage": "repo/hotvect:11.5.0"}}
    if error is None:
        payload = executor._algorithm_definition_payload_for_remote_rebuild()
        assert payload["dependencies"]["first"]["dependencies"]["second"]["dependencies"]["leaf"] == {
            "training_command": "selected"
        }
    else:
        with pytest.raises(ValueError, match=rf"cannot rebuild dependency .*{error}.*11\.6\.0"):
            executor._algorithm_definition_payload_for_remote_rebuild()


@pytest.mark.parametrize(
    "target,execution", [("encode-cache", {}), ("parameters", {"with_parameter": "s3://bucket/model.zip"})]
)
def test_legacy_worker_can_skip_project_training(tmp_path, target, execution):
    root = DEFINITION | {
        "training": {"command": "train", "project": "https://example.test/project.zip"},
        "evaluation": {"include_defaults": False},
        "hotvect_execution_parameters": execution,
    }
    jar = make_jar(tmp_path / "algorithm.jar", definition=root, include_project=False)
    ctx = AlgorithmPipelineContext(jar, tmp_path / "data", tmp_path / "meta", tmp_path / "out")
    pipeline = AlgorithmPipeline(ctx, "test-algo", date(2000, 1, 1), None, run_target=target)
    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.algorithm_pipeline = pipeline
    executor.training_job_definition = {"AlgorithmSpecification": {"TrainingImage": "repo/hotvect:11.5.0"}}
    executor._check_legacy_worker_stages(pipeline, target)
    wire = executor._algorithm_definition_payload_for_remote_rebuild()
    assert wire["training_command"] == "train"
    assert "evaluation" not in wire and "training" not in wire


def test_override_guard_raises_for_pre_s3_pipeline_parameters_image_when_effective_definition_differs(
    tmp_path: Path,
) -> None:
    algo_name = "my-algo"
    jar_def = {"algorithm_name": algo_name, "train_data_prefix": "train_a"}
    effective_def = {"algorithm_name": algo_name, "train_data_prefix": "train_b"}

    jar = tmp_path / "algo.jar"
    _write_test_jar(jar, algo_name=algo_name, algo_def=jar_def)

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.training_job_definition = {"AlgorithmSpecification": {"TrainingImage": "repo/hotvect:10.43.6"}}
    executor.algorithm_pipeline = SimpleNamespace(
        algorithm_name=algo_name,
        algorithm_definition=effective_def,
        algorithm_jar_path=lambda: jar,
    )

    with pytest.raises(ValueError, match=r"must be >= v10\.43\.7"):
        executor._fail_if_algorithm_overrides_would_be_ignored()


def test_override_guard_allows_s3_pipeline_parameters_image_when_effective_definition_differs(tmp_path: Path) -> None:
    algo_name = "my-algo"
    jar_def = {"algorithm_name": algo_name, "train_data_prefix": "train_a"}
    effective_def = {"algorithm_name": algo_name, "train_data_prefix": "train_b"}

    jar = tmp_path / "algo.jar"
    _write_test_jar(jar, algo_name=algo_name, algo_def=jar_def)

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.training_job_definition = {"AlgorithmSpecification": {"TrainingImage": "repo/hotvect:10.43.7"}}
    executor.algorithm_pipeline = SimpleNamespace(
        algorithm_name=algo_name,
        algorithm_definition=effective_def,
        algorithm_jar_path=lambda: jar,
    )

    executor._fail_if_algorithm_overrides_would_be_ignored()


def test_override_guard_raises_for_pre_s3_pipeline_parameters_image_when_jar_cannot_be_read(tmp_path: Path) -> None:
    jar = tmp_path / "algo.jar"
    jar.write_text("not a zip", encoding="utf-8")

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.training_job_definition = {"AlgorithmSpecification": {"TrainingImage": "repo/hotvect:10.43.6"}}
    executor.algorithm_pipeline = SimpleNamespace(
        algorithm_name="my-algo",
        algorithm_definition={"algorithm_name": "my-algo", "train_data_prefix": "train_b"},
        algorithm_jar_path=lambda: jar,
    )

    with pytest.raises(ValueError, match=r"must be >= v10\.43\.7"):
        executor._fail_if_algorithm_overrides_would_be_ignored()


def test_override_guard_skips_jar_inspection_for_s3_pipeline_parameters_image_when_jar_cannot_be_read(
    tmp_path: Path,
) -> None:
    jar = tmp_path / "algo.jar"
    jar.write_text("not a zip", encoding="utf-8")

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.training_job_definition = {"AlgorithmSpecification": {"TrainingImage": "repo/hotvect:10.43.7"}}
    executor.algorithm_pipeline = SimpleNamespace(
        algorithm_name="my-algo",
        algorithm_definition={"algorithm_name": "my-algo", "train_data_prefix": "train_b"},
        algorithm_jar_path=lambda: jar,
    )

    executor._fail_if_algorithm_overrides_would_be_ignored()


def test_override_guard_raises_for_pre_s3_pipeline_parameters_image_even_without_algorithm_override(
    tmp_path: Path,
) -> None:
    algo_name = "my-algo"
    jar_def = {"algorithm_name": algo_name, "train_data_prefix": "train_a"}

    jar = tmp_path / "algo.jar"
    _write_test_jar(jar, algo_name=algo_name, algo_def=jar_def)

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.training_job_definition = {"AlgorithmSpecification": {"TrainingImage": "repo/hotvect:10.43.6"}}
    executor.algorithm_pipeline = SimpleNamespace(
        algorithm_name=algo_name,
        algorithm_definition=jar_def,
        algorithm_jar_path=lambda: jar,
    )

    with pytest.raises(ValueError, match=r"must be >= v10\.43\.7"):
        executor._fail_if_algorithm_overrides_would_be_ignored()


def test_override_guard_allows_script_mode_on_legacy_image_when_effective_definition_differs(tmp_path: Path) -> None:
    algo_name = "my-algo"
    jar_def = {"algorithm_name": algo_name, "train_data_prefix": "train_a"}
    effective_def = {"algorithm_name": algo_name, "train_data_prefix": "train_b"}

    jar = tmp_path / "algo.jar"
    _write_test_jar(jar, algo_name=algo_name, algo_def=jar_def)

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.training_job_definition = {
        "AlgorithmSpecification": {"TrainingImage": "repo/hotvect:9.34.0"},
        "HyperParameters": {"s3_uri_custom_jar": "s3://bucket/payload.zip"},
    }
    executor.algorithm_pipeline = SimpleNamespace(
        algorithm_name=algo_name,
        algorithm_definition=effective_def,
        algorithm_jar_path=lambda: jar,
    )

    executor._fail_if_algorithm_overrides_would_be_ignored()


def test_prepare_algorithm_definition_uploads_effective_definition_for_remote_rebuild_and_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    uploads = {}

    def _fake_upload_json_to_s3(payload, s3_uri, _s3_client, fail_fast=False, default=None):
        del default
        uploads[s3_uri] = {
            "fail_fast": fail_fast,
            "payload": payload,
        }

    monkeypatch.setattr(sagemaker_module, "_upload_json_to_s3", _fake_upload_json_to_s3)

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor._s3_client = object()
    executor.training_job_definition = {
        "TrainingJobName": "train-job",
        "OutputDataConfig": {"S3OutputPath": "s3://bucket/output"},
        "HyperParameters": {"s3_uri_metadata": "s3://bucket/output/train-job/hp-slug/metadata"},
    }
    executor.algorithm_pipeline = SimpleNamespace(
        algorithm_name="demo-algo",
        algorithm_version="1.2.3",
        algorithm_definition_override={
            "hyperparameter_version": "hp-v1",
            "dependencies": {"child-model": {"number_of_training_days": 1}},
        },
        algorithm_definition={
            "algorithm_name": "demo-algo",
            "algorithm_version": "1.2.3",
            "hyperparameter_version": "hp-v1",
            "dependencies": ["child-model"],
            "training_lag_days": 7,
        },
        hyperparameter_slug=lambda: "hp-slug",
        dependency_pipelines={},
    )

    executor._prepare_algorithm_definition_for_sagemaker_execution()

    assert executor.hyperparameters["s3_uri_algorithm_definition"] == (
        "s3://bucket/output/train-job/hp-slug-algorithm_definition.json"
    )
    assert uploads["s3://bucket/output/train-job/hp-slug-algorithm_definition.json"] == {
        "fail_fast": True,
        "payload": {
            "algorithm_name": "demo-algo",
            "algorithm_version": "1.2.3",
            "hyperparameter_version": "hp-v1",
            "dependencies": ["child-model"],
            "training_lag_days": 7,
        },
    }
    assert uploads["s3://bucket/output/train-job/hp-slug/metadata/effective_algorithm_definition.json"] == {
        "fail_fast": False,
        "payload": {
            "algorithm_name": "demo-algo",
            "algorithm_version": "1.2.3",
            "hyperparameter_version": "hp-v1",
            "dependencies": ["child-model"],
            "training_lag_days": 7,
        },
    }
