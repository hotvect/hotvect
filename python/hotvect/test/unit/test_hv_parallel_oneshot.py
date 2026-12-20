import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from hotvect.cli import offline as cli_offline
from hotvect.cli import sagemaker as cli_sagemaker
from hotvect.offline.source_manifest import StagedLegacyOneShotSource, StagedOfflineAlgorithmSource
from hotvect.offline.task import DirectAlgorithmSource


def _base_args():
    return SimpleNamespace(
        algorithm_jar="algo.jar",
        algorithm_name="demo-algo",
        algorithm_override=None,
        metadata_path="meta",
        source_path=None,
        dest_path="s3://bucket/out/",
        parameter_path=None,
        dest_schema_path=None,
        samples=None,
        max_threads=None,
        sagemaker=True,
        sagemaker_job_prefix="ml-exp-test",
        sagemaker_config=None,
        role_arn="arn:aws:iam::123456789012:role/TestRole",
        assume_role_arn=None,
        s3_output_base="s3://bucket/managed/",
        instance_type="ml.c7i.4xlarge",
        volume_gb=None,
        max_runtime_seconds=None,
        training_image="registry.example/hotvect:10.49.0",
        source_s3_uri="s3://bucket/source/",
        parameter_s3_uri="s3://bucket/params.zip",
        job_parallelism=4,
        verify=False,
        no_wait=False,
        compression="gzip",
        ordered=False,
        unordered=False,
        writer_num_shards=None,
        include_feature_store_responses=False,
        target_rps=None,
        target_throughput_fraction=None,
        workload_mode=None,
        log_features=False,
        verbose=False,
        parallel_preuploaded_offline_source=None,
        _jvm_args=[],
    )


def _algorithm_source(args) -> DirectAlgorithmSource:
    return DirectAlgorithmSource(Path(args.algorithm_jar), args.algorithm_name)


def test_add_or_keep_source_channel_keeps_matching_template_channel(monkeypatch):
    job_def = {
        "InputDataConfig": [
            {
                "ChannelName": "source",
                "DataSource": {"S3DataSource": {"S3DataType": "S3Prefix", "S3Uri": "s3://bucket/source"}},
                "InputMode": "FastFile",
            }
        ]
    }

    cli_sagemaker._add_or_keep_source_channel(job_def, source_s3_uri="s3://bucket/source/", channel_name="source")

    assert len(job_def["InputDataConfig"]) == 1
    assert job_def["InputDataConfig"][0]["DataSource"]["S3DataSource"]["S3Uri"] == "s3://bucket/source/"


def test_add_or_keep_source_channel_overwrites_mismatched_template_channel(monkeypatch):
    job_def = {
        "InputDataConfig": [
            {
                "ChannelName": "source",
                "DataSource": {"S3DataSource": {"S3DataType": "S3Prefix", "S3Uri": "s3://bucket/old-source/"}},
                "InputMode": "FastFile",
            }
        ]
    }

    cli_sagemaker._add_or_keep_source_channel(job_def, source_s3_uri="s3://bucket/new-source/", channel_name="source")

    assert len(job_def["InputDataConfig"]) == 1
    assert job_def["InputDataConfig"][0]["DataSource"]["S3DataSource"]["S3Uri"] == "s3://bucket/new-source/"


def test_predict_parallel_routes_to_parallel_runner(monkeypatch):
    called = {}

    def _fake_parallel_runner(**kwargs):
        called.update(kwargs)

    monkeypatch.setattr(cli_sagemaker, "_run_parallel_one_shot_sagemaker_job", _fake_parallel_runner)

    args = _base_args()
    cli_offline.PredictCommand().execute(args)

    assert called["task"] == "predict"
    assert called["command_name"] == "predict"
    assert called["args"] is args


def test_single_job_sagemaker_predict_allows_no_wait_and_submits(monkeypatch):
    called = {}

    def _fake_submit(**kwargs):
        called.update(kwargs)
        return {"training_job_name": "single-job"}

    monkeypatch.setattr(cli_sagemaker, "_submit_one_shot_sagemaker_job", _fake_submit)

    args = _base_args()
    args.job_parallelism = 1
    args.no_wait = True
    args.compression = "none"

    cli_offline.PredictCommand().execute(args)

    assert called["task"] == "predict"
    assert called["task_kind_short"] == "predict"
    assert called["args"] is args


def test_single_job_sagemaker_predict_allows_missing_parameter_uri(monkeypatch):
    called = {}

    def _fake_submit(**kwargs):
        called.update(kwargs)
        return {"training_job_name": "single-job"}

    monkeypatch.setattr(cli_sagemaker, "_submit_one_shot_sagemaker_job", _fake_submit)

    args = _base_args()
    args.job_parallelism = 1
    args.compression = "none"
    args.parameter_s3_uri = None

    cli_offline.PredictCommand().execute(args)

    assert called["task"] == "predict"
    assert called["task_kind_short"] == "predict"
    assert called["args"] is args


def test_single_job_sagemaker_no_wait_logs_behavior(monkeypatch, caplog):
    monkeypatch.setattr(
        cli_sagemaker,
        "_submit_one_shot_sagemaker_job",
        lambda **_kwargs: {"training_job_name": "single-job"},
    )

    args = _base_args()
    args.job_parallelism = 1
    args.no_wait = True
    args.compression = "none"

    with caplog.at_level(logging.INFO):
        cli_offline.PredictCommand().execute(args)

    assert "Single-job SageMaker one-shot runs already return after submission" in caplog.text


def test_single_job_sagemaker_perf_allows_no_wait_and_submits(monkeypatch):
    called = {}

    def _fake_submit(**kwargs):
        called.update(kwargs)
        return {"training_job_name": "perf-job"}

    monkeypatch.setattr(cli_sagemaker, "_submit_one_shot_sagemaker_job", _fake_submit)

    args = _base_args()
    args.job_parallelism = 1
    args.no_wait = True
    args.compression = "none"

    cli_offline.PerformanceTestCommand().execute(args)

    assert called["task"] == "performance-test"
    assert called["task_kind_short"] == "perf"
    assert called["args"] is args


