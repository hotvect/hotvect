import argparse
import json
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hotvect.backtest import BacktestPipeline, run_one_cycle_locally
from hotvect.cli import train as cli_train
from hotvect.extra import config as hv_config
from hotvect.parameter_store import ParameterRequirement, ParameterStore
from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext
from hotvect.test.unit.test_native_training_reuse import mock_training
from hotvect.test.unit.test_training_execution import (
    DAY,
    PREFIX,
    MemoryS3,
    archive,
    definition,
    definition_jar,
    parent_pipeline,
)
from hotvect.training.execution import prepare_training
from hotvect.training.invocation import TrainingOptions, aws_session
from hotvect.training.sources import CommittedInputs
from hotvect.utils import AlgorithmSpec


def inference(monkeypatch, events):
    monkeypatch.setattr(AlgorithmPipeline, "test_data_paths", lambda _: ["test-input"])
    monkeypatch.setattr(AlgorithmPipeline, "prediction_data_paths", lambda _: ["prediction-input"])
    monkeypatch.setattr(AlgorithmPipeline, "_step_predict", lambda self, result, target: events.append(target))
    monkeypatch.setattr(AlgorithmPipeline, "_step_evaluate", lambda self, result, enabled: events.append("evaluate"))
    monkeypatch.setattr(AlgorithmPipeline, "_step_performance_test", lambda *args: None)
    monkeypatch.setattr(AlgorithmPipeline, "_record_benchmark_contract", lambda *args: None)


@pytest.mark.parametrize("arrival", ["miss", "before", "after"])
@pytest.mark.parametrize("target", ["evaluate", "predict"])
def test_requested_inference_is_independent_of_reuse(tmp_path, monkeypatch, arrival, target):
    model = definition(
        "model",
        training={"command": "train"},
        test_data_prefix="test",
        prediction_spec={
            "data_prefix": "prediction",
            "uri": "s3://test/prediction/",
            "window": "P1D",
            "lag": "PT0S",
            "partition_duration": "P1D",
            "output_uri": str(tmp_path / "prediction"),
        },
    )
    pipeline = AlgorithmPipeline(
        AlgorithmPipelineContext(tmp_path / "algo.jar", tmp_path / "data", tmp_path / "meta", tmp_path / "out"),
        model,
        DAY,
        evaluation_func=None,
    )
    store = ParameterStore(PREFIX, client=MemoryS3())
    requirement = ParameterRequirement(model, DAY)
    events = []
    mock_training(monkeypatch, events)
    inference(monkeypatch, events)
    if arrival == "before":
        store.publish(archive(tmp_path, model), requirement)
    prepare_training(pipeline, store, target=target)
    if arrival == "after":
        store.publish(archive(tmp_path, model), requirement)
    originals = dict(store.client.objects)
    result = pipeline.run_all()
    assert result["run_target"] == target
    assert target in events
    assert (("model", "train") in events) == (arrival == "miss")
    assert store.client.objects == originals


def test_read_only_reuse_and_root_retrain_keep_children_reused(tmp_path, monkeypatch):
    pipeline, child_definition = parent_pipeline(tmp_path, monkeypatch)
    store = ParameterStore(PREFIX, client=MemoryS3())
    store.publish(archive(tmp_path, child_definition), ParameterRequirement(child_definition, DAY))
    events = []
    mock_training(monkeypatch, events)
    prepare_training(pipeline, store, publish=True)
    first = pipeline.run_all()
    published = dict(store.client.objects)
    pipeline, _ = parent_pipeline(tmp_path, monkeypatch)
    events.clear()
    prepare_training(pipeline, store, retrain=True)
    monkeypatch.setattr(store.client, "put_object", lambda **_: pytest.fail("Read-only training must not publish"))
    result = pipeline.run_all()
    assert events == [("parent", "encode"), ("parent", "train")]
    assert result["parameter_version"] != first["parameter_version"]
    assert result["dependencies"]["child"]["parameter_version"] == "training_cutoff_time_20000916T000000Z-C42"
    assert store.client.objects == published


