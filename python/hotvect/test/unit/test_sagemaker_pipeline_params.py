from __future__ import annotations

import atexit
import json
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def _ensure_offline_util_jar_present() -> None:
    jar_dir = Path(__file__).resolve().parents[2] / "hotvectjar"
    jar_dir.mkdir(parents=True, exist_ok=True)
    required_patterns = {
        "hotvect-offline-util-*-jar-with-dependencies.jar": "hotvect-offline-util-test-jar-with-dependencies.jar",
        "hotvect-algorithm-demo-*-jar-with-dependencies.jar": "hotvect-algorithm-demo-test-jar-with-dependencies.jar",
    }
    for pattern, filename in required_patterns.items():
        existing = list(jar_dir.glob(pattern))
        if len(existing) == 0:
            dummy = jar_dir / filename
            dummy.touch(exist_ok=True)
            atexit.register(lambda path=dummy: path.unlink(missing_ok=True))


def _partition_cache_channel(channel_name: str, s3_uri: str) -> dict:
    return {
        "ChannelName": channel_name,
        "DataSource": {
            "S3DataSource": {
                "S3DataType": "S3Prefix",
                "S3Uri": s3_uri,
                "S3DataDistributionType": "FullyReplicated",
            }
        },
        "InputMode": "FastFile",
    }


@pytest.mark.parametrize("with_domain_jar", [False, True])
@pytest.mark.parametrize("source_kind", [None, "fixed", "ems"])
@pytest.mark.parametrize("remote_root", [False, True])
def test_sagemaker_pipeline_is_uploaded_to_s3(monkeypatch, tmp_path, source_kind, remote_root, with_domain_jar) -> None:
    from hotvect.offline.task import EmsSnapshotSource, FixedCompositionSource, OutcomeEvaluation

    source = None
    objects = {}
    root_jar = tmp_path / "root.jar"
    root_jar.write_bytes(b"training-root")
    root_definition = {"algorithm_name": "root", "algorithm_version": "1", "algorithm_parameters": {"override": True}}
    if source_kind is not None:
        policy = tmp_path / "policy.jar"
        policy.write_bytes(b"policy")
        domain = tmp_path / "domain.jar"
        domain.write_bytes(b"domain")
        document = tmp_path / "source.json"
        if source_kind == "fixed":
            document.write_text(
                json.dumps(
                    {
                        "root": "root@1",
                        "algorithms": {
                            "root@1": {"jar_uri": root_jar.as_uri()},
                            "policy@1": {"jar_uri": policy.as_uri()},
                        },
                        "slot_bindings": {"policy-slot": "policy@1"},
                    }
                )
            )
            source = FixedCompositionSource(document, (domain,))
        else:
            document.write_text(json.dumps({"algorithm": {"absolute_s3_algorithm_jar_path": policy.as_uri()}}))
            source = EmsSnapshotSource("root-slot", document, "/customer", (domain,))
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import (
        ALGO_PIPELINE_S3_BASENAME,
        ALGO_PIPELINE_S3_URI_HYPERPARAMETER,
        SagemakerTrainingExecutor,
    )

    def _eval(_: str) -> dict:
        return {"ok": True}

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor._s3_client = MagicMock()
    executor._s3_client.upload_file.side_effect = lambda *, Filename, Bucket, Key: objects.update(
        {(Bucket, Key): Path(Filename).read_bytes()}
    )
    executor._s3_client.download_file.side_effect = lambda *, Filename, Bucket, Key: Path(Filename).write_bytes(
        objects[(Bucket, Key)]
    )
    executor.training_job_definition = {
        "HyperParameters": {"s3_uri_metadata": "s3://bucket/output/bt-demo/algo/metadata"},
        "AlgorithmSpecification": {"TrainingImage": "hotvect:12.2.0"},
    }
    executor.algorithm_pipeline = SimpleNamespace(
        algorithm_name="root",
        algorithm_id_slug=lambda: "root@1.0.0",
        algorithm_jar_path=lambda: root_jar,
        algorithm_definition=root_definition,
        training_cutoff_time=datetime(2000, 1, 1, tzinfo=timezone.utc),
        dependency_pipelines={},
        _generation=lambda: None,
        should_train=lambda: False,
        evaluation_function=_eval,
        parameter_version="pv",
        run_target="evaluate",
        execute_performance_test=False,
        encode_test_data=True,
        execute_audit=True,
        data_environment="staging",
        ran_at="2000-01-01T12:00:00+00:00",
        encode_partition_dates_by_algorithm={
            "parent-algo": [date(2000, 1, 2)],
            "child-algo": [date(2000, 1, 2), date(2000, 1, 1)],
        },
        algorithm_pipeline_context=SimpleNamespace(
            training_execution=None,
            additional_jar_files=None,
            jvm_options=["-XX:MaxRAMPercentage=80.0"],
            max_threads=None,
            queue_length=None,
            read_queue_length=None,
            write_queue_length=None,
            batch_size=None,
            algorithm_source=source,
            output_base_path=tmp_path / "output",
        ),
    )
    executor._partition_cache_channel_names_by_root = {}
    executor._build_pipeline_benchmark_contract = lambda: {}
    upload = MagicMock(
        side_effect=lambda path, uri, *args, **kwargs: objects.update(
            {("bucket", uri.removeprefix("s3://bucket/")): Path(path).read_bytes()}
        )
    )
    monkeypatch.setattr("hotvect.sagemaker.execution._upload_file_to_s3", upload)
    domain_jar = tmp_path / "domain.jar"
    if with_domain_jar and source is None:
        domain_jar.write_bytes(b"domain-contract")
        executor.algorithm_pipeline.algorithm_pipeline_context.additional_jar_files = [domain_jar]
        generator = tmp_path / "generator.jar"
        generator.write_bytes(b"outcome generator")
        composition = tmp_path / "generator.json"
        composition.write_text(
            json.dumps(
                {
                    "root": "judge@1",
                    "algorithms": {"judge@1": {"jar_uri": generator.as_uri()}},
                    "slot_bindings": {},
                }
            )
        )
        executor.algorithm_pipeline.algorithm_pipeline_context.outcome_evaluation = OutcomeEvaluation(
            FixedCompositionSource(composition, (domain_jar,)),
            "example.Gain",
            "tfrecord",
        )

    executor._add_algorithm_pipeline_as_hyperparameter()

    expected_params = {
        "training_cutoff_time": "2000-01-01T00:00:00+00:00",
        "parameter_version": "pv",
        "run_target": "evaluate",
        "data_environment": "staging",
        "execute_performance_test": False,
        "encode_test_data": True,
        "execute_audit": True,
        "encode_partition_dates_by_algorithm": {
            "parent-algo": ["2000-01-02"],
            "child-algo": ["2000-01-02", "2000-01-01"],
        },
        "ran_at": "2000-01-01T12:00:00+00:00",
    }
    assert executor.hyperparameters[ALGO_PIPELINE_S3_URI_HYPERPARAMETER] == (
        "s3://bucket/output/bt-demo/algo/metadata/" + ALGO_PIPELINE_S3_BASENAME
    )
    put_object_kwargs = executor._s3_client.put_object.call_args.kwargs
    payload = json.loads(put_object_kwargs["Body"])
    assert payload["params"] == expected_params
    expected_context = {
        "jvm_options": ["-XX:MaxRAMPercentage=80.0"],
        "max_threads": None,
        "queue_length": None,
        "read_queue_length": None,
        "write_queue_length": None,
        "batch_size": None,
        "benchmark_contract": {},
        "partition_cache_channels": {},
    }
    upload.assert_not_called()
    assert payload["context"] == expected_context
    from hotvect.offline.source_manifest import OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder

    if remote_root:
        executor.hyperparameters["s3_uri_algorithm_jar"] = "s3://published/root.jar"
        objects[("published", "root.jar")] = b"training-root"
        with pytest.warns(FutureWarning, match="s3_uri_algorithm_jar"):
            executor._prepare_algorithm_source_for_sagemaker_execution()
    else:
        executor._prepare_algorithm_source_for_sagemaker_execution()
    assert "s3_uri_algorithm_jar" not in executor.hyperparameters
    assert "s3_uri_algorithm_definition" not in executor.hyperparameters
    root_uploads = [
        call for call in executor._s3_client.upload_file.call_args_list if call.kwargs["Filename"] == str(root_jar)
    ]
    assert len(root_uploads) == (0 if remote_root else 1)
    executor._s3_client.download_file.assert_not_called()
    executor._s3_client.download_fileobj.assert_not_called()
    manifest_uri = executor.hyperparameters[OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER]
    manifest = json.loads(objects[("bucket", manifest_uri.split("/", 3)[3])])
    root_descriptor = manifest["source"] if source is None else manifest["source"]["root"]
    assert root_descriptor["algorithm_definition"] == root_definition
    if remote_root:
        assert root_descriptor["algorithm_jar_s3_uri"] == "s3://published/root.jar"

    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder._s3_client = executor._s3_client
    rebuilder.sagemaker_env = SimpleNamespace(
        input_dir=str(tmp_path / "input"),
        output_data_dir=str(tmp_path / "job-output"),
        hyperparameters=executor.hyperparameters,
    )
    rebuilder._load_algorithm_pipeline_hyperparameter = lambda: payload
    monkeypatch.setattr("hotvect.sagemaker.execution.AlgorithmPipeline", lambda **kwargs: SimpleNamespace(**kwargs))
    monkeypatch.setattr(rebuilder, "_get_metadata_dir", lambda: str(tmp_path / "meta"))
    monkeypatch.setattr(rebuilder, "_get_output_dir", lambda: str(tmp_path / "out"))
    rebuilt_pipeline = rebuilder.rebuild_algorithm_pipeline()
    rebuilt_context = rebuilt_pipeline.algorithm_pipeline_context
    assert rebuilt_context.algorithm_jar_path.read_bytes() == b"training-root"
    assert rebuilt_pipeline.algorithm_definition == root_definition
    if with_domain_jar and source is None:
        selection = rebuilt_context.outcome_evaluation
        assert selection.reward_function == "example.Gain" and selection.format == "tfrecord"
        assert selection.output_directory == tmp_path / "job-output/outcome-evaluation"
        assert selection.generator.domain_model_jars[0].read_bytes() == b"domain-contract"
        document = json.loads(selection.generator.composition_path.read_text())
        assert document["root"] == "judge@1"
        assert document["algorithms"]["judge@1"]["jar_uri"].startswith("s3://bucket/")
    else:
        assert "outcome_evaluation" not in payload
        assert rebuilt_context.outcome_evaluation is None
    rebuilt = rebuilt_context.algorithm_source
    assert type(rebuilt) is type(source)
    if rebuilt is not None:
        assert rebuilt.domain_model_jars[0].read_bytes() == b"domain"
        document_path = rebuilt.composition_path if source_kind == "fixed" else rebuilt.state_path
        staged_document = document_path.read_text()
        assert "file://" not in staged_document
        assert "s3://bucket/output/bt-demo/algo/metadata/offline-source/artifacts/" in staged_document
        if source_kind == "ems":
            assert rebuilt.root_slot == "root-slot"
            assert rebuilt.assignment_key_json_pointer == "/customer"

    assert "evaluation_func" not in payload["params"]
    assert "encode_partition_dates" not in payload["params"]
    assert "prewarm_training_cutoff_times" not in payload["params"]
    assert payload["params"]["encode_partition_dates_by_algorithm"] == {
        "parent-algo": ["2000-01-02"],
        "child-algo": ["2000-01-02", "2000-01-01"],
    }