def test_verify_routes_without_algorithm_metadata(monkeypatch):
    called = {}

    def _fake_verify(**kwargs):
        called.update(kwargs)

    monkeypatch.setattr(cli_sagemaker, "_verify_parallel_one_shot_sagemaker_job", _fake_verify)

    args = _base_args()
    args.verify = True
    args.job_parallelism = 1
    args.algorithm_jar = None
    args.algorithm_name = None
    args.parameter_s3_uri = None
    args.source_s3_uri = None

    cli_offline.PredictCommand().execute(args)

    assert called["command_name"] == "predict"
    assert called["args"] is args


def test_encode_rejects_compression(monkeypatch):
    args = _base_args()
    args.parameter_s3_uri = None

    with pytest.raises(ValueError, match="compression is not supported for encode"):
        cli_offline.EncodeCommand().execute(args)


def test_local_no_wait_is_rejected(monkeypatch):
    args = _base_args()
    args.sagemaker = False
    args.job_parallelism = 1
    args.no_wait = True

    with pytest.raises(ValueError, match="--no-wait is only supported with --sagemaker"):
        cli_offline.PredictCommand().execute(args)


def test_parallel_mode_allows_writer_num_shards(monkeypatch):
    called = {}

    def _fake_parallel_runner(**kwargs):
        called.update(kwargs)

    monkeypatch.setattr(cli_sagemaker, "_run_parallel_one_shot_sagemaker_job", _fake_parallel_runner)

    args = _base_args()
    args.writer_num_shards = 8

    cli_offline.PredictCommand().execute(args)

    assert called["task"] == "predict"
    assert called["args"].writer_num_shards == 8


def test_parallel_mode_allows_explicit_unordered(monkeypatch):
    called = {}

    def _fake_parallel_runner(**kwargs):
        called.update(kwargs)

    monkeypatch.setattr(cli_sagemaker, "_run_parallel_one_shot_sagemaker_job", _fake_parallel_runner)

    args = _base_args()
    args.unordered = True

    cli_offline.PredictCommand().execute(args)

    assert called["task"] == "predict"
    assert called["args"] is args


def test_parallel_runner_rejects_effective_predict_ordered_config(monkeypatch):
    args = _base_args()
    monkeypatch.setattr(
        cli_sagemaker,
        "build_one_shot_effective_algorithm_definition",
        lambda **_kwargs: {"hotvect_execution_parameters": {"predict": {"ordered": True}}},
    )

    with pytest.raises(ValueError, match=r"requires unordered output.*predict\.ordered=true"):
        cli_sagemaker._run_parallel_one_shot_sagemaker_job(
            task="predict",
            task_kind_short="pred",
            command_name="predict",
            args=args,
            algorithm_source=_algorithm_source(args),
        )


def test_parallel_runner_rejects_effective_encode_ordered_config(monkeypatch):
    args = _base_args()
    args.parameter_s3_uri = None
    monkeypatch.setattr(
        cli_sagemaker,
        "build_one_shot_effective_algorithm_definition",
        lambda **_kwargs: {"train_decoder_parameters": {"ordering": "ordered"}},
    )

    with pytest.raises(ValueError, match=r"requires unordered output.*train_decoder_parameters\.ordering='ordered'"):
        cli_sagemaker._run_parallel_one_shot_sagemaker_job(
            task="encode",
            task_kind_short="encode",
            command_name="encode",
            args=args,
            algorithm_source=_algorithm_source(args),
        )


def test_parallel_runner_allows_effective_encode_writer_num_shards(monkeypatch):
    args = _base_args()
    args.parameter_s3_uri = None

    cli_sagemaker._validate_parallel_one_shot_output_contract(
        task="encode",
        args=args,
        effective_algorithm_definition={"transformer_parameters": {"writer_num_shards": 16}},
    )