def test_publish_requires_store_and_configured_evaluation(tmp_path):
    with pytest.raises(ValueError, match="--publish requires"):
        TrainingOptions(publish=True)
    model = definition("model", training={"command": "train"}, test_data_prefix="test")
    pipeline = AlgorithmPipeline(
        AlgorithmPipelineContext(tmp_path / "algo.jar", tmp_path / "data", tmp_path / "meta", tmp_path / "out"),
        model,
        DAY,
        evaluation_func=None,
    )
    with pytest.raises(ValueError, match="configured training/evaluation"):
        prepare_training(pipeline, ParameterStore(PREFIX, client=MemoryS3()), publish=True, target="parameters")


def state_definition():
    return definition(
        "state",
        snapshot_generator_factory_classname="example.Generator",
        parameter_updates={"snapshot_interval": "PT5M"},
        source_data={
            "events": {
                "data_prefix": "events",
                "uri": "s3://test/events/",
                "window": "PT5M",
                "lag": "PT0S",
                "partition_duration": "PT5M",
            },
        },
    )


def _sagemaker_executor(pipeline):
    from hotvect.sagemaker.execution import SagemakerTrainingExecutor

    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.algorithm_pipeline = pipeline
    executor.training_job_definition = {"HyperParameters": {"s3_uri_metadata": "s3://test/jobs/meta"}}
    executor._s3_client = MagicMock()
    executor._partition_cache_channel_names_by_root = {}
    executor._build_pipeline_benchmark_contract = lambda: {}
    return executor


@pytest.mark.parametrize("with_store", [False, True])
@pytest.mark.parametrize(
    "training_cutoff_time,expected_wire_time",
    [
        pytest.param(DAY, "2000-09-16T00:00:00+00:00", id="date"),
        pytest.param(datetime(2000, 9, 16, tzinfo=timezone.utc), "2000-09-16T00:00:00+00:00", id="utc-midnight"),
        pytest.param(
            datetime(2000, 9, 16, 2, tzinfo=timezone(timedelta(hours=2))),
            "2000-09-16T00:00:00+00:00",
            id="offset-midnight",
        ),
        pytest.param(
            datetime(2000, 9, 16, 10, 5, tzinfo=timezone.utc),
            "2000-09-16T10:05:00+00:00",
            id="subdaily",
        ),
        pytest.param(
            datetime(2000, 9, 16, 1, tzinfo=timezone(timedelta(hours=2))),
            "2000-09-15T23:00:00+00:00",
            id="offset-previous-day",
        ),
    ],
)
def test_sagemaker_wire_time_preserves_full_utc_cutoff(
    tmp_path, monkeypatch, with_store, training_cutoff_time, expected_wire_time
):
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder

    monkeypatch.chdir(tmp_path)
    configured = definition("model", training_command="train")
    pipeline = AlgorithmPipeline(
        AlgorithmPipelineContext(tmp_path / "algo.jar", tmp_path / "data", tmp_path / "meta", tmp_path / "out"),
        configured,
        training_cutoff_time,
        evaluation_func=None,
        run_target="parameters",
    )
    if with_store:
        prepare_training(pipeline, ParameterStore(PREFIX, client=MemoryS3()), target="parameters")
    executor = _sagemaker_executor(pipeline)
    executor._add_algorithm_pipeline_as_hyperparameter()
    payload = json.loads(executor._s3_client.put_object.call_args.kwargs["Body"])
    wire_time = payload["params"]["training_cutoff_time"]
    assert wire_time == expected_wire_time
    assert datetime.fromisoformat(wire_time) == pipeline.training_cutoff_time
    assert ("execution_plan" in payload) == with_store

    worker = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    worker._s3_client = MemoryS3()
    worker.sagemaker_env = SimpleNamespace(
        hyperparameters={**executor.hyperparameters, "s3_uri_algorithm_jar": "s3://test/algo.jar"},
        input_dir=tmp_path / "input",
    )
    worker._load_algorithm_pipeline_hyperparameter = lambda: payload
    worker._get_algorithm_definition = lambda _: configured
    worker._download_algorithm_jar = lambda *args: None
    worker._get_metadata_dir = lambda: str(tmp_path / "worker-meta")
    worker._get_output_dir = lambda: str(tmp_path / "worker-output")
    rebuilt = worker.rebuild_algorithm_pipeline()
    assert rebuilt.training_cutoff_time == pipeline.training_cutoff_time
    assert (rebuilt.algorithm_pipeline_context.training_execution is not None) == with_store