def test_sagemaker_pipeline_supports_large_payloads() -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import (
        ALGO_PIPELINE_S3_BASENAME,
        ALGO_PIPELINE_S3_URI_HYPERPARAMETER,
        SagemakerTrainingExecutor,
    )

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor._s3_client = MagicMock()
    executor.training_job_definition = {
        "HyperParameters": {"s3_uri_metadata": "s3://bucket/output/bt-demo/algo/metadata"},
    }
    executor.algorithm_pipeline = SimpleNamespace(
        training_cutoff_time=datetime(2000, 1, 1, tzinfo=timezone.utc),
        dependency_pipelines={},
        _generation=lambda: None,
        parameter_version="pv",
        run_target="evaluate",
        execute_performance_test=False,
        encode_test_data=True,
        execute_audit=True,
        data_environment="staging",
        ran_at="2000-01-01T12:00:00+00:00",
        encode_partition_dates_by_algorithm={f"algo-{idx}": [date(2000, 1, 1)] * 20 for idx in range(20)},
        algorithm_pipeline_context=SimpleNamespace(
            training_execution=None,
            additional_jar_files=None,
            jvm_options=None,
            max_threads=None,
            queue_length=None,
            read_queue_length=None,
            write_queue_length=None,
            batch_size=None,
            algorithm_source=None,
        ),
    )
    executor._partition_cache_channel_names_by_root = {}
    executor._build_pipeline_benchmark_contract = lambda: {}

    expected_payload = {
        "training_cutoff_time": "2000-01-01T00:00:00+00:00",
        "parameter_version": "pv",
        "run_target": "evaluate",
        "data_environment": "staging",
        "execute_performance_test": False,
        "encode_test_data": True,
        "execute_audit": True,
        "encode_partition_dates_by_algorithm": {f"algo-{idx}": ["2000-01-01"] * 20 for idx in range(20)},
        "ran_at": "2000-01-01T12:00:00+00:00",
    }
    executor._add_algorithm_pipeline_as_hyperparameter()

    assert executor.hyperparameters[ALGO_PIPELINE_S3_URI_HYPERPARAMETER] == (
        "s3://bucket/output/bt-demo/algo/metadata/" + ALGO_PIPELINE_S3_BASENAME
    )
    executor._s3_client.put_object.assert_called_once()
    put_object_kwargs = executor._s3_client.put_object.call_args.kwargs
    assert put_object_kwargs["Bucket"] == "bucket"
    assert put_object_kwargs["Key"] == "output/bt-demo/algo/metadata/pipeline.json"
    assert json.loads(put_object_kwargs["Body"])["params"] == expected_payload
    assert put_object_kwargs["ContentType"] == "application/json"


