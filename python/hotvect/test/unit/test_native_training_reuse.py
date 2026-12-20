"""The same worker resolution contract without a scheduler, or after scheduler admission."""

import copy
import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from hotvect.parameter_store import ParameterRequirement, ParameterStore
from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext
from hotvect.sagemaker.execution import SagemakerTrainingExecutor
from hotvect.test.unit.test_training_execution import DAY, PREFIX, MemoryS3, archive, definition, parent_pipeline
from hotvect.training.execution import TrainingExecution, prepare_training


def mock_training(monkeypatch, events):
    def encode(self, result):
        events.append((self.algorithm_name, "encode"))

    def train(self, result):
        events.append((self.algorithm_name, "train"))
        path = Path(self.parameter_file_path())
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(self.algorithm_name.encode())
        result["train"] = {"executed": True}

    monkeypatch.setattr(AlgorithmPipeline, "_step_encode", encode)
    monkeypatch.setattr(AlgorithmPipeline, "_step_train", train)


@pytest.mark.parametrize("shared", [False, True])
def test_ordinary_training_reuses_child_without_scheduler_or_child_data(tmp_path, monkeypatch, shared):
    pipeline, child_definition = parent_pipeline(tmp_path, monkeypatch, shared=shared)
    store = ParameterStore(PREFIX, client=MemoryS3())
    store.publish(archive(tmp_path, child_definition), ParameterRequirement(child_definition, DAY))
    events = []
    mock_training(monkeypatch, events)
    execution = prepare_training(pipeline, store, publish=True)
    assert set(execution.plan.produce) == {"parent@1.0.0"}
    assert "bindings" not in execution.plan.to_dict()
    assert not pipeline.algorithm_pipeline_context.data_base_path.exists()

    result = pipeline.run_all()

    assert events == [("parent", "encode"), ("parent", "train")]
    assert result["dependencies"]["child"]["parameter_version"] == "training_cutoff_time_20000916T000000Z-C42"
    assert store.resolve(
        ParameterRequirement(
            pipeline.algorithm_definition,
            DAY,
            {
                "child": ParameterRequirement(child_definition, DAY),
            },
        )
    ).child_parameter_ids == {"child": "training_cutoff_time_20000916T000000Z-C42"}


def test_ordinary_training_uses_one_cutoff_with_different_child_cadence(tmp_path, monkeypatch):
    pipeline, _ = parent_pipeline(tmp_path, monkeypatch)
    for node, cadence, lag in ((pipeline, "P1D", "PT0S"), (pipeline.dependency_pipelines["child"], "P7D", "P2D")):
        node.algorithm_definition["parameter_updates"] = {"snapshot_interval": cadence}
        node.algorithm_definition["train_data_spec"] = {
            "data_prefix": "events",
            "window": "P1D",
            "lag": lag,
            "partition_duration": "P1D",
            "uri": "s3://test/events/",
        }
    execution = prepare_training(pipeline, ParameterStore(PREFIX, client=MemoryS3()))
    assert set(execution.plan.produce) == {"parent@1.0.0", "parent@1.0.0/child"}
    assert {generation.training_cutoff_time for generation in execution.plan.generations.values()} == {
        pipeline.training_cutoff_time
    }
    assert execution.plan.generations["parent@1.0.0/child"].inputs["train"].end < pipeline.training_cutoff_time


@pytest.mark.parametrize("day,required_day", [("2000-10-25", "2000-10-19"), ("2000-11-02", "2000-11-02")])
def test_missing_shared_parameter_names_its_required_generation(tmp_path, monkeypatch, day, required_day):
    pipeline, _ = parent_pipeline(tmp_path, monkeypatch, shared=True)
    pipeline.training_cutoff_time = datetime.fromisoformat(day).replace(tzinfo=timezone.utc)
    child = pipeline.dependency_pipelines["child"]
    child.algorithm_definition["parameter_updates"] = {"snapshot_interval": "P7D"}
    child.algorithm_definition["train_data_spec"] = {
        "data_prefix": "events",
        "window": "P1D",
        "lag": "PT0S",
        "partition_duration": "P1D",
        "uri": "s3://test/events/",
    }

    with pytest.raises(ValueError) as error:
        prepare_training(pipeline, ParameterStore(PREFIX, client=MemoryS3()))

    assert f"child@1.0.0 at training_cutoff_time={required_day}T00:00:00+00:00" in str(error.value)


def test_worker_selects_new_compatible_artifact_instead_of_submitter_choice(tmp_path, monkeypatch):
    pipeline, child_definition = parent_pipeline(tmp_path, monkeypatch)
    store = ParameterStore(PREFIX, client=MemoryS3())
    store.publish(archive(tmp_path, child_definition), ParameterRequirement(child_definition, DAY))
    execution = prepare_training(pipeline, store)
    serialized = json.dumps(execution.plan.to_dict())
    assert "training_cutoff_time_20000916T000000Z-C42" not in serialized
    store.publish(
        archive(tmp_path, child_definition, parameter_id="training_cutoff_time_20000916T000000Z-C43"),
        ParameterRequirement(child_definition, DAY),
    )
    events = []
    mock_training(monkeypatch, events)

    result = pipeline.run_all()

    assert result["dependencies"]["child"]["parameter_version"] == "training_cutoff_time_20000916T000000Z-C43"
    assert all(name == "parent" for name, _ in events)