@pytest.mark.parametrize("shared", [False, True])
def test_sagemaker_midnight_generation_dependency_keeps_timestamp(tmp_path, monkeypatch, shared):
    configured = state_definition()
    monkeypatch.setattr(
        "hotvect.pyhotvect.read_algorithm_definition_from_jar",
        lambda **_: configured,
    )
    pipeline = AlgorithmPipeline(
        AlgorithmPipelineContext(
            tmp_path / "algo.jar",
            tmp_path / "data",
            tmp_path / "meta",
            tmp_path / "out",
            shared_algorithm_jars={"state@1.0.0": tmp_path / "state.jar"} if shared else {},
        ),
        definition(
            "parent",
            training={"command": "train"},
            dependencies={"state@1.0.0": {"scope": "shared"}} if shared else {"state": {}},
        ),
        DAY,
        evaluation_func=None,
        run_target="parameters",
    )
    assert pipeline._generation() is None
    assert pipeline.dependency_pipelines["state"]._generation() is not None
    executor = _sagemaker_executor(pipeline)
    executor._add_algorithm_pipeline_as_hyperparameter()
    payload = json.loads(executor._s3_client.put_object.call_args.kwargs["Body"])
    assert payload["params"]["training_cutoff_time"] == "2000-09-16T00:00:00+00:00"
    with pytest.raises(ValueError):
        date.fromisoformat(payload["params"]["training_cutoff_time"])


@pytest.mark.parametrize("separate_state_source", [False, True])
def test_subdaily_inputs_without_store_select_only_declared_partition(tmp_path, separate_state_source):
    target = datetime(2000, 9, 16, 10, 5, tzinfo=timezone.utc)
    state_base = tmp_path / "states" if separate_state_source else None
    pipeline = AlgorithmPipeline(
        AlgorithmPipelineContext(
            tmp_path / "algo.jar",
            tmp_path / "data",
            tmp_path / "meta",
            tmp_path / "out",
            state_source_base_path=state_base,
        ),
        state_definition(),
        target,
        evaluation_func=None,
    )
    partition = (state_base or tmp_path / "data") / "events/dt=2000-09-16/hour=10/minute=00"
    partition.mkdir(parents=True)
    (partition / "_SUCCESS").touch()
    assert [part["path"] for part in pipeline.state_source_data("events")["partitions"]] == [str(partition)]
    request = pipeline._state_generation_request(
        {"events": pipeline.state_source_data("events")}, str(tmp_path / "generated")
    )
    assert request["training_cutoff_time"] == target.isoformat()
    assert [part["start"] for part in request["sources"]["events"]["partitions"]] == [
        (target - timedelta(minutes=5)).isoformat()
    ]
    [dependency] = pipeline.data_dependencies(target="parameters")
    assert dependency.data_prefix == "events"
    assert dependency.data_dates == {target - timedelta(minutes=5)}
    assert dependency.partition == "dt=%Y-%m-%d/hour=%H/minute=%M"
    assert dependency.additional_properties["uri"] == "s3://test/events/"
    (partition / "_SUCCESS").unlink()
    with pytest.raises(ValueError, match="marker is not mounted"):
        pipeline.state_source_data("events")