def test_sagemaker_pipeline_context_includes_split_queue_lengths() -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import SagemakerTrainingExecutor

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor._s3_client = MagicMock()
    executor.training_job_definition = {
        "HyperParameters": {"s3_uri_metadata": "s3://bucket/output/bt-demo/algo/metadata"}
    }
    executor._partition_cache_channel_names_by_root = {"s3://bucket/cache/algo@1.2.3": "hotvect_partition_cache_0"}
    executor.algorithm_pipeline = SimpleNamespace(
        training_cutoff_time=datetime(2000, 1, 1, tzinfo=timezone.utc),
        dependency_pipelines={},
        _generation=lambda: None,
        parameter_version="pv",
        run_target="evaluate",
        data_environment="production",
        execute_performance_test=True,
        encode_test_data=False,
        execute_audit=False,
        encode_partition_dates_by_algorithm=None,
        ran_at=None,
        algorithm_pipeline_context=SimpleNamespace(
            training_execution=None,
            additional_jar_files=None,
            jvm_options=None,
            max_threads=None,
            queue_length=7,
            read_queue_length=13,
            write_queue_length=17,
            batch_size=11,
            algorithm_source=None,
        ),
    )
    executor._build_pipeline_benchmark_contract = lambda: {}
    executor._add_algorithm_pipeline_as_hyperparameter()

    payload = json.loads(executor._s3_client.put_object.call_args.kwargs["Body"])["context"]
    assert payload["queue_length"] == 7
    assert payload["read_queue_length"] == 13
    assert payload["write_queue_length"] == 17
    assert payload["batch_size"] == 11
    assert "sagemaker_training_job_name" not in payload
    assert payload["partition_cache_channels"] == {"s3://bucket/cache/algo@1.2.3": "hotvect_partition_cache_0"}


def test_sagemaker_pipeline_context_includes_benchmark_contract() -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import (
        PARTITION_CACHE_CHANNEL_PREFIX,
        PREDICT_PARAMETERS_ZIP_HYPERPARAMETER,
        SagemakerTrainingExecutor,
    )

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor._s3_client = MagicMock()
    executor._partition_cache_channel_names_by_root = {}
    executor.training_job_definition = {
        "TrainingJobName": "bt-demo",
        "OutputDataConfig": {"S3OutputPath": "s3://bucket/output"},
        "AlgorithmSpecification": {"TrainingImage": "training-image"},
        "ResourceConfig": {"InstanceType": "ml.c7i.2xlarge"},
        "InputDataConfig": [
            {
                "ChannelName": "test-data",
                "DataSource": {"S3DataSource": {"S3Uri": "s3://bucket/test-data/"}},
            },
            {
                "ChannelName": f"{PARTITION_CACHE_CHANNEL_PREFIX}0",
                "DataSource": {"S3DataSource": {"S3Uri": "s3://bucket/cache/algo/partitions/encode/"}},
            },
        ],
        "HyperParameters": {
            "s3_uri_metadata": "s3://bucket/output/bt-demo/algo/metadata",
            "s3_uri_result_file": "s3://bucket/output/bt-demo/algo/result.json",
            PREDICT_PARAMETERS_ZIP_HYPERPARAMETER: "s3://bucket/output/bt-demo/algo/params.zip",
        },
    }
    executor.algorithm_pipeline = SimpleNamespace(
        training_cutoff_time=datetime(2000, 1, 1, tzinfo=timezone.utc),
        dependency_pipelines={},
        _generation=lambda: None,
        parameter_version="pv",
        run_target="evaluate",
        data_environment="production",
        execute_performance_test=True,
        encode_test_data=False,
        execute_audit=False,
        encode_partition_dates_by_algorithm=None,
        ran_at=None,
        algorithm_pipeline_context=SimpleNamespace(
            training_execution=None,
            additional_jar_files=None,
            jvm_options=None,
            max_threads=8,
            queue_length=None,
            read_queue_length=None,
            write_queue_length=None,
            batch_size=None,
            algorithm_source=None,
        ),
    )

    executor._add_algorithm_pipeline_as_hyperparameter()

    payload = json.loads(executor._s3_client.put_object.call_args.kwargs["Body"])["context"]
    assert payload["benchmark_contract"] == {
        "parameter_s3_uri": "s3://bucket/output/bt-demo/algo/params.zip",
        "instance_type": "ml.c7i.2xlarge",
        "training_image": "training-image",
        "max_threads": 8,
        "input_channels": {"test-data": "s3://bucket/test-data/"},
        "output_prefixes": {
            "metadata": "s3://bucket/output/bt-demo/algo/metadata",
            "result": "s3://bucket/output/bt-demo/algo/result.json",
            "predict_parameters": "s3://bucket/output/bt-demo/algo/params.zip",
            "sagemaker_output": "s3://bucket/output/bt-demo",
        },
    }