def test_whole_parent_reuse_needs_neither_original_data_nor_private_child_zip(tmp_path, monkeypatch):
    pipeline, child_definition = parent_pipeline(tmp_path, monkeypatch)
    store = ParameterStore(PREFIX, client=MemoryS3())
    child_requirement = ParameterRequirement(child_definition, DAY)
    store.publish(archive(tmp_path, child_definition), child_requirement)
    events = []
    mock_training(monkeypatch, events)
    prepare_training(pipeline, store, publish=True)
    original = pipeline.run_all()
    store.client.objects = {
        key: value for key, value in store.client.objects.items() if key.startswith("final/parent/")
    }
    published = dict(store.client.objects)
    events.clear()

    pipeline, _ = parent_pipeline(tmp_path, monkeypatch)
    execution = prepare_training(pipeline, store)
    assert execution.plan.produce == {}
    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.algorithm_pipeline = pipeline
    executor._s3_client = MagicMock()
    executor._partition_cache_channel_names_by_root = {}
    executor._build_pipeline_benchmark_contract = lambda: {}
    executor.training_job_definition = {"HyperParameters": {"s3_uri_metadata": "s3://test/job/metadata"}}
    executor._add_algorithm_pipeline_as_hyperparameter()
    payload = json.loads(executor._s3_client.put_object.call_args.kwargs["Body"])
    assert payload["params"]["parameter_version"] == pipeline.parameter_version
    assert payload["execution_plan"] == execution.plan.to_dict()
    assert payload["execution_plan"]["produce"] == {}
    assert original["parameter_version"] not in json.dumps(payload)
    assert "training_cutoff_time_20000916T000000Z-C42" not in json.dumps(payload)
    assert pipeline.data_dependencies() == []
    assert not pipeline.algorithm_pipeline_context.data_base_path.exists()

    result = pipeline.run_all()

    assert not events
    assert result["parameter_version"] == original["parameter_version"]
    assert result["published_parameters"] == original["published_parameters"]
    assert store.client.objects == published
    assert Path(pipeline.dependency_pipelines["child"].parameter_file_path()).read_bytes() == b"trained"


def test_child_disappearing_after_submission_never_authorizes_training(tmp_path, monkeypatch):
    pipeline, child_definition = parent_pipeline(tmp_path, monkeypatch)
    store = ParameterStore(PREFIX, client=MemoryS3())
    store.publish(archive(tmp_path, child_definition), ParameterRequirement(child_definition, DAY))
    prepare_training(pipeline, store)
    store.client.objects.clear()
    events = []
    mock_training(monkeypatch, events)
    with pytest.raises(ValueError, match="this job may not train it"):
        pipeline.run_all()
    assert not events


def test_reused_assigned_producer_reports_existing_id_without_republishing(tmp_path, monkeypatch):
    pipeline, child_definition = parent_pipeline(tmp_path, monkeypatch)
    store = ParameterStore(PREFIX, client=MemoryS3())
    execution = prepare_training(pipeline, store)
    child_path = "parent@1.0.0/child"
    # Scheduler may have assigned the child before another independent attempt completed.
    produce = dict(execution.plan.produce)
    produce[child_path] = replace(produce[child_path], publish=True)
    execution = TrainingExecution(pipeline, replace(execution.plan, produce=produce), store)
    store.publish(archive(tmp_path, child_definition), ParameterRequirement(child_definition, DAY))
    events = []
    mock_training(monkeypatch, events)

    result = pipeline.run_all()

    assert result["published_parameters"][child_path]["parameter_id"] == "training_cutoff_time_20000916T000000Z-C42"
    assert not any(produce[child_path].parameter_id in key for key in store.client.objects)
    assert all(name == "parent" for name, _ in events)


def test_explicit_rebuild_keeps_its_meaning_at_worker_start(tmp_path, monkeypatch):
    pipeline, child_definition = parent_pipeline(tmp_path, monkeypatch)
    store = ParameterStore(PREFIX, client=MemoryS3())
    execution = prepare_training(pipeline, store)
    store.publish(archive(tmp_path, child_definition), ParameterRequirement(child_definition, DAY))
    TrainingExecution(pipeline, replace(execution.plan, rebuild=["parent@1.0.0/child"]), store)
    events = []
    mock_training(monkeypatch, events)
    pipeline.run_all()
    assert ("child", "train") in events


def test_storage_failure_is_not_permission_to_train(tmp_path, monkeypatch):
    pipeline, _ = parent_pipeline(tmp_path, monkeypatch)
    store = ParameterStore(PREFIX, client=MemoryS3())

    def fail(*_):
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "ListObjectsV2")

    monkeypatch.setattr(store, "candidates", fail)
    with pytest.raises(ClientError):
        prepare_training(pipeline, store)