def test_submit_parallel_one_shot_sets_public_output_hyperparameters(monkeypatch, tmp_path: Path):
    captured = {}

    class FakeAlgorithmPipelineContext:
        def __init__(self, **_kwargs):
            pass

    class FakeAlgorithmPipeline:
        def __init__(self, **_kwargs):
            self.algorithm_definition = {"hyperparameter_version": "hp-1"}
            self.parameter_version = "oneshot"
            self.training_cutoff_time = datetime(2000, 4, 5, tzinfo=timezone.utc)

        def hyperparameter_slug(self):
            return "hp-slug"

    class FakeExecutor:
        def __init__(self, training_job_definition, output_slug, role_arn_to_assume):
            captured["job_def"] = training_job_definition
            captured["output_slug"] = output_slug
            captured["role_arn_to_assume"] = role_arn_to_assume
            self.hyperparameters = training_job_definition["HyperParameters"]
            self.training_job_name = training_job_definition["TrainingJobName"]
            self.hyperparameters.setdefault("s3_uri_result_file", "s3://bucket/output/result.json")
            self.hyperparameters.setdefault("s3_uri_metadata", "s3://bucket/output/meta/")
            self.sagemaker_output_s3_path = "s3://bucket/output/parallel-job"
            self.s3_client = object()

        def run(self):
            return {"TrainingJobArn": "arn:aws:sagemaker:job/demo"}

        def build_submission_manifest(self, submission_response):
            return {
                "training_job_name": self.training_job_name,
                "training_job_arn": submission_response["TrainingJobArn"],
                "s3_uri_result_file": self.hyperparameters["s3_uri_result_file"],
                "s3_uri_metadata": self.hyperparameters["s3_uri_metadata"],
            }

    monkeypatch.setitem(
        sys.modules,
        "hotvect.pyhotvect",
        SimpleNamespace(
            AlgorithmPipeline=FakeAlgorithmPipeline,
            AlgorithmPipelineContext=FakeAlgorithmPipelineContext,
        ),
    )
    monkeypatch.setitem(sys.modules, "hotvect.evaluation.evaluation", SimpleNamespace(standard_evaluation=object()))
    monkeypatch.setitem(
        sys.modules, "hotvect.sagemaker.execution", SimpleNamespace(OneShotSagemakerExecutor=FakeExecutor)
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "stage_offline_algorithm_source",
        lambda *_args, **kwargs: StagedOfflineAlgorithmSource(
            manifest_s3_uri="s3://bucket/shared/offline-source/manifest.json",
            parameter_s3_uri=kwargs["parameter_s3_uri"],
        ),
    )
    monkeypatch.setattr(cli_sagemaker, "resolve_template_path", lambda *_args, **_kwargs: SimpleNamespace(path=None))
    monkeypatch.setattr(cli_sagemaker, "resolve_training_image", lambda **_kwargs: "registry.example/hotvect:10.49.0")
    monkeypatch.setattr(cli_sagemaker, "build_one_shot_training_job_name", lambda **_kwargs: "parallel-job")
    monkeypatch.setattr(
        cli_sagemaker,
        "build_one_shot_effective_algorithm_definition",
        lambda *_args, **_kwargs: {
            "algorithm_name": "demo-algo",
            "algorithm_version": "1.0.0",
            "hyperparameter_version": "hp-1",
        },
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "build_training_job_definition",
        lambda **_kwargs: {
            "TrainingJobName": "parallel-job",
            "OutputDataConfig": {"S3OutputPath": "s3://bucket/output"},
            "HyperParameters": {},
            "InputDataConfig": [],
        },
    )

    args = _base_args()
    args.algorithm_jar = tmp_path / "algo.jar"
    args.parallel_task_output_s3_uri = "s3://bucket/final/"
    args.parallel_worker_count = 8
    args.parallel_worker_index = 3
    args.unordered = True
    args.writer_num_shards = 5

    submission = cli_sagemaker._submit_one_shot_sagemaker_job(
        task="predict",
        task_kind_short="preds03",
        args=args,
        algorithm_source=_algorithm_source(args),
    )

    hp = captured["job_def"]["HyperParameters"]
    assert json.loads(hp["hotvect_task_output"]) == {
        "compression": "gzip",
        "s3_uri": "s3://bucket/final/",
    }
    assert json.loads(hp["hotvect_parallel_execution"]) == {
        "worker_count": 8,
        "worker_index": 3,
    }
    assert hp["hotvect_unordered"] == "true"
    assert "hotvect_ordered" not in hp
    assert hp["hotvect_writer_num_shards"] == "5"
    assert submission["training_job_name"] == "parallel-job"
    assert submission["task_output_s3_uri"] == "s3://bucket/final/"


def test_submit_single_job_encode_defaults_to_ordered_hyperparameter(monkeypatch, tmp_path: Path):
    captured = {}

    class FakeAlgorithmPipelineContext:
        def __init__(self, **_kwargs):
            pass

    class FakeAlgorithmPipeline:
        def __init__(self, **_kwargs):
            self.algorithm_definition = {"hyperparameter_version": "hp-1"}
            self.parameter_version = "oneshot"
            self.training_cutoff_time = datetime(2000, 4, 5, tzinfo=timezone.utc)

        def hyperparameter_slug(self):
            return "hp-slug"

    class FakeExecutor:
        def __init__(self, training_job_definition, output_slug, role_arn_to_assume):
            del output_slug, role_arn_to_assume
            captured["job_def"] = training_job_definition
            self.hyperparameters = training_job_definition["HyperParameters"]
            self.training_job_name = training_job_definition["TrainingJobName"]
            self.hyperparameters.setdefault("s3_uri_result_file", "s3://bucket/output/result.json")
            self.hyperparameters.setdefault("s3_uri_metadata", "s3://bucket/output/meta/")
            self.sagemaker_output_s3_path = "s3://bucket/output/encode-job"
            self.s3_client = object()

        def run(self):
            return {"TrainingJobArn": "arn:aws:sagemaker:job/demo"}

        def build_submission_manifest(self, submission_response):
            return {
                "training_job_name": self.training_job_name,
                "training_job_arn": submission_response["TrainingJobArn"],
            }

    monkeypatch.setitem(
        sys.modules,
        "hotvect.pyhotvect",
        SimpleNamespace(
            AlgorithmPipeline=FakeAlgorithmPipeline,
            AlgorithmPipelineContext=FakeAlgorithmPipelineContext,
        ),
    )
    monkeypatch.setitem(sys.modules, "hotvect.evaluation.evaluation", SimpleNamespace(standard_evaluation=object()))
    monkeypatch.setitem(
        sys.modules, "hotvect.sagemaker.execution", SimpleNamespace(OneShotSagemakerExecutor=FakeExecutor)
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "stage_offline_algorithm_source",
        lambda *_args, **kwargs: StagedOfflineAlgorithmSource(
            manifest_s3_uri="s3://bucket/shared/offline-source/manifest.json",
            parameter_s3_uri=kwargs["parameter_s3_uri"],
        ),
    )
    monkeypatch.setattr(cli_sagemaker, "resolve_template_path", lambda *_args, **_kwargs: SimpleNamespace(path=None))
    monkeypatch.setattr(cli_sagemaker, "resolve_training_image", lambda **_kwargs: "registry.example/hotvect:10.49.0")
    monkeypatch.setattr(cli_sagemaker, "build_one_shot_training_job_name", lambda **_kwargs: "encode-job")
    monkeypatch.setattr(
        cli_sagemaker,
        "build_one_shot_effective_algorithm_definition",
        lambda *_args, **_kwargs: {
            "algorithm_name": "demo-algo",
            "algorithm_version": "1.0.0",
            "hyperparameter_version": "hp-1",
        },
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "build_training_job_definition",
        lambda **_kwargs: {
            "TrainingJobName": "encode-job",
            "OutputDataConfig": {"S3OutputPath": "s3://bucket/output"},
            "HyperParameters": {},
            "InputDataConfig": [],
        },
    )

    args = _base_args()
    args.algorithm_jar = tmp_path / "algo.jar"
    args.parameter_s3_uri = None
    args.job_parallelism = 1
    args.compression = "none"

    cli_sagemaker._submit_one_shot_sagemaker_job(
        task="encode",
        task_kind_short="encode",
        args=args,
        algorithm_source=_algorithm_source(args),
    )

    hp = captured["job_def"]["HyperParameters"]
    assert hp["hotvect_ordered"] == "true"
    assert "hotvect_parallel_execution" not in hp


