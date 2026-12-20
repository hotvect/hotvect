import json
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hotvect.parameter_store import ParameterRequirement, ParameterStore
from hotvect.test.unit.test_training_execution import (
    DAY,
    PREFIX,
    MemoryS3,
    add_object,
    archive,
    definition,
    make_plan,
    mount_parameter_channels,
    parent_pipeline,
    scheduled_generation,
)
from hotvect.training.execution import ProducedParameter, TrainingExecution, TrainingJobPlan, prepare_training


def plan_for(*definitions):
    return TrainingJobPlan(
        definitions[0]["algorithm_name"],
        DAY,
        PREFIX,
        {item["algorithm_name"]: item for item in definitions},
        {},
        "production",
    )


def mounted_store(tmp_path, client, plan):
    channels = plan.parameter_input_channels(client)
    mounts = mount_parameter_channels(client, channels, tmp_path / "mounts")
    return plan.mounted_parameter_store(client, mounts, tmp_path / "view")


def consumer_generation(start, end):
    """A consumer at DAY whose records span [start, end)."""
    return replace(
        scheduled_generation(DAY), inputs=scheduled_generation(end, artifact_type="patch", base=start).inputs
    )


def forbid_reads(client, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("Mounted parameter reads must not call S3")

    for method in ("get_object", "head_object", "get_paginator", "list_objects_v2"):
        monkeypatch.setattr(client, method, forbidden)


def test_one_channel_mounts_entire_store_regardless_of_graph_size(tmp_path):
    client = MemoryS3()
    definitions = [definition(f"child-{number}") for number in range(25)]
    for child in definitions:
        add_object(
            client, archive(tmp_path, child), child["algorithm_name"], "training_cutoff_time_20000916T000000Z-C42"
        )
    add_object(
        client, archive(tmp_path, definition("unrelated")), "unrelated", "training_cutoff_time_20000916T000000Z-C42"
    )
    plan = plan_for(definition("parent"), *definitions)
    [channel] = plan.parameter_input_channels(client)
    assert channel["ChannelName"] == "hotvect-parameters"
    assert channel["InputMode"] == "FastFile"
    assert channel["DataSource"]["S3DataSource"] == {
        "S3DataType": "S3Prefix",
        "S3Uri": PREFIX,
        "S3DataDistributionType": "FullyReplicated",
    }
    mounts = mount_parameter_channels(client, [channel], tmp_path / "mounts")
    assert (
        mounts[PREFIX]
        / "unrelated/1.0.0/training_cutoff_time_20000916T000000Z-C42/training_cutoff_time_20000916T000000Z-C42-snapshot.zip"
    ).is_file()
    store = plan.mounted_parameter_store(client, mounts, tmp_path / "view")
    assert not (store.local_root / "unrelated").exists()
    assert store.resolve(ParameterRequirement(definition("parent"), DAY)) is None
    for child in definitions:
        assert (
            store.resolve(ParameterRequirement(child, DAY)).parameter_id == "training_cutoff_time_20000916T000000Z-C42"
        )


def test_empty_parameter_store_has_no_input_channel():
    assert plan_for(definition("child")).parameter_input_channels(MemoryS3()) == []


@pytest.mark.parametrize("data_channels", [0, 19])
def test_native_sagemaker_automatically_mounts_and_serializes_parameter_channel(tmp_path, monkeypatch, data_channels):
    from hotvect.sagemaker.execution import SagemakerTrainingExecutor

    pipeline, child = parent_pipeline(tmp_path, monkeypatch)
    with zipfile.ZipFile(tmp_path / "algo.jar", "w") as jar:
        for item in (pipeline.algorithm_definition, child):
            jar.writestr(item["algorithm_name"] + "-algorithm-definition.json", json.dumps(item))
    client = MemoryS3()
    add_object(client, archive(tmp_path, child), "child", "training_cutoff_time_20000916T000000Z-C42")
    prepare_training(pipeline, ParameterStore(PREFIX, client=client))
    client.put_object = MagicMock()
    config = {
        "TrainingJobName": "test-native-mount",
        "AlgorithmSpecification": {"TrainingImage": "hotvect:12.2.0"},
        "OutputDataConfig": {"S3OutputPath": "s3://test/jobs"},
        "InputDataConfig": [
            {"ChannelName": f"data-{number}", "DataSource": {"S3DataSource": {"S3Uri": f"s3://test/data/{number}/"}}}
            for number in range(data_channels)
        ],
    }
    session = SimpleNamespace(client=lambda _: client)
    executor = SagemakerTrainingExecutor(algorithm_pipeline=pipeline, training_job_definition=config, session=session)
    channels = executor.training_job_definition["InputDataConfig"]
    assert len(channels) == data_channels + 1
    channel = channels[-1]
    assert channel["InputMode"] == "FastFile"
    uri = channel["DataSource"]["S3DataSource"]["S3Uri"]
    assert uri == PREFIX
    payload = json.loads(client.put_object.call_args.kwargs["Body"])
    assert payload["context"]["input_data_channels"][uri] == channel["ChannelName"]


def test_mounted_resolution_and_import_do_not_copy_archives_or_read_s3(tmp_path, monkeypatch):
    client = MemoryS3()
    child = definition("child")
    add_object(client, archive(tmp_path, child), "child", "training_cutoff_time_20000916T000000Z-C42")
    store = mounted_store(tmp_path, client, plan_for(child))
    forbid_reads(client, monkeypatch)

    requirement = ParameterRequirement(child, DAY)
    binding = store.resolve(requirement)
    assert binding.parameter_id == "training_cutoff_time_20000916T000000Z-C42"
    path = store.localize(requirement, binding, tmp_path / "must-not-be-copied.zip")
    assert (
        path.read_bytes()
        == client.objects[
            "final/child/1.0.0/training_cutoff_time_20000916T000000Z-C42/training_cutoff_time_20000916T000000Z-C42-snapshot.zip"
        ][0]
    )
    assert not (tmp_path / "must-not-be-copied.zip").exists()


def test_missing_input_view_does_not_use_a_late_publication(tmp_path, monkeypatch):
    client = MemoryS3()
    child = definition("child")
    plan = plan_for(child)
    store = mounted_store(tmp_path, client, plan)
    add_object(client, archive(tmp_path, child), "child", "training_cutoff_time_20000916T000000Z-C42")
    forbid_reads(client, monkeypatch)
    assert store.resolve(ParameterRequirement(child, DAY)) is None
    with pytest.raises(FileNotFoundError):
        store.inspect(
            PREFIX
            + "child/1.0.0/training_cutoff_time_20000916T000000Z-C42/training_cutoff_time_20000916T000000Z-C42-snapshot.zip"
        )


def test_unreadable_mounted_production_is_not_treated_as_absence(tmp_path, monkeypatch):
    client = MemoryS3()
    child = definition("child")
    add_object(client, archive(tmp_path, child), "child", "training_cutoff_time_20000916T000000Z-C42")
    store = mounted_store(tmp_path, client, plan_for(child))
    original = Path.iterdir

    def denied(path):
        if path.name == "training_cutoff_time_20000916T000000Z-C42":
            raise PermissionError("Cannot list mounted production")
        return original(path)

    monkeypatch.setattr(Path, "iterdir", denied)
    with pytest.raises(PermissionError, match="Cannot list"):
        store.resolve(ParameterRequirement(child, DAY))


def test_advertised_but_missing_mount_is_an_error(tmp_path):
    plan = plan_for(definition("child"))
    with pytest.raises(FileNotFoundError, match="not mounted"):
        plan.mounted_parameter_store(MemoryS3(), {PREFIX: tmp_path / "missing"}, tmp_path / "view")


def test_unreadable_algorithm_directory_is_not_treated_as_empty(tmp_path, monkeypatch):
    client = MemoryS3()
    child = definition("child")
    add_object(client, archive(tmp_path, child), "child", "training_cutoff_time_20000916T000000Z-C42")
    plan = plan_for(child)
    mounts = mount_parameter_channels(client, plan.parameter_input_channels(client), tmp_path / "mounts")
    original = Path.iterdir

    def denied(path):
        if path == mounts[PREFIX] / "child/1.0.0":
            raise PermissionError("Cannot list mounted algorithm")
        return original(path)

    monkeypatch.setattr(Path, "iterdir", denied)
    with pytest.raises(PermissionError, match="Cannot list"):
        plan.mounted_parameter_store(client, mounts, tmp_path / "view")


def test_publication_writes_directly_without_reading_or_changing_mounts(tmp_path, monkeypatch):
    client = MemoryS3()
    child = definition("child")
    store = mounted_store(tmp_path, client, plan_for(child))
    path = archive(tmp_path, child)
    forbid_reads(client, monkeypatch)
    assert (
        store.publish(path, ParameterRequirement(child, DAY)).parameter_id
        == "training_cutoff_time_20000916T000000Z-C42"
    )
    assert (
        client.objects[
            "final/child/1.0.0/training_cutoff_time_20000916T000000Z-C42/training_cutoff_time_20000916T000000Z-C42-snapshot.zip"
        ][0]
        == path.read_bytes()
    )
    assert not list(store.local_root.rglob("*.zip"))


@pytest.mark.parametrize("mounted", [False, True])
def test_replay_history_ends_before_the_request_window_end(tmp_path, monkeypatch, mounted):
    client = MemoryS3()
    child = definition("state", parameter_updates={"snapshot_interval": "P1D", "patch_interval": "PT15M"})
    origin = datetime(2000, 9, 22, tzinfo=timezone.utc)
    keys = {}
    for offset, kind, label in (
        (timedelta(days=-1), "snapshot", "earliest"),
        (timedelta(days=-1, minutes=15), "patch", "needed"),
        (timedelta(), "snapshot", "needed"),
        (timedelta(minutes=15), "patch", "needed"),
        (timedelta(minutes=30), "patch", "after"),
        (timedelta(days=1), "snapshot", "after"),
    ):
        target = origin + offset
        parameter_id = target.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-") + label
        generation = scheduled_generation(
            target, artifact_type=kind, base=target - timedelta(minutes=15) if kind == "patch" else None
        )
        keys[parameter_id] = add_object(
            client,
            archive(tmp_path, child, parameter_id=parameter_id, generation=generation),
            "state",
            parameter_id,
            artifact_type=kind,
        )
    reads = set()
    if mounted:
        store = mounted_store(tmp_path, client, plan_for(child))
        forbid_reads(client, monkeypatch)
    else:
        store = ParameterStore(PREFIX, client=client)
        read = client.get_object

        def recording(**request):
            reads.add(request["Key"])
            return read(**request)

        monkeypatch.setattr(client, "get_object", recording)
    destination = tmp_path / "history"

    snapshot = store.localize_replay_history(child, end=origin + timedelta(minutes=30), destination=destination)

    needed = {parameter_id for parameter_id in keys if not parameter_id.endswith("-after")}
    assert snapshot.name == "training_cutoff_time_20000921T000000Z-earliest-snapshot.zip"
    assert {path.parent.name for path in destination.rglob("*.zip")} == needed
    assert reads == (set() if mounted else {keys[parameter_id] for parameter_id in needed})

    reads.clear()
    base = origin + timedelta(minutes=15)
    bounded = tmp_path / "history-from-base"
    latest_snapshot = store.localize_replay_history(
        child, start=base, end=origin + timedelta(minutes=30), destination=bounded
    )
    assert latest_snapshot.name == "training_cutoff_time_20000922T000000Z-needed-snapshot.zip"
    assert {path.parent.name for path in bounded.rglob("*.zip")} == {
        "training_cutoff_time_20000922T000000Z-needed",
        "training_cutoff_time_20000922T001500Z-needed",
    }
    assert reads == (
        set()
        if mounted
        else {
            keys["training_cutoff_time_20000922T000000Z-needed"],
            keys["training_cutoff_time_20000922T001500Z-needed"],
        }
    )


@pytest.mark.parametrize("publish", [False, True])
@pytest.mark.parametrize("has_history", [False, True])
def test_same_job_child_history_uses_local_output_without_s3_roundtrip(tmp_path, monkeypatch, publish, has_history):
    pipeline, _ = parent_pipeline(tmp_path, monkeypatch, shared=True)
    child = pipeline.dependency_pipelines["child"]
    child.algorithm_definition["parameter_updates"] = {"snapshot_interval": "P1D", "patch_interval": "PT15M"}
    plan = replace(make_plan(pipeline, None, produce_child=True), initial_training=True)
    child_path = plan.root + "/child"
    parameter_id = "training_cutoff_time_20000916T000000Z-child"
    plan.produce[child_path] = ProducedParameter(parameter_id, publish)
    generation = scheduled_generation(datetime(2000, 9, 16, tzinfo=timezone.utc))
    plan.generations[child_path] = generation
    plan.generations[plan.root] = consumer_generation(DAY - timedelta(days=1), DAY + timedelta(days=1))
    client = MemoryS3()
    if has_history:
        earlier = scheduled_generation(generation.training_cutoff_time - timedelta(days=1))
        earlier_id = "training_cutoff_time_20000915T000000Z-earlier"
        add_object(
            client,
            archive(tmp_path, child.algorithm_definition, parameter_id=earlier_id, generation=earlier),
            "child",
            earlier_id,
        )
    store = mounted_store(tmp_path, client, plan)
    execution = TrainingExecution(pipeline, plan, store)
    execution.prepare()
    output = archive(tmp_path, child.algorithm_definition, parameter_id=parameter_id, generation=generation)
    monkeypatch.setattr(child, "materialize_predict_parameter_package", lambda: str(output))
    forbid_reads(client, monkeypatch)

    execution.complete(child, {"run_target": "parameters"})

    selected = execution.replay_snapshot(child, pipeline)
    assert selected.parent.name == (earlier_id if has_history else parameter_id)
    local_output = store.local_root / f"child/1.0.0/{parameter_id}/{parameter_id}-snapshot.zip"
    assert execution.selected_parameter(child, pipeline).resolve() == output.resolve()
    assert local_output.read_bytes() == output.read_bytes()
    assert local_output.is_symlink()
    assert len(client.objects) == int(has_history) + int(publish)


@pytest.mark.parametrize("mounted", [False, True])
@pytest.mark.parametrize("kind", ["snapshot", "patch"])
def test_performance_parameter_keeps_selected_production_among_older_and_newer_revisions(
    tmp_path, monkeypatch, mounted, kind
):
    pipeline, _ = parent_pipeline(tmp_path, monkeypatch, shared=True)
    child = pipeline.dependency_pipelines["child"]
    child.algorithm_definition["parameter_updates"] = {"snapshot_interval": "P1D", "patch_interval": "PT15M"}
    plan = make_plan(pipeline, None, produce_child=True)
    child_path = plan.root + "/child"
    selected_id = "training_cutoff_time_20000916T001500Z-selected"
    plan.produce[child_path] = ProducedParameter(selected_id, False)
    plan.generations[plan.root] = consumer_generation(DAY, DAY + timedelta(days=1))
    client = MemoryS3()
    for minute, suffix in [(0, "base"), (15, "selected"), (30, "later")]:
        cutoff = DAY + timedelta(minutes=minute)
        artifact_type = kind if minute == 15 else "snapshot"
        generation = scheduled_generation(
            cutoff, artifact_type=artifact_type, base=DAY if artifact_type == "patch" else None
        )
        parameter_id = cutoff.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-") + suffix
        add_object(
            client,
            archive(tmp_path, child.algorithm_definition, parameter_id=parameter_id, generation=generation),
            "child",
            parameter_id,
            artifact_type=artifact_type,
        )
        if minute == 15:
            plan.generations[child_path] = generation
    store = mounted_store(tmp_path, client, plan) if mounted else ParameterStore(PREFIX, client=client)
    if mounted:
        forbid_reads(client, monkeypatch)
    execution = TrainingExecution(pipeline, plan, store)
    selected = execution.selected_parameter(child, pipeline)
    assert selected.name == f"{selected_id}-{kind}.zip"
    assert selected.is_file()
    assert execution.replay_snapshot(child, pipeline).parent.name.endswith("-base")