def test_sagemaker_adds_fastfile_partition_cache_channel_when_cache_exists() -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import PARTITION_CACHE_CHANNEL_PREFIX, SagemakerTrainingExecutor

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.training_job_definition = {
        "AlgorithmSpecification": {"TrainingInputMode": "FastFile"},
        "InputDataConfig": [],
    }
    executor._s3_client = MagicMock()
    executor._s3_client.list_objects_v2.return_value = {"KeyCount": 1}
    executor.algorithm_pipeline = SimpleNamespace(
        _uses_prebuilt_parameters=lambda: False,
        _uses_encode_partition_cache=lambda: True,
        _cache_refresh_enabled=lambda: False,
        _cache_algorithm_root=lambda: "s3://bucket/cache/algo@1.2.3",
        dependency_pipelines={},
    )

    executor._maybe_add_partition_cache_input_channel()

    assert executor.training_job_definition["InputDataConfig"] == [
        _partition_cache_channel(
            f"{PARTITION_CACHE_CHANNEL_PREFIX}0",
            "s3://bucket/cache/algo@1.2.3/partitions/encode/",
        )
    ]
    assert executor._partition_cache_channel_names_by_root == {
        "s3://bucket/cache/algo@1.2.3": f"{PARTITION_CACHE_CHANNEL_PREFIX}0"
    }


def test_sagemaker_adds_fastfile_partition_cache_channel_for_dependency() -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import PARTITION_CACHE_CHANNEL_PREFIX, SagemakerTrainingExecutor

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.training_job_definition = {
        "AlgorithmSpecification": {"TrainingInputMode": "FastFile"},
        "InputDataConfig": [],
    }
    executor._s3_client = MagicMock()
    executor._s3_client.list_objects_v2.return_value = {"KeyCount": 1}
    child_pipeline = SimpleNamespace(
        _uses_prebuilt_parameters=lambda: False,
        _uses_encode_partition_cache=lambda: True,
        _cache_refresh_enabled=lambda: False,
        _cache_algorithm_root=lambda: "s3://bucket/cache/child@1.2.3",
        dependency_pipelines={},
    )
    executor.algorithm_pipeline = SimpleNamespace(
        _uses_prebuilt_parameters=lambda: False,
        _uses_encode_partition_cache=lambda: False,
        _cache_refresh_enabled=lambda: False,
        _cache_algorithm_root=lambda: "s3://bucket/cache/parent@1.2.3",
        dependency_pipelines={"child": child_pipeline},
    )

    executor._maybe_add_partition_cache_input_channel()

    assert executor.training_job_definition["InputDataConfig"] == [
        _partition_cache_channel(
            f"{PARTITION_CACHE_CHANNEL_PREFIX}0",
            "s3://bucket/cache/child@1.2.3/partitions/encode/",
        )
    ]


def test_sagemaker_adds_fastfile_partition_cache_channels_for_multiple_roots() -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import PARTITION_CACHE_CHANNEL_PREFIX, SagemakerTrainingExecutor

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.training_job_definition = {"InputDataConfig": []}
    executor._s3_client = MagicMock()
    executor._s3_client.list_objects_v2.return_value = {"KeyCount": 1}
    child_a = SimpleNamespace(
        _uses_prebuilt_parameters=lambda: False,
        _uses_encode_partition_cache=lambda: True,
        _cache_refresh_enabled=lambda: False,
        _cache_algorithm_root=lambda: "s3://bucket/cache/child-a@1.2.3",
        dependency_pipelines={},
    )
    child_b = SimpleNamespace(
        _uses_prebuilt_parameters=lambda: False,
        _uses_encode_partition_cache=lambda: True,
        _cache_refresh_enabled=lambda: False,
        _cache_algorithm_root=lambda: "s3://bucket/cache/child-b@1.2.3",
        dependency_pipelines={},
    )
    executor.algorithm_pipeline = SimpleNamespace(
        _uses_prebuilt_parameters=lambda: False,
        _uses_encode_partition_cache=lambda: False,
        _cache_refresh_enabled=lambda: False,
        _cache_algorithm_root=lambda: None,
        dependency_pipelines={"child-a": child_a, "child-b": child_b},
    )

    executor._maybe_add_partition_cache_input_channel()

    assert executor.training_job_definition["InputDataConfig"] == [
        _partition_cache_channel(
            f"{PARTITION_CACHE_CHANNEL_PREFIX}0",
            "s3://bucket/cache/child-a@1.2.3/partitions/encode/",
        ),
        _partition_cache_channel(
            f"{PARTITION_CACHE_CHANNEL_PREFIX}1",
            "s3://bucket/cache/child-b@1.2.3/partitions/encode/",
        ),
    ]
    assert executor._partition_cache_channel_names_by_root == {
        "s3://bucket/cache/child-a@1.2.3": f"{PARTITION_CACHE_CHANNEL_PREFIX}0",
        "s3://bucket/cache/child-b@1.2.3": f"{PARTITION_CACHE_CHANNEL_PREFIX}1",
    }


def test_sagemaker_fails_when_partition_cache_channel_already_exists() -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import PARTITION_CACHE_CHANNEL_PREFIX, SagemakerTrainingExecutor

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.training_job_definition = {
        "InputDataConfig": [
            _partition_cache_channel(
                f"{PARTITION_CACHE_CHANNEL_PREFIX}existing",
                "s3://bucket/other/",
            )
        ]
    }
    executor._s3_client = MagicMock()
    executor.algorithm_pipeline = SimpleNamespace(
        _uses_prebuilt_parameters=lambda: False,
        _uses_encode_partition_cache=lambda: True,
        _cache_refresh_enabled=lambda: False,
        _cache_algorithm_root=lambda: "s3://bucket/cache/algo@1.2.3",
        dependency_pipelines={},
    )

    with pytest.raises(ValueError, match="already contains Hotvect partition cache channel"):
        executor._maybe_add_partition_cache_input_channel()


def test_sagemaker_skips_partition_cache_channel_when_cache_is_empty() -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import SagemakerTrainingExecutor

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.training_job_definition = {"InputDataConfig": []}
    executor._s3_client = MagicMock()
    executor._s3_client.list_objects_v2.return_value = {"KeyCount": 0}
    executor.algorithm_pipeline = SimpleNamespace(
        _uses_prebuilt_parameters=lambda: False,
        _uses_encode_partition_cache=lambda: True,
        _cache_refresh_enabled=lambda: False,
        _cache_algorithm_root=lambda: "s3://bucket/cache/algo@1.2.3",
        dependency_pipelines={},
    )

    executor._maybe_add_partition_cache_input_channel()

    assert executor.training_job_definition["InputDataConfig"] == []