def test_submit_single_job_encode_respects_explicit_unordered_flag(monkeypatch, tmp_path: Path):
    captured = {}

    class FakeAlgorithmPipelineContext:
        def __init__(self, **_kwargs):
            pass

    class FakeAlgorithmPipeline:
        def __init__(self, **_kwargs):
            self.algorithm_definition = {"hyperparameter_version": "hp-1"}
            self.parameter_version = "oneshot"
            self.training_cutoff_time = datetime(2000, 4, 5, tzinfo=timezone.utc)

        def hyperparameter_slug(self):
            return "hp-slug"

    class FakeExecutor:
        def __init__(self, training_job_definition, output_slug, role_arn_to_assume):
            del output_slug, role_arn_to_assume
            captured["job_def"] = training_job_definition
            self.hyperparameters = training_job_definition["HyperParameters"]
            self.training_job_name = training_job_definition["TrainingJobName"]
            self.hyperparameters.setdefault("s3_uri_result_file", "s3://bucket/output/result.json")
            self.hyperparameters.setdefault("s3_uri_metadata", "s3://bucket/output/meta/")
            self.sagemaker_output_s3_path = "s3://bucket/output/encode-job"
            self.s3_client = object()

        def run(self):
            return {"TrainingJobArn": "arn:aws:sagemaker:job/demo"}

        def build_submission_manifest(self, submission_response):
            return {
                "training_job_name": self.training_job_name,
                "training_job_arn": submission_response["TrainingJobArn"],
            }

    monkeypatch.setitem(
        sys.modules,
        "hotvect.pyhotvect",
        SimpleNamespace(
            AlgorithmPipeline=FakeAlgorithmPipeline,
            AlgorithmPipelineContext=FakeAlgorithmPipelineContext,
        ),
    )
    monkeypatch.setitem(sys.modules, "hotvect.evaluation.evaluation", SimpleNamespace(standard_evaluation=object()))
    monkeypatch.setitem(
        sys.modules, "hotvect.sagemaker.execution", SimpleNamespace(OneShotSagemakerExecutor=FakeExecutor)
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "stage_offline_algorithm_source",
        lambda *_args, **kwargs: StagedOfflineAlgorithmSource(
            manifest_s3_uri="s3://bucket/shared/offline-source/manifest.json",
            parameter_s3_uri=kwargs["parameter_s3_uri"],
        ),
    )
    monkeypatch.setattr(cli_sagemaker, "resolve_template_path", lambda *_args, **_kwargs: SimpleNamespace(path=None))
    monkeypatch.setattr(cli_sagemaker, "resolve_training_image", lambda **_kwargs: "registry.example/hotvect:10.49.0")
    monkeypatch.setattr(cli_sagemaker, "build_one_shot_training_job_name", lambda **_kwargs: "encode-job")
    monkeypatch.setattr(
        cli_sagemaker,
        "build_one_shot_effective_algorithm_definition",
        lambda *_args, **_kwargs: {
            "algorithm_name": "demo-algo",
            "algorithm_version": "1.0.0",
            "hyperparameter_version": "hp-1",
        },
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "build_training_job_definition",
        lambda **_kwargs: {
            "TrainingJobName": "encode-job",
            "OutputDataConfig": {"S3OutputPath": "s3://bucket/output"},
            "HyperParameters": {},
            "InputDataConfig": [],
        },
    )

    args = _base_args()
    args.algorithm_jar = tmp_path / "algo.jar"
    args.parameter_s3_uri = None
    args.job_parallelism = 1
    args.compression = "none"
    args.unordered = True

    cli_sagemaker._submit_one_shot_sagemaker_job(
        task="encode",
        task_kind_short="encode",
        args=args,
        algorithm_source=_algorithm_source(args),
    )

    hp = captured["job_def"]["HyperParameters"]
    assert hp["hotvect_unordered"] == "true"
    assert "hotvect_ordered" not in hp
    assert "hotvect_parallel_execution" not in hp