def test_patch_generation_request_uses_its_declared_base_without_parameter_history(tmp_path):
    configured = state_definition()
    configured["parameter_updates"]["patch_interval"] = "PT5M"
    configured["patch_generator_factory_classname"] = "example.PatchGenerator"
    target = datetime(2000, 9, 16, 10, 5, tzinfo=timezone.utc)
    pipeline = AlgorithmPipeline(
        AlgorithmPipelineContext(tmp_path / "algo.jar", tmp_path / "data", tmp_path / "meta", tmp_path / "out"),
        configured,
        target,
        evaluation_func=None,
    )
    pipeline.input_generation = CommittedInputs(None, data_environment="test").selection(
        configured, target, artifact_type="patch", base_training_cutoff_time=target - timedelta(minutes=5)
    )
    pipeline._inputs_prepared = True

    request = pipeline._state_generation_request(
        {"events": {"root": str(tmp_path / "partition")}}, str(tmp_path / "generated")
    )

    assert set(request) == {
        "training_cutoff_time",
        "base_training_cutoff_time",
        "sources",
        "destination_dir",
    }
    assert request["base_training_cutoff_time"] == (target - timedelta(minutes=5)).isoformat()


def test_cli_preserves_subdaily_target_without_store(tmp_path, monkeypatch):
    monkeypatch.setattr(hv_config, "try_load_config", lambda: {})
    factory = MagicMock()
    monkeypatch.setattr("hotvect.pyhotvect.AlgorithmPipeline", factory)
    parser = argparse.ArgumentParser()
    command = cli_train.TrainCommand()
    command.add_arguments(parser)
    command.execute(
        parser.parse_args(
            [
                "--algorithm-name",
                "state",
                "--algorithm-jar",
                str(tmp_path / "algo.jar"),
                "--training-cutoff-time",
                "2000-09-16T12:05:00+02:00",
                "--target",
                "parameters",
                "--data-base-dir",
                str(tmp_path / "data"),
                "--output-base-dir",
                str(tmp_path / "out"),
            ]
        )
    )
    assert factory.call_args.kwargs["training_cutoff_time"] == datetime(2000, 9, 16, 10, 5, tzinfo=timezone.utc)