def test_sagemaker_skips_partition_cache_channel_when_cache_refresh_is_enabled() -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import SagemakerTrainingExecutor

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.training_job_definition = {"InputDataConfig": []}
    executor._s3_client = MagicMock()
    executor.algorithm_pipeline = SimpleNamespace(
        _uses_prebuilt_parameters=lambda: False,
        _uses_encode_partition_cache=lambda: True,
        _cache_refresh_enabled=lambda: True,
        _cache_algorithm_root=lambda: "s3://bucket/cache/algo@1.2.3",
        dependency_pipelines={},
    )

    executor._maybe_add_partition_cache_input_channel()

    assert executor.training_job_definition["InputDataConfig"] == []
    executor._s3_client.list_objects_v2.assert_not_called()


def test_sagemaker_validates_cache_refresh_before_creating_aws_clients(monkeypatch) -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import SagemakerTrainingExecutor

    child_pipeline = SimpleNamespace(
        _cache_refresh_enabled=MagicMock(side_effect=ValueError("cache_refresh requires effective cache_base_dir.")),
        dependency_pipelines={},
    )
    pipeline = SimpleNamespace(
        _cache_refresh_enabled=MagicMock(return_value=False),
        dependency_pipelines={"child-algo": child_pipeline},
    )

    def fail_if_called():
        raise AssertionError("SageMaker executor should validate cache_refresh before opening AWS clients")

    monkeypatch.setattr("hotvect.sagemaker.execution.boto3.Session", fail_if_called)

    with pytest.raises(ValueError, match="cache_refresh requires effective cache_base_dir"):
        SagemakerTrainingExecutor(
            algorithm_pipeline=pipeline,
            training_job_definition={},
        )

    pipeline._cache_refresh_enabled.assert_called_once_with()
    child_pipeline._cache_refresh_enabled.assert_called_once_with()


def test_sagemaker_fails_partition_cache_channel_for_local_cache_root() -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import SagemakerTrainingExecutor

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.training_job_definition = {"InputDataConfig": []}
    executor._s3_client = MagicMock()
    executor.algorithm_pipeline = SimpleNamespace(
        _uses_prebuilt_parameters=lambda: False,
        _uses_encode_partition_cache=lambda: True,
        _cache_refresh_enabled=lambda: False,
        _cache_algorithm_root=lambda: "/tmp/hotvect-cache/algo@1.2.3",
        dependency_pipelines={},
    )

    with pytest.raises(ValueError, match="requires an s3:// cache_base_dir"):
        executor._maybe_add_partition_cache_input_channel()

    executor._s3_client.list_objects_v2.assert_not_called()


def test_sagemaker_predict_requires_s3_prediction_output_uri() -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import SagemakerTrainingExecutor

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.algorithm_pipeline = SimpleNamespace(
        run_target="predict",
        algorithm_name="demo-algo",
        prediction_output_uri=lambda: "/tmp/predictions",
    )

    with pytest.raises(ValueError, match="must be an s3:// URI"):
        executor._fail_if_prediction_output_uri_is_not_s3_for_sagemaker()


def test_sagemaker_predict_accepts_s3_prediction_output_uri() -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import SagemakerTrainingExecutor

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.algorithm_pipeline = SimpleNamespace(
        run_target="predict",
        algorithm_name="demo-algo",
        prediction_output_uri=lambda: "s3://bucket/predictions/dt=2000-01-01/",
    )

    executor._fail_if_prediction_output_uri_is_not_s3_for_sagemaker()


def test_sagemaker_skips_predict_parameters_zip_hyperparameter_for_encode_cache_target() -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import PREDICT_PARAMETERS_ZIP_HYPERPARAMETER, SagemakerTrainingExecutor

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.training_job_definition = {
        "HyperParameters": {},
        "TrainingJobName": "demo-job",
        "OutputDataConfig": {"S3OutputPath": "s3://bucket/output"},
    }
    executor.algorithm_pipeline = SimpleNamespace(
        run_target="encode-cache",
        algorithm_pipeline_context=SimpleNamespace(training_execution=None),
        predict_parameter_file_path=lambda: "/tmp/unused.parameters.zip",
        hyperparameter_slug=lambda: "demo-slug",
    )

    executor._add_s3_uri_predict_parameters_zip()

    assert PREDICT_PARAMETERS_ZIP_HYPERPARAMETER not in executor.hyperparameters


def test_sagemaker_adds_predict_parameters_zip_hyperparameter_for_publishable_target(tmp_path) -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import PREDICT_PARAMETERS_ZIP_HYPERPARAMETER, SagemakerTrainingExecutor

    zip_path = tmp_path / "predict-parameters.zip"

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.training_job_definition = {
        "HyperParameters": {},
        "TrainingJobName": "demo-job",
        "OutputDataConfig": {"S3OutputPath": "s3://bucket/output"},
    }
    executor.algorithm_pipeline = SimpleNamespace(
        run_target="evaluate",
        predict_parameter_file_path=lambda: str(zip_path),
        algorithm_pipeline_context=SimpleNamespace(training_execution=None),
        hyperparameter_slug=lambda: "demo-slug",
    )

    executor._add_s3_uri_predict_parameters_zip()

    assert executor.hyperparameters[PREDICT_PARAMETERS_ZIP_HYPERPARAMETER] == (
        "s3://bucket/output/demo-job/demo-slug/predict-parameters.zip"
    )


def test_sagemaker_rebuilder_fails_when_advertised_predict_parameters_zip_is_missing(tmp_path) -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import PREDICT_PARAMETERS_ZIP_HYPERPARAMETER, SagemakerAlgorithmPipelineRebuilder

    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(
        hyperparameters={PREDICT_PARAMETERS_ZIP_HYPERPARAMETER: "s3://bucket/output/predict-parameters.zip"}
    )
    rebuilder.algorithm_pipeline = SimpleNamespace(
        materialize_predict_parameter_package=lambda: str(tmp_path / "missing.parameters.zip")
    )
    rebuilder._s3_client = object()

    with pytest.raises(FileNotFoundError, match="advertised for upload"):
        rebuilder._maybe_upload_predict_parameters_zip()