def test_submit_parallel_one_shot_reuses_preuploaded_offline_source(monkeypatch, tmp_path: Path):
    captured = {}

    class FakeAlgorithmPipelineContext:
        def __init__(self, **_kwargs):
            pass

    class FakeAlgorithmPipeline:
        def __init__(self, **_kwargs):
            self.algorithm_definition = {"hyperparameter_version": "hp-1"}
            self.parameter_version = "oneshot"
            self.training_cutoff_time = datetime(2000, 4, 5, tzinfo=timezone.utc)

        def hyperparameter_slug(self):
            return "hp-slug"

    class FakeExecutor:
        def __init__(self, training_job_definition, output_slug, role_arn_to_assume):
            del output_slug, role_arn_to_assume
            captured["job_def"] = training_job_definition
            self.hyperparameters = training_job_definition["HyperParameters"]
            self.training_job_name = training_job_definition["TrainingJobName"]
            self.hyperparameters.setdefault("s3_uri_result_file", "s3://bucket/output/result.json")
            self.hyperparameters.setdefault("s3_uri_metadata", "s3://bucket/output/meta/")
            self.sagemaker_output_s3_path = "s3://bucket/output/parallel-job"
            self.s3_client = object()

        def run(self):
            return {"TrainingJobArn": "arn:aws:sagemaker:job/demo"}

        def build_submission_manifest(self, submission_response):
            return {
                "training_job_name": self.training_job_name,
                "training_job_arn": submission_response["TrainingJobArn"],
            }

    monkeypatch.setitem(
        sys.modules,
        "hotvect.pyhotvect",
        SimpleNamespace(
            AlgorithmPipeline=FakeAlgorithmPipeline,
            AlgorithmPipelineContext=FakeAlgorithmPipelineContext,
        ),
    )
    monkeypatch.setitem(sys.modules, "hotvect.evaluation.evaluation", SimpleNamespace(standard_evaluation=object()))
    monkeypatch.setitem(
        sys.modules, "hotvect.sagemaker.execution", SimpleNamespace(OneShotSagemakerExecutor=FakeExecutor)
    )
    monkeypatch.setattr(cli_sagemaker, "resolve_template_path", lambda *_args, **_kwargs: SimpleNamespace(path=None))
    monkeypatch.setattr(cli_sagemaker, "resolve_training_image", lambda **_kwargs: "registry.example/hotvect:10.49.0")
    monkeypatch.setattr(cli_sagemaker, "build_one_shot_training_job_name", lambda **_kwargs: "parallel-job")
    monkeypatch.setattr(
        cli_sagemaker,
        "build_one_shot_effective_algorithm_definition",
        lambda *_args, **_kwargs: {
            "algorithm_name": "demo-algo",
            "algorithm_version": "1.0.0",
            "hyperparameter_version": "hp-1",
        },
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "build_training_job_definition",
        lambda **_kwargs: {
            "TrainingJobName": "parallel-job",
            "OutputDataConfig": {"S3OutputPath": "s3://bucket/output"},
            "HyperParameters": {},
            "InputDataConfig": [],
        },
    )

    args = _base_args()
    args.algorithm_jar = tmp_path / "algo.jar"
    args.parallel_preuploaded_offline_source = StagedOfflineAlgorithmSource(
        manifest_s3_uri="s3://bucket/shared/offline-source/manifest.json",
        parameter_s3_uri="s3://bucket/shared/parameters.zip",
    )

    cli_sagemaker._submit_one_shot_sagemaker_job(
        task="audit",
        task_kind_short="audis00",
        args=args,
        algorithm_source=_algorithm_source(args),
    )

    hp = captured["job_def"]["HyperParameters"]
    assert hp["hotvect_offline_source_manifest_s3_uri"] == "s3://bucket/shared/offline-source/manifest.json"
    assert hp["s3_uri_parameter_zip"] == "s3://bucket/shared/parameters.zip"


def _install_parallel_runner_fakes(monkeypatch):
    class FakeS3Client:
        def __init__(self):
            self.puts = []
            self.uploads = []

        def put_object(self, Bucket, Key, Body, ContentType=None):
            del ContentType
            self.puts.append((Bucket, Key, Body))

        def upload_file(self, Filename, Bucket, Key):
            self.uploads.append((Filename, Bucket, Key))

    client = FakeS3Client()

    class FakeSession:
        def client(self, _name):
            return client

    monkeypatch.setattr(cli_sagemaker, "create_session", lambda _assume_role_arn=None: FakeSession())
    monkeypatch.setattr(cli_sagemaker, "build_one_shot_effective_algorithm_definition", lambda **_kwargs: {})
    monkeypatch.setattr(
        cli_sagemaker,
        "stage_offline_algorithm_source",
        lambda *_args, **kwargs: StagedOfflineAlgorithmSource(
            manifest_s3_uri="s3://bucket/managed/offline-source/manifest.json",
            parameter_s3_uri=kwargs["parameter_s3_uri"],
        ),
    )
    monkeypatch.setattr(cli_sagemaker, "validate_parallel_dest_path_is_empty", lambda **_kwargs: None)
    monkeypatch.setattr(
        cli_sagemaker,
        "_best_effort_validate_parallel_source_prefix",
        lambda **_kwargs: {"status": "validated", "source_object_count": 1, "source_total_bytes": 42},
    )
    monkeypatch.setattr(cli_sagemaker, "generate_runid", lambda: "run-123")
    shard_plan = SimpleNamespace(
        index=0,
        input_s3_uri="s3://bucket/source/",
        expected_output={
            "type": "part-files",
            "uri_prefix": "s3://bucket/out/",
            "filename_glob": "part-00000-*.jsonl.gz",
        },
        training_job_name=None,
        s3_uri_result_file=None,
        s3_uri_metadata=None,
        task_output_s3_uri=None,
        sagemaker_output_s3_path=None,
        hyperparameter_slug=None,
    )
    monkeypatch.setattr(cli_sagemaker, "build_parallel_worker_plans", lambda **_kwargs: [shard_plan])
    monkeypatch.setattr(cli_sagemaker, "normalize_s3_prefix_uri", lambda uri: uri)
    monkeypatch.setattr(
        cli_sagemaker, "managed_manifest_uri", lambda _base, _run_id: "s3://bucket/managed/manifest.json"
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "managed_submission_state_uri",
        lambda _base, _run_id: "s3://bucket/managed/submission_state.json",
    )
    monkeypatch.setattr(cli_sagemaker, "managed_status_uri", lambda _base, _run_id: "s3://bucket/managed/status.json")
    monkeypatch.setattr(
        cli_sagemaker, "parallel_submission_pointer_uri", lambda _dest: "s3://bucket/out/_SUBMISSION.json"
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "build_submission_pointer",
        lambda **_kwargs: {
            "manifest_s3_uri": "s3://bucket/managed/manifest.json",
            "submission_state_s3_uri": "s3://bucket/managed/submission_state.json",
            "run_id": "run-123",
        },
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "build_parallel_manifest",
        lambda **_kwargs: {
            "run_id": "run-123",
            "verify_command": _kwargs["verify_command"],
            "task": "predict",
            "dest_path": "s3://bucket/out/",
            "shards": [{"index": 0}],
        },
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "build_parallel_submission_state",
        lambda **_kwargs: {
            "run_id": "run-123",
            "task": "predict",
            "dest_path": "s3://bucket/out/",
            "shards": [{"index": 0, "training_job_name": "parallel-job-0"}],
        },
    )
    monkeypatch.setattr(cli_sagemaker, "put_json_to_s3", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        cli_sagemaker,
        "_submit_one_shot_sagemaker_job",
        lambda **_kwargs: {
            "training_job_name": "parallel-job-0",
            "s3_uri_result_file": "s3://bucket/managed/result.json",
            "s3_uri_metadata": "s3://bucket/managed/meta/",
        },
    )
    return shard_plan, client