@pytest.mark.parametrize("remote", [False, True])
def test_backtest_loads_independent_shared_code_and_reuses_parameters(tmp_path, monkeypatch, remote):
    pipeline, child_definition = parent_pipeline(tmp_path, monkeypatch, shared=True)
    definition_jar(pipeline.algorithm_pipeline_context.algorithm_jar_path, pipeline.algorithm_definition)
    client = MemoryS3()
    store = ParameterStore(PREFIX, client=client)
    store.publish(archive(tmp_path, child_definition), ParameterRequirement(child_definition, DAY))
    published = dict(client.objects)
    session = SimpleNamespace(client=lambda _: client)
    session_factory = MagicMock(return_value=session)
    monkeypatch.setattr("hotvect.training.invocation.aws_session", session_factory)
    monkeypatch.setattr("hotvect.backtest.aws_session", session_factory)
    ems = MagicMock()
    ems.get_algorithm.return_value = SimpleNamespace(
        algorithm_name="child", algorithm_version="1.0.0", absolute_s3_jar_path="s3://test/child.jar"
    )
    monkeypatch.setattr(
        "hotvect.experiment_management.hotvect_config.create_client_from_hotvect_config", lambda **_: ems
    )
    fetched = []

    def fetch(s3, uri, destination):
        fetched.append(uri)
        definition_jar(destination, child_definition)

    monkeypatch.setattr("hotvect.training.invocation.fetch_training_jar", fetch)
    events = []
    mock_training(monkeypatch, events)
    inference(monkeypatch, events)
    options = TrainingOptions(parameter_store=PREFIX, config={"aws": {"profile": "dev", "region": "eu-central-1"}})
    if remote:

        class Executor:
            def __init__(self, *, algorithm_pipeline, training_job_definition, session):
                assert session is session_factory.return_value
                self.algorithm_pipeline = algorithm_pipeline
                self.job = training_job_definition

            def run(self):
                execution = self.algorithm_pipeline.algorithm_pipeline_context.training_execution
                assert execution.plan.run_target == "evaluate"
                assert not any(produced.publish for produced in execution.plan.produce.values())
                assert set(execution.plan.shared_artifacts) == {"child@1.0.0"}
                context = self.algorithm_pipeline.algorithm_pipeline_context
                with zipfile.ZipFile(context.shared_algorithm_jars["child@1.0.0"]) as child_jar:
                    assert child_jar.namelist() == ["child-algorithm-definition.json"]
                assert context.additional_jar_files == [tmp_path / "domain.jar"]
                assert [channel["ChannelName"] for channel in self.job["InputDataConfig"]] == ["parent-data"]
                return self.algorithm_pipeline.run_all()

            def build_submission_manifest(self, result):
                return result

        monkeypatch.setattr("hotvect.sagemaker.execution.SagemakerTrainingExecutor", Executor)
        backtest = BacktestPipeline(
            algo_repo_url="unused",
            algo_git_reference="main",
            data_base_dir=tmp_path / "data",
            output_base_dir=tmp_path / "output",
            hyperparameter_base_dir=tmp_path / "hyper",
            evaluation_function=None,
            training_cutoff_time=DAY,
            number_of_runs=1,
            additional_jars=[tmp_path / "domain.jar"],
            auto_attach_data_default_s3_base="s3://test/inputs/",
            training_options=options,
        )
        result = backtest._execute_on_sagemaker(
            algorithm_spec=AlgorithmSpec(
                "parent", pipeline.algorithm_pipeline_context.algorithm_jar_path, "abcdef1234"
            ),
            algorithm_definition_override=None,
            training_cutoff_time=DAY,
            number_of_runs=1,
            system_performance_test=False,
            jvm_options=[],
            clean=False,
            sagemaker_training_job_definition={"TrainingJobName": "test"},
            role_arn_to_assume="test-role",
        ).backtest_iteration_results[0]
        session_factory.assert_called_once_with(options.config, role_arn="test-role")
    else:
        result = run_one_cycle_locally(
            context=pipeline.algorithm_pipeline_context._replace(shared_algorithm_jars=None),
            algorithm_definition="parent",
            parameter_version="training_cutoff_time_20000916T000000Z-experiment",
            training_cutoff_time=DAY,
            evaluation_function=None,
            clean=False,
            system_performance_test=False,
            training_options=options,
        )
    assert ("child", "train") not in events
    assert ("parent", "train") in events and "evaluate" in events
    assert result.result["dependencies"]["child"]["parameter_version"] == "training_cutoff_time_20000916T000000Z-C42"
    assert client.objects == published
    ems.get_algorithm.assert_called_once_with("child", "1.0.0")
    assert fetched == ["s3://test/child.jar"]


@pytest.mark.parametrize("assume", [False, True])
def test_aws_profile_and_region_are_preserved_for_assumed_role(monkeypatch, assume):
    base, assumed = MagicMock(), MagicMock()
    base.region_name = "eu-central-1"
    base.client.return_value.assume_role.return_value = {
        "Credentials": {"AccessKeyId": "test", "SecretAccessKey": "test", "SessionToken": "test"}
    }
    constructor = MagicMock(side_effect=[base, assumed])
    monkeypatch.setattr("boto3.Session", constructor)
    session = aws_session(
        {"aws": {"profile": "dev", "region": "eu-central-1"}}, role_arn="test-role" if assume else None
    )
    assert constructor.call_args_list[0].kwargs == {"profile_name": "dev", "region_name": "eu-central-1"}
    if assume:
        assert session is assumed
        assert constructor.call_args.kwargs["region_name"] == "eu-central-1"
        base.client.assert_called_once_with("sts")
    else:
        assert session is base