def test_sagemaker_rebuilder_uploads_predict_parameters_zip_fail_fast(monkeypatch, tmp_path) -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import PREDICT_PARAMETERS_ZIP_HYPERPARAMETER, SagemakerAlgorithmPipelineRebuilder

    local_zip = tmp_path / "predict-parameters.zip"
    local_zip.write_text("zip-bytes", encoding="utf-8")
    uploaded = {}

    def _fake_upload(local_file_path, s3_target_uri, s3_client, *, fail_fast=False):
        uploaded["local_file_path"] = local_file_path
        uploaded["s3_target_uri"] = s3_target_uri
        uploaded["s3_client"] = s3_client
        uploaded["fail_fast"] = fail_fast

    monkeypatch.setattr("hotvect.sagemaker.execution._upload_file_to_s3", _fake_upload)

    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(
        hyperparameters={PREDICT_PARAMETERS_ZIP_HYPERPARAMETER: "s3://bucket/output/predict-parameters.zip"}
    )
    materialize_parameter_package = MagicMock(return_value=str(local_zip))
    rebuilder.algorithm_pipeline = SimpleNamespace(materialize_predict_parameter_package=materialize_parameter_package)
    rebuilder._s3_client = object()

    rebuilder._maybe_upload_predict_parameters_zip()

    materialize_parameter_package.assert_called_once_with()

    assert uploaded == {
        "local_file_path": str(local_zip),
        "s3_target_uri": "s3://bucket/output/predict-parameters.zip",
        "s3_client": rebuilder._s3_client,
        "fail_fast": True,
    }


def test_sagemaker_rebuilder_passes_materialized_algorithm_definition_dict(monkeypatch) -> None:
    from hotvect.sagemaker import execution as sagemaker_module
    from hotvect.sagemaker.execution import ALGO_PIPELINE_S3_URI_HYPERPARAMETER, SagemakerAlgorithmPipelineRebuilder

    full_definition = {
        "algorithm_name": "demo-algo",
        "algorithm_version": "1.2.3",
        "dependencies": [],
    }
    seen = {}

    class DummyAlgorithmPipeline:
        def __init__(
            self,
            *,
            algorithm_pipeline_context,
            algorithm_definition,
            training_cutoff_time,
            evaluation_func,
            hyperparameter_version,
            parameter_version,
            execute_performance_test,
            encode_test_data,
            execute_audit,
            run_target,
            data_environment,
            ran_at,
            encode_partition_dates_by_algorithm,
        ) -> None:
            seen["algorithm_pipeline_context"] = algorithm_pipeline_context
            seen["algorithm_definition"] = algorithm_definition
            seen["training_cutoff_time"] = training_cutoff_time
            seen["evaluation_func"] = evaluation_func
            seen["hyperparameter_version"] = hyperparameter_version
            seen["parameter_version"] = parameter_version
            seen["execute_performance_test"] = execute_performance_test
            seen["encode_test_data"] = encode_test_data
            seen["execute_audit"] = execute_audit
            seen["run_target"] = run_target
            seen["data_environment"] = data_environment
            seen["ran_at"] = ran_at
            seen["encode_partition_dates_by_algorithm"] = encode_partition_dates_by_algorithm

    monkeypatch.setattr("hotvect.sagemaker.execution.AlgorithmPipeline", DummyAlgorithmPipeline)

    params_payload = {
        "training_cutoff_time": "2000-04-01T00:00:00Z",
        "parameter_version": "pv1",
        "execute_performance_test": False,
        "encode_test_data": True,
        "execute_audit": True,
        "run_target": "encode-cache",
        "data_environment": "production",
        "ran_at": "2000-04-01T08:15:00+00:00",
        "encode_partition_dates_by_algorithm": {
            "parent-algo": ["2000-03-25"],
            "child-algo": ["2000-03-25", "2000-03-24"],
        },
    }
    monkeypatch.setattr(
        sagemaker_module,
        "download_json_from_s3",
        lambda *_args: {"params": params_payload, "context": {}},
    )
    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(
        hyperparameters={
            "s3_uri_algorithm_jar": "s3://bucket/demo-algo.jar",
            ALGO_PIPELINE_S3_URI_HYPERPARAMETER: "s3://bucket/output/pipeline.json",
        }
    )
    rebuilder._s3_client = object()
    rebuilder._download_algorithm_jar = lambda *_args, **_kwargs: None
    rebuilder._get_algorithm_definition = lambda *_args, **_kwargs: full_definition
    rebuilder._rebuild_algorithm_pipeline_context = lambda *_args, **_kwargs: "context"

    with pytest.warns(FutureWarning, match="s3_uri_algorithm_jar"):
        rebuilder.rebuild_algorithm_pipeline()

    assert seen["algorithm_definition"] == full_definition
    assert isinstance(seen["algorithm_definition"], dict)
    assert seen["algorithm_pipeline_context"] == "context"
    assert seen["training_cutoff_time"] == datetime(2000, 4, 1, tzinfo=timezone.utc)
    assert seen["parameter_version"] == "pv1"
    assert seen["execute_performance_test"] is False
    assert seen["encode_test_data"] is True
    assert seen["execute_audit"] is True
    assert seen["run_target"] == "encode-cache"
    assert seen["data_environment"] == "production"
    assert seen["ran_at"] == "2000-04-01T08:15:00+00:00"
    assert seen["encode_partition_dates_by_algorithm"] == {
        "parent-algo": [date(2000, 3, 25)],
        "child-algo": [date(2000, 3, 25), date(2000, 3, 24)],
    }