def test_subdaily_local_inputs_use_declared_data_prefix_not_sagemaker_channel_name(tmp_path, monkeypatch):
    target = datetime(2000, 9, 16, 10, 5, tzinfo=timezone.utc)
    child = definition(
        "model",
        training={"command": "train"},
        parameter_updates={"snapshot_interval": "PT5M"},
        train_data_spec={
            "data_prefix": "events",
            "uri": "s3://test/events/",
            "window": "PT5M",
            "lag": "PT0S",
            "partition_duration": "PT5M",
        },
    )
    monkeypatch.setattr("hotvect.pyhotvect.read_algorithm_definition_from_jar", lambda **_: copy.deepcopy(child))
    pipeline = AlgorithmPipeline(
        AlgorithmPipelineContext(tmp_path / "algo.jar", tmp_path / "data", tmp_path / "meta", tmp_path / "out"),
        child,
        DAY,
        evaluation_func=None,
    )
    execution = prepare_training(pipeline, ParameterStore(PREFIX, client=MemoryS3()), boundary=target)
    partition = tmp_path / "data/events/dt=2000-09-16/hour=10/minute=00"
    partition.mkdir(parents=True)
    (partition / "_SUCCESS").touch()
    assert pipeline.training_data_paths() == [str(partition)]
    assert execution.generation(pipeline).training_cutoff_time == target
    assert execution.plan.training_cutoff_time == target
    assert execution.plan.to_dict()["training_cutoff_time"] == target.isoformat()
    [dependency] = pipeline.data_dependencies(target="parameters")
    assert dependency.data_prefix == "events"
    assert dependency.additional_properties["uri"] == "s3://test/events/"
    assert dependency.partition == "dt=%Y-%m-%d/hour=%H/minute=%M"


def test_trainable_static_source_data_is_mounted_and_rendered_into_the_training_command(tmp_path, monkeypatch):
    uri = "s3://test/checkpoints/run-1/"
    model = definition(
        "model",
        training={"command": "train --checkpoint {{ source_data_paths.checkpoint }}/model.pt"},
        train_data_spec={
            "data_prefix": "events",
            "uri": "s3://test/events/",
            "window": "P1D",
            "lag": "PT0S",
            "partition_duration": "P1D",
        },
        source_data={"checkpoint": {"uri": uri}},
    )
    monkeypatch.setattr("hotvect.pyhotvect.read_algorithm_definition_from_jar", lambda **_: copy.deepcopy(model))
    pipeline = AlgorithmPipeline(
        AlgorithmPipelineContext(tmp_path / "algo.jar", tmp_path / "data", tmp_path / "meta", tmp_path / "out"),
        model,
        DAY,
        evaluation_func=None,
    )
    execution = prepare_training(pipeline, ParameterStore(PREFIX, client=MemoryS3()))
    assert uri in execution.plan.committed_input_channels().values()
    assert uri in {dependency.additional_properties["uri"] for dependency in pipeline.data_dependencies()}

    Path(pipeline.encoded_data_file_path()).mkdir(parents=True)
    commands = []
    monkeypatch.setattr(pipeline, "_prepare_python_project", lambda stage: None)
    monkeypatch.setattr(pipeline, "_stream_output_to_stage_log", lambda *, stage, cmd: commands.append(cmd[-1]))
    with pytest.raises(ValueError, match="Source data checkpoint does not exist"):
        pipeline.train()
    local = tmp_path / "data/checkpoint"
    local.mkdir(parents=True)
    pipeline.train()
    mount = tmp_path / "mounted"
    mount.mkdir()
    pipeline.algorithm_pipeline_context = pipeline.algorithm_pipeline_context._replace(input_data_channels={uri: mount})
    pipeline.train()
    assert commands == [f"train --checkpoint {local}/model.pt", f"train --checkpoint {mount}/model.pt"]


def test_training_templates_preserve_intraday_and_child_generation_cutoffs(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    from hotvect.input_revisions import Generation

    pipeline, _ = parent_pipeline(tmp_path, monkeypatch)
    pipeline.training_cutoff_time = datetime(2000, 10, 18, 10, 5, tzinfo=timezone.utc)
    pipeline._inputs_prepared = True
    child = pipeline.dependency_pipelines["child"]
    child.input_generation = Generation(datetime(2000, 10, 18, 9, 55, tzinfo=timezone.utc), "snapshot", {})
    child._inputs_prepared = True
    commands = []
    for node in (pipeline, child):
        node.algorithm_definition["training"] = {"command": "trainer --cutoff {{ training_cutoff_time.isoformat() }}"}
        Path(node.encoded_data_file_path()).mkdir(parents=True)
        monkeypatch.setattr(node, "_prepare_python_project", lambda stage: None)
        monkeypatch.setattr(node, "_stream_output_to_stage_log", lambda *, stage, cmd: commands.append(cmd[-1]))
        node.train()
    assert commands == [
        "trainer --cutoff 2000-10-18T10:05:00+00:00",
        "trainer --cutoff 2000-10-18T09:55:00+00:00",
    ]