def test_daily_discovery_does_not_open_archives_for_other_dates(tmp_path):
    store = ParameterStore(PREFIX, client=MemoryS3())
    model = definition("model")
    for day in (15, 16, 17):
        target = DAY.replace(day=day)
        parameter_id = f"training_cutoff_time_{target:%Y%m%dT%H%M%SZ}-attempt"
        key = f"final/model/1.0.0/{parameter_id}/{parameter_id}-snapshot.zip"
        store.client.objects[key] = (b"must not be opened", {})
        if day == 16:
            store.client.objects[key] = (archive(tmp_path, model, parameter_id=parameter_id).read_bytes(), {})
    assert (
        store.resolve(ParameterRequirement(model, DAY)).parameter_id == "training_cutoff_time_20000916T000000Z-attempt"
    )


@pytest.mark.parametrize("with_store", [False, True])
@pytest.mark.parametrize("cutoff_time", [(0, 0), (10, 5)])
def test_sagemaker_subdaily_roundtrip_uses_actual_channel_mounts(tmp_path, monkeypatch, with_store, cutoff_time):
    from hotvect.backtest import attach_input_data_config_for_dependencies
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder

    monkeypatch.chdir(tmp_path)
    (tmp_path / "algo.jar").write_bytes(b"algorithm")
    target = datetime(2000, 9, 16, *cutoff_time, tzinfo=timezone.utc)
    definition = state_definition()
    pipeline = AlgorithmPipeline(
        AlgorithmPipelineContext(tmp_path / "algo.jar", tmp_path / "data", tmp_path / "meta", tmp_path / "out"),
        definition,
        target,
        evaluation_func=None,
        run_target="parameters",
    )
    if with_store:
        prepare_training(pipeline, ParameterStore(PREFIX, client=MemoryS3()), target="parameters")
    executor = _sagemaker_executor(pipeline)
    attach_input_data_config_for_dependencies(
        algorithm_pipeline=pipeline,
        training_job_definition=executor.training_job_definition,
        auto_attach_data_default_s3_base=None,
        auto_attach_data_environment="production",
    )
    executor.training_job_definition["InputDataConfig"][0]["ChannelName"] = "custom-events"
    executor._add_algorithm_pipeline_as_hyperparameter()
    payload = json.loads(executor._s3_client.put_object.call_args.kwargs["Body"])
    assert payload["params"]["training_cutoff_time"] == target.isoformat()
    [channel] = executor.training_job_definition["InputDataConfig"]
    assert channel["InputMode"] == "FastFile"
    worker = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    worker._s3_client = MemoryS3()
    worker.sagemaker_env = SimpleNamespace(
        hyperparameters={**executor.hyperparameters, "s3_uri_algorithm_jar": "s3://test/algo.jar"},
        input_dir=tmp_path / "input",
    )
    worker._load_algorithm_pipeline_hyperparameter = lambda: payload
    worker._get_algorithm_definition = lambda _: definition
    worker._download_algorithm_jar = lambda *args: None
    worker._get_metadata_dir = lambda: str(tmp_path / "worker-meta")
    worker._get_output_dir = lambda: str(tmp_path / "worker-output")
    rebuilt = worker.rebuild_algorithm_pipeline()
    partition = tmp_path / "input/data" / channel["ChannelName"]
    partition.mkdir(parents=True)
    (partition / "_SUCCESS").touch()
    assert [part["path"] for part in rebuilt.state_source_data("events")["partitions"]] == [str(partition)]
    assert rebuilt._generation().training_cutoff_time == target