def test_sagemaker_rebuilder_loads_pipeline_from_s3(monkeypatch) -> None:
    from hotvect.sagemaker import execution as sagemaker_module
    from hotvect.sagemaker.execution import ALGO_PIPELINE_S3_URI_HYPERPARAMETER, SagemakerAlgorithmPipelineRebuilder

    full_definition = {"algorithm_name": "demo-algo", "algorithm_version": "1.2.3", "dependencies": []}
    seen = {}

    class DummyAlgorithmPipeline:
        def __init__(
            self,
            *,
            algorithm_pipeline_context,
            algorithm_definition,
            training_cutoff_time,
            evaluation_func,
            hyperparameter_version,
            parameter_version,
            execute_performance_test,
            encode_test_data,
            execute_audit,
            run_target,
            data_environment,
            ran_at,
            encode_partition_dates_by_algorithm,
        ) -> None:
            seen["algorithm_pipeline_context"] = algorithm_pipeline_context
            seen["algorithm_definition"] = algorithm_definition
            seen["training_cutoff_time"] = training_cutoff_time
            seen["evaluation_func"] = evaluation_func
            seen["hyperparameter_version"] = hyperparameter_version
            seen["parameter_version"] = parameter_version
            seen["execute_performance_test"] = execute_performance_test
            seen["encode_test_data"] = encode_test_data
            seen["execute_audit"] = execute_audit
            seen["run_target"] = run_target
            seen["data_environment"] = data_environment
            seen["ran_at"] = ran_at
            seen["encode_partition_dates_by_algorithm"] = encode_partition_dates_by_algorithm

    monkeypatch.setattr("hotvect.sagemaker.execution.AlgorithmPipeline", DummyAlgorithmPipeline)

    download_calls = []
    pipeline_payload = {
        "params": {
            "training_cutoff_time": "2000-04-01T00:00:00Z",
            "parameter_version": "pv1",
            "execute_performance_test": False,
            "encode_test_data": True,
            "execute_audit": True,
            "run_target": "encode-cache",
            "data_environment": "production",
            "ran_at": "2000-04-01T08:15:00+00:00",
            "encode_partition_dates_by_algorithm": {
                "parent-algo": ["2000-03-25"],
                "child-algo": ["2000-03-25", "2000-03-24"],
            },
        },
    }
    monkeypatch.setattr(
        sagemaker_module,
        "download_json_from_s3",
        lambda uri, s3_client: download_calls.append(uri) or pipeline_payload,
    )

    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(
        hyperparameters={
            "s3_uri_algorithm_jar": "s3://bucket/demo-algo.jar",
            ALGO_PIPELINE_S3_URI_HYPERPARAMETER: "s3://bucket/output/bt-demo/algo/metadata/pipeline.json",
        }
    )
    rebuilder._s3_client = object()
    rebuilder._download_algorithm_jar = lambda *_args, **_kwargs: None
    rebuilder._get_algorithm_definition = lambda *_args, **_kwargs: full_definition
    seen_context_payload = []
    rebuilder._rebuild_algorithm_pipeline_context = (
        lambda _jar, context_payload: seen_context_payload.append(context_payload) or "context"
    )

    rebuilder.rebuild_algorithm_pipeline()

    assert download_calls == ["s3://bucket/output/bt-demo/algo/metadata/pipeline.json"]
    assert seen_context_payload == [{}]
    assert seen["algorithm_definition"] == full_definition
    assert seen["algorithm_pipeline_context"] == "context"
    assert seen["training_cutoff_time"] == datetime(2000, 4, 1, tzinfo=timezone.utc)
    assert seen["parameter_version"] == "pv1"
    assert seen["execute_performance_test"] is False
    assert seen["encode_test_data"] is True
    assert seen["execute_audit"] is True
    assert seen["run_target"] == "encode-cache"
    assert seen["data_environment"] == "production"
    assert seen["ran_at"] == "2000-04-01T08:15:00+00:00"
    assert seen["encode_partition_dates_by_algorithm"] == {
        "parent-algo": [date(2000, 3, 25)],
        "child-algo": [date(2000, 3, 25), date(2000, 3, 24)],
    }


def test_sagemaker_rebuilder_requires_pipeline_s3_uri() -> None:
    from hotvect.sagemaker.execution import ALGO_PIPELINE_S3_URI_HYPERPARAMETER, SagemakerAlgorithmPipelineRebuilder

    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(hyperparameters={})

    with pytest.raises(KeyError, match=ALGO_PIPELINE_S3_URI_HYPERPARAMETER):
        rebuilder._load_algorithm_pipeline_hyperparameter()


@pytest.mark.parametrize(
    ("payload", "error"),
    [
        ({}, "to contain params"),
        ({"context": {}}, "to contain params"),
        ({"params": {}, "context": {}, "schema_version": 1}, "to contain params"),
        ({"params": []}, r"_pipeline_s3_uri\.params"),
        ({"params": {}, "context": []}, r"_pipeline_s3_uri\.context"),
        ({"params": {}, "outcome_evaluation": []}, r"_pipeline_s3_uri\.outcome_evaluation"),
        ({"params": {}, "scheduler_target": []}, "to contain params"),
    ],
)
def test_sagemaker_rebuilder_rejects_invalid_pipeline_payload(monkeypatch, payload, error) -> None:
    from hotvect.sagemaker import execution as sagemaker_module
    from hotvect.sagemaker.execution import ALGO_PIPELINE_S3_URI_HYPERPARAMETER, SagemakerAlgorithmPipelineRebuilder

    monkeypatch.setattr(sagemaker_module, "download_json_from_s3", lambda *_args: payload)
    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(
        hyperparameters={ALGO_PIPELINE_S3_URI_HYPERPARAMETER: "s3://bucket/metadata/pipeline.json"}
    )
    rebuilder._s3_client = object()

    with pytest.raises(ValueError, match=error):
        rebuilder._load_algorithm_pipeline_hyperparameter()


def test_sagemaker_rebuilder_requires_complete_pipeline_params() -> None:
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder

    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(hyperparameters={"s3_uri_algorithm_jar": "s3://bucket/algo.jar"})
    rebuilder._download_algorithm_jar = lambda *_args: None
    rebuilder._get_algorithm_definition = lambda *_args: {
        "algorithm_name": "demo-algo",
        "algorithm_version": "1.0.0",
    }
    rebuilder._load_algorithm_pipeline_hyperparameter = lambda: {
        "params": {
            "training_cutoff_time": "2000-04-01T00:00:00Z",
            "parameter_version": "pv1",
        },
        "context": {},
    }
    rebuilder._rebuild_algorithm_pipeline_context = lambda *_args: "context"

    with pytest.raises(KeyError, match="execute_performance_test"):
        rebuilder.rebuild_algorithm_pipeline()


def test_sagemaker_rebuilder_defaults_omitted_pipeline_context(monkeypatch, tmp_path) -> None:
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder

    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(input_dir=str(tmp_path / "input"))
    monkeypatch.setattr(rebuilder, "_get_metadata_dir", lambda: str(tmp_path / "meta-root"))
    monkeypatch.setattr(rebuilder, "_get_output_dir", lambda: str(tmp_path / "out-root"))

    context = rebuilder._rebuild_algorithm_pipeline_context(tmp_path / "algo.jar", {})

    assert context.jvm_options == ["-XX:MaxRAMPercentage=80"]
    assert context.max_threads is None
    assert context.queue_length is None
    assert context.read_queue_length is None
    assert context.write_queue_length is None
    assert context.batch_size is None
    assert context.benchmark_contract is None
    assert context.partition_cache_base_paths is None
    assert context.algorithm_source is None


def test_sagemaker_domain_jars_with_same_filename_remain_separate(monkeypatch, tmp_path):
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder

    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(input_dir=str(tmp_path / "input"))
    monkeypatch.setattr(rebuilder, "_get_metadata_dir", lambda: str(tmp_path / "metadata"))
    monkeypatch.setattr(rebuilder, "_get_output_dir", lambda: str(tmp_path / "output"))
    monkeypatch.setattr(rebuilder, "_download_algorithm_jar", lambda path, uri: Path(path).write_bytes(uri.encode()))
    uris = ["s3://test/first/domain-1.0.0.jar", "s3://test/second/domain-1.0.0.jar"]

    context = rebuilder._rebuild_algorithm_pipeline_context(
        tmp_path / "algorithm.jar", {"domain_model_jar_s3_uris": uris}
    )

    assert len(set(context.additional_jar_files)) == 2
    assert [path.read_bytes() for path in context.additional_jar_files] == [uri.encode() for uri in uris]