class _FakeListObjectsPaginator:
    def __init__(self, *, pages=None, error=None):
        self.pages = pages or []
        self.error = error
        self.calls = []

    def paginate(self, **kwargs):
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return self.pages


class _FakeListObjectsS3Client:
    def __init__(self, paginator):
        self.paginator = paginator
        self.paginator_names = []

    def get_paginator(self, name):
        self.paginator_names.append(name)
        return self.paginator


def test_parallel_source_preflight_validates_usable_source_objects(monkeypatch):
    paginator = _FakeListObjectsPaginator(
        pages=[
            {
                "Contents": [
                    {"Key": "source/_SUCCESS", "Size": 0},
                    {"Key": "source/_temporary/part-00000.jsonl", "Size": 10},
                    {"Key": "source/part-00000.jsonl", "Size": 20},
                    {"Key": "source/nested/part-00001.jsonl", "Size": 22},
                    {"Key": "source/folder/", "Size": 0},
                ]
            }
        ]
    )
    s3_client = _FakeListObjectsS3Client(paginator)

    result = cli_sagemaker._best_effort_validate_parallel_source_prefix(
        s3_client=s3_client,
        source_s3_uri="s3://bucket/source/",
    )

    assert result == {"status": "validated", "source_object_count": 2, "source_total_bytes": 42}
    assert s3_client.paginator_names == ["list_objects_v2"]
    assert paginator.calls == [{"Bucket": "bucket", "Prefix": "source/"}]


def test_parallel_source_preflight_rejects_empty_or_control_only_prefix(monkeypatch):
    paginator = _FakeListObjectsPaginator(
        pages=[
            {
                "Contents": [
                    {"Key": "source/_SUCCESS", "Size": 0},
                    {"Key": "source/_temporary/part-00000.jsonl", "Size": 10},
                    {"Key": "source/folder/", "Size": 0},
                ]
            }
        ]
    )

    with pytest.raises(ValueError, match="No source objects found under s3://bucket/source/"):
        cli_sagemaker._best_effort_validate_parallel_source_prefix(
            s3_client=_FakeListObjectsS3Client(paginator),
            source_s3_uri="s3://bucket/source/",
        )


def test_parallel_source_preflight_skips_access_denied_listing(monkeypatch, caplog):
    error = ClientError(
        {"Error": {"Code": "AccessDenied", "Message": "not allowed"}},
        "ListObjectsV2",
    )
    paginator = _FakeListObjectsPaginator(error=error)

    with caplog.at_level(logging.WARNING):
        result = cli_sagemaker._best_effort_validate_parallel_source_prefix(
            s3_client=_FakeListObjectsS3Client(paginator),
            source_s3_uri="s3://bucket/source/",
        )

    assert result == {"status": "skipped", "reason": "access_denied", "error_code": "AccessDenied"}
    assert (
        "Skipping parallel source-prefix validation because listing s3://bucket/source/ is not permitted" in caplog.text
    )


def test_parallel_runner_fails_before_submitting_when_source_preflight_finds_no_objects(monkeypatch):
    _install_parallel_runner_fakes(monkeypatch)
    submitted = False

    def _raise_empty_source(**_kwargs):
        raise ValueError("No source objects found under s3://bucket/source/")

    def _capture_submit(**_kwargs):
        nonlocal submitted
        submitted = True
        return {}

    monkeypatch.setattr(cli_sagemaker, "_best_effort_validate_parallel_source_prefix", _raise_empty_source)
    monkeypatch.setattr(cli_sagemaker, "_submit_one_shot_sagemaker_job", _capture_submit)

    with pytest.raises(ValueError, match="No source objects found under s3://bucket/source/"):
        cli_sagemaker._run_parallel_one_shot_sagemaker_job(
            task="predict",
            task_kind_short="pred",
            command_name="predict",
            args=(args := _base_args()),
            algorithm_source=_algorithm_source(args),
        )

    assert submitted is False


def test_parallel_runner_logs_verify_command_for_no_wait(monkeypatch, caplog):
    _install_parallel_runner_fakes(monkeypatch)
    args = _base_args()
    args.no_wait = True
    expected_verify = cli_sagemaker._parallel_verify_command("predict", args)

    with caplog.at_level(logging.INFO):
        cli_sagemaker._run_parallel_one_shot_sagemaker_job(
            task="predict",
            task_kind_short="pred",
            command_name="predict",
            args=args,
            algorithm_source=_algorithm_source(args),
        )

    assert "To finalize the run later and write _SUCCESS, use:" in caplog.text
    assert expected_verify in caplog.text
    assert "--no-wait was set, so the command is exiting after submission." in caplog.text


def test_parallel_runner_stages_one_shared_offline_source_manifest(monkeypatch):
    _shard_plan, s3_client = _install_parallel_runner_fakes(monkeypatch)
    staged = {}

    def _capture_stage(source, **kwargs):
        staged["source"] = source
        staged.update(kwargs)
        return StagedOfflineAlgorithmSource(
            manifest_s3_uri="s3://bucket/managed/offline-source/manifest.json",
            parameter_s3_uri=kwargs["parameter_s3_uri"],
        )

    monkeypatch.setattr(cli_sagemaker, "stage_offline_algorithm_source", _capture_stage)
    monkeypatch.setattr(
        cli_sagemaker,
        "wait_for_parallel_manifest",
        lambda **_kwargs: {"complete": True, "success_marker_uri": "s3://bucket/out/_SUCCESS"},
    )
    args = _base_args()

    cli_sagemaker._run_parallel_one_shot_sagemaker_job(
        task="predict",
        task_kind_short="pred",
        command_name="predict",
        args=args,
        algorithm_source=_algorithm_source(args),
    )

    assert staged["source"] == _algorithm_source(args)
    assert staged["destination_prefix"] == "s3://bucket/managed/_parallel_oneshot_runs/run-123/offline-source"
    assert staged["s3_client"] is s3_client