@pytest.mark.parametrize("prepare_target", [None, "evaluate"])
def test_reused_subdaily_root_still_mounts_evaluation_data(tmp_path, prepare_target):
    from hotvect.training.sources import CommittedInputs

    target = datetime(2000, 9, 16, 10, 5, tzinfo=timezone.utc)
    model = definition(
        "model",
        training={"command": "train"},
        train_data_spec={
            "data_prefix": "train",
            "uri": "s3://test/train/",
            "window": "PT5M",
            "lag": "PT5M",
            "partition_duration": "PT5M",
        },
        test_data_spec={
            "data_prefix": "test",
            "uri": "s3://test/test/",
            "window": "PT5M",
            "lag": "PT0S",
            "partition_duration": "PT5M",
        },
    )
    generation = CommittedInputs(None, data_environment="production").selection(model, target)
    store = ParameterStore(PREFIX, client=MemoryS3())
    store.publish(
        archive(tmp_path, model, parameter_id="training_cutoff_time_20000916T100500Z-old", generation=generation),
        ParameterRequirement(model, DAY, generation=generation),
    )
    pipeline = AlgorithmPipeline(
        AlgorithmPipelineContext(tmp_path / "algo.jar", tmp_path / "data", tmp_path / "meta", tmp_path / "out"),
        model,
        target,
        evaluation_func=None,
    )
    prepare_training(pipeline, store, target=prepare_target)
    [dependency] = pipeline.data_dependencies(target="evaluate")
    assert dependency.data_type == "test"
    assert dependency.additional_properties["uri"] == "s3://test/test/"
    assert dependency.data_dates == {target}


def test_qa_forwards_domain_contracts_and_retraining_without_publication():
    from hotvect.qa.commands.run import _BacktestOptions

    options = _BacktestOptions.from_mapping({"domain_model_jars": ["domain.jar"], "retrain": True})
    for remote in (False, True):
        args = options.to_hv_backtest_args(include_remote_options=remote)
        assert args[:3] == ["--domain-model-jar", "domain.jar", "--retrain"]
        assert "--publish" not in args


def test_training_options_do_not_log_configuration_values():
    assert "secret-value" not in repr(TrainingOptions(config={"ems": {"token": "secret-value"}}))


@pytest.mark.parametrize(
    "shared,publish,reuse_child",
    [(False, False, False), (False, False, True), (False, True, False), (True, False, True)],
)
def test_sagemaker_retains_unpublished_parameters_without_raw_outputs(
    tmp_path, monkeypatch, shared, publish, reuse_child
):
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder

    pipeline, child_definition = parent_pipeline(tmp_path, monkeypatch, shared=shared)
    store = ParameterStore(PREFIX, client=MemoryS3())
    if reuse_child:
        store.publish(archive(tmp_path, child_definition), ParameterRequirement(child_definition, DAY))
    mock_training(monkeypatch, [])
    prepare_training(pipeline, store, publish=publish)
    pipeline.run_all()
    original_objects = dict(store.client.objects)

    worker = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    worker.algorithm_pipeline = pipeline
    worker.sagemaker_env = SimpleNamespace(
        output_data_dir=tmp_path / "sagemaker-output",
        job_name="test",
        hyperparameters={"s3_uri_result_file": "s3://test/jobs/result.json"},
    )
    worker._add_sagemaker_metadata_to_result_file()
    result = json.loads((Path(pipeline.metadata_path()) / "result.json").read_text())
    retained = result.get("job_parameter_packages", {})
    expected = set() if publish else {"parent@1.0.0"}
    if shared and not publish and not reuse_child:
        expected.add("parent@1.0.0/child")
    assert set(retained) == expected
    assert store.client.objects == original_objects
    assert len(list(worker.sagemaker_env.output_data_dir.rglob("*.zip"))) == len(expected)
    for path, relative in retained.items():
        with zipfile.ZipFile(worker.sagemaker_env.output_data_dir / relative) as package:
            assert f"{path.rsplit('/', 1)[-1].split('@', 1)[0]}/model_parameter" in package.namelist()