@pytest.mark.parametrize(
    ("jvm_options", "expected"),
    [
        ([], ["-XX:MaxRAMPercentage=80"]),
        (["-Dfoo=bar"], ["-Dfoo=bar", "-XX:MaxRAMPercentage=80"]),
    ],
)
def test_sagemaker_rebuilder_normalizes_jvm_options_to_include_default_heap_cap(
    monkeypatch, tmp_path, jvm_options, expected
) -> None:
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder

    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(
        input_dir=str(tmp_path / "input"),
        job_name="train-job",
    )
    monkeypatch.setattr(rebuilder, "_get_metadata_dir", lambda: str(tmp_path / "meta-root"))
    monkeypatch.setattr(rebuilder, "_get_output_dir", lambda: str(tmp_path / "out-root"))

    context = rebuilder._rebuild_algorithm_pipeline_context(
        tmp_path / "algo.jar",
        {"jvm_options": jvm_options},
    )

    assert context.jvm_options == expected


def test_sagemaker_rebuilder_maps_partition_cache_channels_to_mount_paths(monkeypatch, tmp_path) -> None:
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder

    data_dir = tmp_path / "input" / "data"
    channel_dir = data_dir / "hotvect_partition_cache_0"
    channel_dir.mkdir(parents=True)

    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(
        input_dir=str(tmp_path / "input"),
        job_name="train-job",
    )
    monkeypatch.setattr(rebuilder, "_get_metadata_dir", lambda: str(tmp_path / "meta-root"))
    monkeypatch.setattr(rebuilder, "_get_output_dir", lambda: str(tmp_path / "out-root"))

    context = rebuilder._rebuild_algorithm_pipeline_context(
        tmp_path / "algo.jar",
        {
            "partition_cache_channels": {"s3://bucket/cache/algo@1.2.3": "hotvect_partition_cache_0"},
        },
    )

    assert context.partition_cache_base_paths == {"s3://bucket/cache/algo@1.2.3": channel_dir}


def _publication_rebuilder(hyperparameters: dict, run_target: str):
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder

    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(hyperparameters=hyperparameters)
    rebuilder.algorithm_pipeline = SimpleNamespace(
        run_target=run_target,
        algorithm_pipeline_context=SimpleNamespace(training_execution=None),
    )
    return rebuilder


@pytest.mark.parametrize("publication_hyperparameter", ["s3_uri_predict_parameters_zip", "should_update_ems_parameter"])
def test_encode_cache_target_rejects_predict_parameter_publication(publication_hyperparameter: str) -> None:
    _ensure_offline_util_jar_present()

    rebuilder = _publication_rebuilder({publication_hyperparameter: "s3://bucket/out.zip"}, "encode-cache")

    with pytest.raises(ValueError, match="not supported with run target 'encode-cache'"):
        rebuilder._check_parameter_publication_is_supported()


@pytest.mark.parametrize(
    "hyperparameters,run_target",
    [
        ({}, "encode-cache"),
        ({"s3_uri_predict_parameters_zip": "s3://bucket/out.zip"}, "evaluate"),
        ({"should_update_ems_parameter": True}, "evaluate"),
    ],
)
def test_parameter_publication_check_allows_supported_combinations(hyperparameters: dict, run_target: str) -> None:
    _ensure_offline_util_jar_present()

    _publication_rebuilder(hyperparameters, run_target)._check_parameter_publication_is_supported()


@pytest.mark.parametrize(
    "hyperparameters,expected",
    [
        ({}, None),
        ({"s3_uri_predict_parameters_zip": "s3://bucket/out.zip"}, True),
        ({"should_update_ems_parameter": True}, True),
    ],
)
@pytest.mark.parametrize("run_target", ["parameters", "evaluate"])
def test_run_all_materializes_package_only_when_publishing(
    hyperparameters: dict, expected: bool | None, run_target: str
) -> None:
    _ensure_offline_util_jar_present()
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder

    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(hyperparameters=hyperparameters, log_level=20)
    run_all = MagicMock(return_value={"evaluate": {"ok": True}})
    pipeline = SimpleNamespace(
        run_target=run_target,
        run_all=run_all,
        algorithm_pipeline_context=SimpleNamespace(training_execution=None),
    )

    rebuilder._check_mandatory_parameters = MagicMock()
    rebuilder.rebuild_algorithm_pipeline = MagicMock(return_value=pipeline)
    rebuilder._add_sagemaker_metadata_to_result_file = MagicMock()
    rebuilder._upload_metadata_to_s3 = MagicMock()
    rebuilder._maybe_upload_predict_parameters_zip = MagicMock()
    rebuilder._save_result_file_to_s3 = MagicMock()
    rebuilder._write_failure_reason_and_exit = MagicMock(side_effect=AssertionError("run must not fail"))

    rebuilder.rebuild_pipeline_and_run()

    run_all.assert_called_once_with(clean=False, materialize_parameter_package=expected)
    # The package must exist before the metadata directory is shipped, so the published
    # parameter metadata names the package rather than recording null.
    rebuilder._write_failure_reason_and_exit.assert_not_called()


@pytest.mark.parametrize("legacy_field", ["s3_uri_algorithm_jar", "s3_uri_algorithm_definition"])
def test_training_rejects_conflicting_source_contracts(legacy_field):
    from hotvect.offline.source_manifest import OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder

    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(
        hyperparameters={
            "s3_uri_result_file": "s3://bucket/result.json",
            "_pipeline_s3_uri": "s3://bucket/pipeline.json",
            OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER: "s3://bucket/manifest.json",
            legacy_field: "s3://bucket/old-artifact",
        }
    )
    with pytest.raises(ValueError, match="do not combine"):
        rebuilder._check_mandatory_parameters()


def test_training_accepts_manifest_without_legacy_root_fields():
    from hotvect.offline.source_manifest import OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder

    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(
        hyperparameters={
            "s3_uri_result_file": "s3://bucket/result.json",
            "_pipeline_s3_uri": "s3://bucket/pipeline.json",
            OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER: "s3://bucket/manifest.json",
        }
    )
    rebuilder._check_mandatory_parameters()