def test_parallel_runner_stages_one_legacy_source_and_reuses_it_for_every_shard(monkeypatch):
    shard_plan, s3_client = _install_parallel_runner_fakes(monkeypatch)
    second_shard_plan = SimpleNamespace(**vars(shard_plan))
    second_shard_plan.index = 1
    monkeypatch.setattr(cli_sagemaker, "build_parallel_worker_plans", lambda **_kwargs: [shard_plan, second_shard_plan])
    staged_source = StagedLegacyOneShotSource(
        algorithm_jar_s3_uri="s3://bucket/shared/algorithm.jar",
        algorithm_definition_s3_uri="s3://bucket/shared/effective-definition.json",
        parameter_s3_uri="s3://bucket/shared/parameters.zip",
    )
    stage_calls = []

    def _capture_stage(source, **kwargs):
        stage_calls.append((source, kwargs))
        return staged_source

    monkeypatch.setattr(cli_sagemaker, "stage_legacy_one_shot_source", _capture_stage)
    monkeypatch.setattr(
        cli_sagemaker,
        "stage_offline_algorithm_source",
        lambda *_args, **_kwargs: pytest.fail("legacy images must not stage an offline-source manifest"),
    )
    submitted_sources = []

    def _capture_submit(**kwargs):
        shard_args = kwargs["args"]
        submitted_sources.append(shard_args.parallel_preuploaded_legacy_one_shot_source)
        assert shard_args.parallel_preuploaded_offline_source is None
        return {"training_job_name": f"parallel-job-{shard_args.parallel_worker_index}"}

    monkeypatch.setattr(cli_sagemaker, "_submit_one_shot_sagemaker_job", _capture_submit)
    monkeypatch.setattr(
        cli_sagemaker,
        "wait_for_parallel_manifest",
        lambda **_kwargs: {"complete": True, "success_marker_uri": "s3://bucket/out/_SUCCESS"},
    )
    args = _base_args()
    args.training_image = "registry.example/hotvect:10.48.9"

    cli_sagemaker._run_parallel_one_shot_sagemaker_job(
        task="predict",
        task_kind_short="pred",
        command_name="predict",
        args=args,
        algorithm_source=_algorithm_source(args),
    )

    assert len(stage_calls) == 1
    assert stage_calls[0][0] == _algorithm_source(args)
    assert stage_calls[0][1]["s3_client"] is s3_client
    assert submitted_sources == [staged_source, staged_source]


def test_parallel_runner_logs_verify_command_while_waiting(monkeypatch, caplog):
    _install_parallel_runner_fakes(monkeypatch)
    monkeypatch.setattr(
        cli_sagemaker,
        "wait_for_parallel_manifest",
        lambda **_kwargs: {"complete": True, "success_marker_uri": "s3://bucket/out/_SUCCESS"},
    )
    args = _base_args()
    expected_verify = cli_sagemaker._parallel_verify_command("predict", args)

    with caplog.at_level(logging.INFO):
        cli_sagemaker._run_parallel_one_shot_sagemaker_job(
            task="predict",
            task_kind_short="pred",
            command_name="predict",
            args=args,
            algorithm_source=_algorithm_source(args),
        )

    assert "To finalize the run later and write _SUCCESS, use:" in caplog.text
    assert "Waiting for all shard jobs to finish. Press Ctrl-C to stop waiting; later run:" in caplog.text
    assert expected_verify in caplog.text


def test_parallel_runner_leaves_predict_unordered_by_default(monkeypatch):
    captured = {}

    class FakeS3Client:
        def put_object(self, Bucket, Key, Body, ContentType=None):
            del Bucket, Key, Body, ContentType

        def upload_file(self, Filename, Bucket, Key):
            del Filename, Bucket, Key

    class FakeSession:
        def client(self, _name):
            return FakeS3Client()

    monkeypatch.setattr(cli_sagemaker, "create_session", lambda _assume_role_arn=None: FakeSession())
    monkeypatch.setattr(cli_sagemaker, "build_one_shot_effective_algorithm_definition", lambda **_kwargs: {})
    monkeypatch.setattr(
        cli_sagemaker,
        "stage_offline_algorithm_source",
        lambda *_args, **kwargs: StagedOfflineAlgorithmSource(
            manifest_s3_uri="s3://bucket/managed/offline-source/manifest.json",
            parameter_s3_uri=kwargs["parameter_s3_uri"],
        ),
    )
    monkeypatch.setattr(cli_sagemaker, "validate_parallel_dest_path_is_empty", lambda **_kwargs: None)
    monkeypatch.setattr(
        cli_sagemaker,
        "_best_effort_validate_parallel_source_prefix",
        lambda **_kwargs: {"status": "validated", "source_object_count": 1, "source_total_bytes": 42},
    )
    monkeypatch.setattr(cli_sagemaker, "generate_runid", lambda: "run-123")

    def _capture_build_parallel_worker_plans(**_kwargs):
        captured["planned_source_s3_uri"] = _kwargs["source_s3_uri"]
        captured["planned_job_parallelism"] = _kwargs["job_parallelism"]
        return [
            SimpleNamespace(
                index=0,
                training_job_name=None,
                s3_uri_result_file=None,
                s3_uri_metadata=None,
                task_output_s3_uri=None,
                sagemaker_output_s3_path=None,
                hyperparameter_slug=None,
            )
        ]

    monkeypatch.setattr(
        cli_sagemaker,
        "build_parallel_worker_plans",
        _capture_build_parallel_worker_plans,
    )
    monkeypatch.setattr(
        cli_sagemaker, "managed_manifest_uri", lambda _base, _run_id: "s3://bucket/managed/manifest.json"
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "managed_submission_state_uri",
        lambda _base, _run_id: "s3://bucket/managed/submission_state.json",
    )
    monkeypatch.setattr(cli_sagemaker, "managed_status_uri", lambda _base, _run_id: "s3://bucket/managed/status.json")
    monkeypatch.setattr(
        cli_sagemaker, "parallel_submission_pointer_uri", lambda _dest: "s3://bucket/out/_SUBMISSION.json"
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "build_submission_pointer",
        lambda **_kwargs: {
            "manifest_s3_uri": "s3://bucket/managed/manifest.json",
            "submission_state_s3_uri": "s3://bucket/managed/submission_state.json",
            "run_id": "run-123",
        },
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "build_parallel_manifest",
        lambda **_kwargs: {
            "run_id": "run-123",
            "verify_command": _kwargs["verify_command"],
            "task": "predict",
            "dest_path": "s3://bucket/out/",
            "shards": [{"index": 0}],
        },
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "build_parallel_submission_state",
        lambda **_kwargs: {
            "run_id": "run-123",
            "task": "predict",
            "dest_path": "s3://bucket/out/",
            "shards": [{"index": 0, "training_job_name": "parallel-job-0"}],
        },
    )
    monkeypatch.setattr(cli_sagemaker, "put_json_to_s3", lambda *_args, **_kwargs: None)

    def _capture_submit(**_kwargs):
        captured["submitted_source_s3_uri"] = _kwargs["args"].source_s3_uri
        captured["ordered"] = _kwargs["args"].ordered
        captured["unordered"] = _kwargs["args"].unordered
        return {
            "training_job_name": "parallel-job-0",
            "s3_uri_result_file": "s3://bucket/managed/result.json",
            "s3_uri_metadata": "s3://bucket/managed/meta/",
        }

    monkeypatch.setattr(cli_sagemaker, "_submit_one_shot_sagemaker_job", _capture_submit)
    monkeypatch.setattr(
        cli_sagemaker,
        "wait_for_parallel_manifest",
        lambda **_kwargs: {"complete": True, "success_marker_uri": "s3://bucket/out/_SUCCESS"},
    )

    args = _base_args()
    args.source_s3_uri = "s3://bucket/source"
    cli_sagemaker._run_parallel_one_shot_sagemaker_job(
        task="predict",
        task_kind_short="pred",
        command_name="predict",
        args=args,
        algorithm_source=_algorithm_source(args),
    )

    assert captured["ordered"] is False
    assert captured["unordered"] is True
    assert captured["planned_source_s3_uri"] == "s3://bucket/source/"
    assert captured["planned_job_parallelism"] == 4
    assert captured["submitted_source_s3_uri"] == "s3://bucket/source/"


def test_verify_parallel_runner_rejects_unsubmitted_shards(monkeypatch):
    class FakeSession:
        def client(self, name):
            return object()

    monkeypatch.setattr(cli_sagemaker, "create_session", lambda _assume_role_arn=None: FakeSession())
    monkeypatch.setattr(
        cli_sagemaker,
        "load_parallel_manifest_for_dest",
        lambda **_kwargs: {"run_id": "run-123", "task": "predict", "dest_path": "s3://bucket/out/", "shards": []},
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "load_parallel_submission_state_for_dest",
        lambda **_kwargs: {"run_id": "run-123", "task": "predict", "dest_path": "s3://bucket/out/", "shards": []},
    )
    monkeypatch.setattr(
        cli_sagemaker,
        "verify_parallel_manifest",
        lambda **_kwargs: {
            "complete": False,
            "success_marker_uri": "s3://bucket/out/_SUCCESS",
            "failed_jobs": [],
            "running_jobs": [],
            "unsubmitted_shards": [1, 3],
        },
    )
    monkeypatch.setattr(cli_sagemaker, "put_json_to_s3", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli_sagemaker, "managed_status_uri", lambda _base, _run_id: "s3://bucket/managed/status.json")

    args = _base_args()
    args.verify = True
    args.job_parallelism = 1

    with pytest.raises(ValueError, match="Missing training-job names for shards: 1, 3"):
        cli_sagemaker._verify_parallel_one_shot_sagemaker_job(command_name="predict", args=args)


def test_parallel_runner_logs_recovery_command_on_keyboard_interrupt(monkeypatch, caplog):
    _install_parallel_runner_fakes(monkeypatch)

    def _interrupt(**_kwargs):
        raise KeyboardInterrupt()

    monkeypatch.setattr(cli_sagemaker, "wait_for_parallel_manifest", _interrupt)
    args = _base_args()
    expected_verify = cli_sagemaker._parallel_verify_command("predict", args)

    with caplog.at_level(logging.INFO):
        with pytest.raises(KeyboardInterrupt):
            cli_sagemaker._run_parallel_one_shot_sagemaker_job(
                task="predict",
                task_kind_short="pred",
                command_name="predict",
                args=args,
                algorithm_source=_algorithm_source(args),
            )

    assert "Local process interrupted. Remote SageMaker jobs keep running." in caplog.text
    assert "Run the following later to verify/finalize and write _SUCCESS:" in caplog.text
    assert expected_verify in caplog.text


def test_encode_parallel_runner_defaults_compression_to_none_when_flag_absent(monkeypatch):
    _install_parallel_runner_fakes(monkeypatch)
    monkeypatch.setattr(
        cli_sagemaker,
        "wait_for_parallel_manifest",
        lambda **_kwargs: {"complete": True, "success_marker_uri": "s3://bucket/out/_SUCCESS"},
    )
    args = _base_args()
    args.parameter_s3_uri = None
    delattr(args, "compression")

    cli_sagemaker._run_parallel_one_shot_sagemaker_job(
        task="encode",
        task_kind_short="encode",
        command_name="encode",
        args=args,
        algorithm_source=_algorithm_source(args),
    )
