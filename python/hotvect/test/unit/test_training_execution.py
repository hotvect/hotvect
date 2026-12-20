import argparse
import copy
import hashlib
import io
import json
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from hotvect.cli import train as cli_train
from hotvect.extra import config as hv_config
from hotvect.input_revisions import Generation, InputWindow, SourcePartition
from hotvect.parameter_store import ArtifactBinding, ParameterRequirement, ParameterStore
from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext
from hotvect.training.execution import (
    ProducedParameter,
    TrainingExecution,
    TrainingJobPlan,
    publication_target,
    walk_pipeline,
)

DAY = datetime(2000, 9, 16, tzinfo=timezone.utc)
PREFIX = "s3://test/final/"


class MemoryS3:
    def __init__(self):
        self.objects = {}
        self.read_bytes = 0

    def head_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "HeadObject")
        body, metadata = self.objects[Key]
        return {"ETag": hashlib.sha256(body).hexdigest(), "ContentLength": len(body), "Metadata": metadata}

    def get_object(self, *, Bucket, Key, Range=None):
        self.head_object(Bucket=Bucket, Key=Key)
        body = self.objects[Key][0]
        if Range is not None:
            start, end = map(int, Range.removeprefix("bytes=").split("-"))
            body = body[start : end + 1]
        self.read_bytes += len(body)
        return {"Body": io.BytesIO(body)}

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch):
        assert IfNoneMatch == "*"
        if Key in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Key] = (Body.read(), {})

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def list_objects_v2(self, *, Bucket, Prefix, MaxKeys):
        return {"Contents": next(self.paginate(Bucket=Bucket, Prefix=Prefix))["Contents"][:MaxKeys]}

    def paginate(self, *, Bucket, Prefix, Delimiter=None):
        if Delimiter is not None:
            assert Delimiter == "/"
            yield {
                "CommonPrefixes": [
                    {"Prefix": directory}
                    for directory in sorted(
                        {
                            Prefix + key[len(Prefix) :].split("/", 1)[0] + "/"
                            for key in self.objects
                            if key.startswith(Prefix) and "/" in key[len(Prefix) :]
                        }
                    )
                ]
            }
            return
        # Insertion order stands in for publication time.
        yield {
            "Contents": [
                {
                    "Key": key,
                    "ETag": self.head_object(Bucket=Bucket, Key=key)["ETag"],
                    "LastModified": datetime.fromtimestamp(index, timezone.utc),
                }
                for index, key in sorted(enumerate(self.objects), key=lambda item: item[1])
                if key.startswith(Prefix)
            ]
        }


def mount_parameter_channels(client, channels, root):
    """Emulate SageMaker's startup input view, without subsequent S3 reads."""
    mounts = {}
    for channel in channels:
        uri = channel["DataSource"]["S3DataSource"]["S3Uri"]
        prefix = uri.split("/", 3)[3]
        mount = root / channel["ChannelName"]
        mount.mkdir(parents=True, exist_ok=True)
        for key, (body, _) in client.objects.items():
            if key.startswith(prefix):
                path = mount / key[len(prefix) :]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(body)
        mounts[uri] = mount
    return mounts


@pytest.mark.parametrize(
    "code,expected",
    [
        ("NoSuchKey", FileNotFoundError),
        ("404", FileNotFoundError),
        ("AccessDenied", ClientError),
    ],
)
def test_inspection_distinguishes_absence_from_unknown_artifact_state(monkeypatch, code, expected):
    client = MemoryS3()

    def fail(**kwargs):
        raise ClientError({"Error": {"Code": code}}, "HeadObject")

    monkeypatch.setattr(client, "head_object", fail)
    with pytest.raises(expected):
        ParameterStore(PREFIX, client=client).inspect(PREFIX + "artifact.zip")


@pytest.mark.parametrize(
    "fields,target",
    [
        ({}, "parameters"),
        ({"test_data_prefix": "test"}, "evaluate"),
        ({"test_data_spec": {"data_prefix": "test"}}, "evaluate"),
        ({"snapshot_generator_factory_classname": "example.Generator"}, "parameters"),
    ],
)
def test_publication_target_comes_from_the_frozen_definition(fields, target):
    assert publication_target(fields) == target


def definition(name, **extra):
    return {
        "algorithm_name": name,
        "algorithm_version": "1.0.0",
        "hotvect_version": "11.0.3",
        "algorithm_factory_classname": "example.Factory",
        **extra,
    }


def archive(
    tmp_path,
    algorithm_definition,
    *,
    parameter_id="training_cutoff_time_20000916T000000Z-C42",
    day=DAY,
    model=b"trained",
    ran_at="2000-09-16T06:00:00Z",
    generation=None,
    shared_parameters=None,
):
    name = algorithm_definition["algorithm_name"]
    metadata = {
        "algorithm_name": name,
        "algorithm_version": algorithm_definition["algorithm_version"],
        "parameter_id": parameter_id,
        "training_cutoff_time": day.isoformat(),
        "ran_at": ran_at,
        "algorithm_definition": algorithm_definition,
        "type": "predict",
        "sources": [["model", f"{name}/model_parameter"]],
    }
    if generation is not None:
        metadata.update(generation.to_dict())
    if shared_parameters is not None:
        metadata["shared_parameters"] = shared_parameters
    path = tmp_path / f"{parameter_id}.zip"
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_STORED) as output:
        output.writestr(f"{name}/algorithm-parameters.json", json.dumps(metadata))
        output.writestr(f"{name}/algorithm_definition.json", json.dumps(algorithm_definition))
        output.writestr(f"{name}/model_parameter", model)
    return path


def add_object(client, path, name, parameter_id, *, artifact_type="snapshot"):
    suffix = "-patch.zip" if artifact_type == "patch" else "-snapshot.zip"
    key = f"final/{name}/1.0.0/{parameter_id}/{parameter_id}{suffix}"
    client.objects[key] = (path.read_bytes(), {})
    return key


def scheduled_generation(target, *, artifact_type="snapshot", base=None):
    start = base or target - timedelta(days=1)
    partition = SourcePartition(
        "events",
        start,
        "s3://test/inputs/events/" + start.strftime("dt=%Y-%m-%d/hour=%H/minute=%M/"),
    )
    return Generation(
        target,
        artifact_type,
        {
            "events": InputWindow(
                start,
                target,
                (partition,),
                "events",
                "s3://test/inputs/events/",
            )
        },
        base,
    )


def definition_jar(path, *definitions):
    with zipfile.ZipFile(path, "w") as output:
        for item in definitions:
            output.writestr(f"{item['algorithm_name']}-algorithm-definition.json", json.dumps(item))
    return path


def parent_pipeline(tmp_path, monkeypatch, *, shared=False):
    child_definition = definition(
        "child", training={"command": "train-child"}, train_data_prefix="child-data", number_of_training_days=1
    )
    monkeypatch.setattr(
        "hotvect.pyhotvect.read_algorithm_definition_from_jar",
        lambda *, algorithm_name, **_: copy.deepcopy(
            child_definition if algorithm_name == "child" else parent_definition
        ),
    )
    parent_definition = definition(
        "parent",
        training={"command": "train-parent"},
        train_data_prefix="parent-data",
        number_of_training_days=1,
        dependencies={"child@1.0.0": {"scope": "shared"}} if shared else {"child": {}},
        hotvect_execution_parameters={"cache_base_dir": str(tmp_path / "old-cache"), "cache": "partition"},
    )
    pipeline = AlgorithmPipeline(
        AlgorithmPipelineContext(
            tmp_path / "algo.jar",
            tmp_path / "data",
            tmp_path / "metadata",
            tmp_path / "output",
            shared_algorithm_jars={"child@1.0.0": tmp_path / "child.jar"},
        ),
        parent_definition,
        DAY,
        evaluation_func=None,
    )
    return pipeline, child_definition


@pytest.mark.parametrize("wire_parameter_version", [None, "training_cutoff_time_20000916T000000Z-P42"])
@pytest.mark.parametrize("source_manifest", [False, True])
def test_sagemaker_worker_restores_independent_shared_provider_by_uri(
    tmp_path, monkeypatch, wire_parameter_version, source_manifest
):
    from dataclasses import replace
    from types import SimpleNamespace

    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder

    pipeline, child_definition = parent_pipeline(tmp_path, monkeypatch, shared=True)
    binding = ArtifactBinding("training_cutoff_time_20000916T000000Z-C42", {})
    plan = replace(
        make_plan(pipeline, binding),
        shared_artifacts={"child@1.0.0": "s3://test/child.jar"},
    )
    monkeypatch.chdir(tmp_path)
    worker = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    worker.sagemaker_env = SimpleNamespace(
        input_dir=tmp_path / "input",
        hyperparameters={
            "s3_uri_algorithm_jar": "s3://test/parent.jar",
        },
    )
    worker._s3_client = MemoryS3()
    worker._load_algorithm_pipeline_hyperparameter = lambda: {
        "params": {
            "training_cutoff_time": DAY.isoformat(),
            "parameter_version": wire_parameter_version,
            "run_target": "parameters",
            "data_environment": "production",
            "execute_performance_test": False,
            "encode_test_data": False,
            "execute_audit": False,
            "ran_at": "2000-09-16T06:00:00Z",
        },
        "execution_plan": plan.to_dict(),
        "context": {"domain_model_jar_s3_uris": ["s3://test/domain.jar"]},
    }

    def download(path, uri):
        content = {"parent.jar": b"parent", "child.jar": b"child", "domain.jar": b"domain"}[uri.rsplit("/", 1)[-1]]
        Path(path).write_bytes(content)

    if source_manifest:
        from hotvect.offline.source_manifest import OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER

        manifest = {
            "schema_version": 1,
            "source": {
                "kind": "direct",
                "algorithm_jar_s3_uri": "s3://test/parent.jar",
                "algorithm_definition": pipeline.algorithm_definition,
                "domain_model_jar_s3_uris": ["s3://test/domain.jar"],
            },
        }
        worker.sagemaker_env.hyperparameters = {OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER: "s3://test/source.json"}

        def download_file(*, Bucket, Key, Filename):
            if Key == "source.json":
                Path(Filename).write_text(json.dumps(manifest))
            else:
                download(Filename, f"s3://{Bucket}/{Key}")

        worker._s3_client.download_file = download_file
        payload = worker._load_algorithm_pipeline_hyperparameter()
        payload["context"] = {}
        worker._load_algorithm_pipeline_hyperparameter = lambda: payload
    worker._download_algorithm_jar = download
    worker._get_algorithm_definition = lambda _: pipeline.algorithm_definition
    worker._get_metadata_dir = lambda: str(tmp_path / "metadata")
    worker._get_output_dir = lambda: str(tmp_path / "output")
    rebuilt = worker.rebuild_algorithm_pipeline()
    child = rebuilt.dependency_pipelines["child"]
    assert Path(child.algorithm_jar_path()).read_bytes() == b"child"
    assert child.algorithm_definition == child_definition
    assert rebuilt.algorithm_pipeline_context.training_execution.plan == plan
    assert rebuilt.parameter_version == plan.produce[plan.root].parameter_id
    assert [path.read_bytes() for path in rebuilt.algorithm_pipeline_context.additional_jar_files] == [b"domain"]


def make_plan(pipeline, binding, *, produce_child=False):
    produce = {"parent@1.0.0": ProducedParameter("training_cutoff_time_20000916T000000Z-P99", False)}
    if produce_child:
        produce["parent@1.0.0/child"] = ProducedParameter("training_cutoff_time_20000916T000000Z-C43", False)
    return TrainingJobPlan(
        "parent@1.0.0",
        DAY,
        PREFIX,
        {path: copy.deepcopy(node.algorithm_definition) for path, node in walk_pipeline(pipeline)},
        produce,
        pipeline.data_environment,
    )


def test_resolver_selects_by_cutoff_and_trusts_algorithm_identity(tmp_path):
    client = MemoryS3()
    store = ParameterStore(PREFIX, client=client)
    expected = definition("child", training_command="train")
    add_object(
        client,
        archive(
            tmp_path,
            expected,
            parameter_id="training_cutoff_time_20000915T000000Z-stale",
            day=datetime(2000, 9, 15, tzinfo=timezone.utc),
        ),
        "child",
        "training_cutoff_time_20000915T000000Z-stale",
    )
    add_object(client, archive(tmp_path, expected), "child", "training_cutoff_time_20000916T000000Z-C42")
    add_object(
        client,
        archive(
            tmp_path,
            {**expected, "algorithm_parameters": {"recorded": True}},
            parameter_id="training_cutoff_time_20000916T000000Z-newer",
        ),
        "child",
        "training_cutoff_time_20000916T000000Z-newer",
    )
    binding = store.resolve(ParameterRequirement(expected, DAY))
    assert binding.parameter_id == "training_cutoff_time_20000916T000000Z-newer"


def test_candidates_break_same_cutoff_ties_by_parameter_id_not_publication_time(tmp_path, monkeypatch):
    client = MemoryS3()
    expected = definition("child")
    for parameter_id in ("training_cutoff_time_20000916T000000Z-z", "training_cutoff_time_20000916T000000Z-a"):
        add_object(client, archive(tmp_path, expected, parameter_id=parameter_id), "child", parameter_id)

    paginate = client.paginate

    def paginate_with_copied_timestamps(*, Bucket, Prefix, Delimiter=None):
        for page in paginate(Bucket=Bucket, Prefix=Prefix, Delimiter=Delimiter):
            for entry in page.get("Contents", []):
                entry["LastModified"] = datetime.fromtimestamp(
                    2 if entry["Key"].endswith("-a.zip") else 1, timezone.utc
                )
            yield page

    monkeypatch.setattr(client, "paginate", paginate_with_copied_timestamps)
    candidates = ParameterStore(PREFIX, client=client).candidates(ParameterRequirement(expected, DAY))
    assert [candidate.parameter_id for candidate in candidates] == [
        "training_cutoff_time_20000916T000000Z-z",
        "training_cutoff_time_20000916T000000Z-a",
    ]


def test_candidate_metadata_does_not_download_large_model(tmp_path):
    client = MemoryS3()
    expected = definition("child")
    add_object(
        client,
        archive(tmp_path, expected, model=b"x" * (8 * 1024 * 1024)),
        "child",
        "training_cutoff_time_20000916T000000Z-C42",
    )
    store = ParameterStore(PREFIX, client=client)
    store.resolve(ParameterRequirement(expected, DAY))
    assert client.read_bytes < 128 * 1024
    first_read = client.read_bytes
    store.resolve(ParameterRequirement(expected, DAY))
    assert client.read_bytes == first_read


def test_scheduled_resolution_uses_target_prefix_then_confirms_zip_metadata(tmp_path):
    client = MemoryS3()
    expected = definition("state", snapshot_generator_factory_classname="example.Generator")
    target = datetime(2000, 9, 22, 0, 15, tzinfo=timezone.utc)
    generation = scheduled_generation(target)
    parameter_id = "training_cutoff_time_20000922T001500Z-current"
    add_object(
        client,
        archive(tmp_path, expected, parameter_id=parameter_id, generation=generation),
        "state",
        parameter_id,
    )
    client.objects[
        "final/state/1.0.0/training_cutoff_time_20000921T000000Z-corrupt/training_cutoff_time_20000921T000000Z-corrupt-snapshot.zip"
    ] = (
        b"not a zip",
        {},
    )

    binding = ParameterStore(PREFIX, client=client).resolve(
        ParameterRequirement(expected, target.date(), generation=generation)
    )

    assert binding.parameter_id == parameter_id


@pytest.mark.parametrize("kind", ["snapshot", "patch"])
def test_scheduled_archive_name_round_trips_through_publication_and_discovery(tmp_path, kind):
    client = MemoryS3()
    store = ParameterStore(PREFIX, client=client)
    expected = definition("state", snapshot_generator_factory_classname="example.Generator")
    target = datetime(2000, 9, 24, 10, 5, tzinfo=timezone.utc)
    generation = scheduled_generation(
        target, artifact_type=kind, base=target - timedelta(minutes=5) if kind == "patch" else None
    )
    parameter_id = "training_cutoff_time_20000924T100500Z-c73d2a"
    requirement = ParameterRequirement(expected, target.date(), generation=generation)
    path = archive(tmp_path, expected, parameter_id=parameter_id, generation=generation)

    binding = store.publish(path, requirement)

    assert store.uri_for(requirement, parameter_id) == (f"{PREFIX}state/1.0.0/{parameter_id}/{parameter_id}-{kind}.zip")
    assert store.resolve(requirement) == binding
    artifact = store.inspect(store.uri_for(requirement, parameter_id))
    assert artifact.metadata["state"]["parameter_id"] == parameter_id
    assert artifact.metadata["state"]["artifact_type"] == kind


def test_reuse_treats_input_selection_as_provenance(tmp_path):
    client = MemoryS3()
    store = ParameterStore(PREFIX, client=client)
    expected = definition("state")
    generation = scheduled_generation(DAY)
    recorded = replace(
        generation,
        inputs={"events": replace(generation.inputs["events"], source_uri="s3://previous/events/", partitions=())},
    )
    binding = store.publish(
        archive(tmp_path, expected, parameter_id="training_cutoff_time_20000916T000000Z-recorded", generation=recorded),
        ParameterRequirement(expected, DAY, generation=generation),
    )
    assert store.resolve(ParameterRequirement(expected, DAY, generation=generation)) == binding


def test_historical_artifact_without_generation_is_not_reused_as_v12_generation(tmp_path):
    client = MemoryS3()
    expected = definition("state")
    parameter_id = "training_cutoff_time_20000916T000000Z-historical"
    add_object(client, archive(tmp_path, expected, parameter_id=parameter_id), "state", parameter_id)
    assert (
        ParameterStore(PREFIX, client=client).resolve(
            ParameterRequirement(expected, DAY, generation=scheduled_generation(DAY))
        )
        is None
    )


@pytest.mark.parametrize("kind", ["snapshot", "patch"])
def test_scheduled_local_package_uses_the_published_basename(tmp_path, monkeypatch, kind):
    pipeline, _ = parent_pipeline(tmp_path, monkeypatch)
    target = datetime(2000, 9, 24, 10, 5, tzinfo=timezone.utc)
    generation = scheduled_generation(
        target, artifact_type=kind, base=target - timedelta(minutes=5) if kind == "patch" else None
    )
    execution = MagicMock()
    execution.generation.return_value = generation
    pipeline.algorithm_pipeline_context = pipeline.algorithm_pipeline_context._replace(training_execution=execution)
    pipeline.parameter_version = "training_cutoff_time_20000924T100500Z-c73d2a"

    assert Path(pipeline.predict_parameter_file_path()).name == (
        f"training_cutoff_time_20000924T100500Z-c73d2a-{kind}.zip"
    )


def test_missing_result_is_distinct_from_storage_failure():
    client = MemoryS3()
    store = ParameterStore(PREFIX, client=client)
    requirement = ParameterRequirement(definition("child"), DAY)
    assert store.resolve(requirement) is None

    def denied(**_):
        raise ClientError({"Error": {"Code": "AccessDenied"}}, "ListObjectsV2")

    client.paginate = denied
    with pytest.raises(ClientError, match="AccessDenied"):
        store.resolve(requirement)


def test_publication_is_immutable_and_republication_keeps_the_existing_artifact(tmp_path):
    client = MemoryS3()
    store = ParameterStore(PREFIX, client=client)
    expected = definition("child")
    first = store.publish(archive(tmp_path, expected), ParameterRequirement(expected, DAY))
    published = dict(client.objects)
    changed = archive(tmp_path, expected, model=b"different")
    assert store.publish(changed, ParameterRequirement(expected, DAY)) == first
    assert client.objects == published


@pytest.mark.parametrize("shared", [False, True])
def test_execution_reuses_child_without_definition_changes_or_raw_data(tmp_path, monkeypatch, shared):
    pipeline, child_definition = parent_pipeline(tmp_path, monkeypatch, shared=shared)
    original = copy.deepcopy(pipeline.algorithm_definition)
    client = MemoryS3()
    store = ParameterStore(PREFIX, client=client)
    add_object(client, archive(tmp_path, child_definition), "child", "training_cutoff_time_20000916T000000Z-C42")
    binding = store.resolve(ParameterRequirement(child_definition, DAY))
    plan = make_plan(pipeline, binding)
    child = pipeline.dependency_pipelines["child"]

    def forbidden(*_, **__):
        pytest.fail("Child production or raw-data access must not run")

    monkeypatch.setattr(child, "_step_train", forbidden)
    monkeypatch.setattr(child, "_step_encode", forbidden)
    monkeypatch.setattr(child, "generate_states", forbidden)
    monkeypatch.setattr(child, "training_data_paths", forbidden)
    monkeypatch.setattr(pipeline, "_step_encode", lambda result: result.update(encode={"executed": True}))

    def train_parent(result):
        path = Path(pipeline.parameter_file_path())
        path.parent.mkdir(parents=True, exist_ok=True)
        assert Path(child.parameter_file_path()).read_bytes() == b"trained"
        path.write_bytes(b"parent-trained-with-C42")
        result["train"] = {"executed": True}

    monkeypatch.setattr(pipeline, "_step_train", train_parent)
    TrainingExecution(pipeline, plan, store)
    assert {dep.data_prefix for dep in pipeline.data_dependencies(target="parameters")} == {"parent-data"}
    result = pipeline.run_all(materialize_parameter_package=False)
    assert result["train"]["executed"]
    assert result["dependencies"]["child"]["parameter_version"] == "training_cutoff_time_20000916T000000Z-C42"
    consumed = result["dependencies"]["child"]["package_predict_params"]["binding"]
    assert consumed == {
        **binding.to_dict(),
        "uri": store.uri_for(ParameterRequirement(child_definition, DAY), "training_cutoff_time_20000916T000000Z-C42"),
    }
    assert pipeline.algorithm_definition == original
    assert pipeline._resolve_cache_path(["train"]) is None
    assert pipeline._uses_encode_partition_cache() is False
    if shared:
        from hotvect.training.execution import parameter_requirement

        parent_archive = Path(pipeline.materialize_predict_parameter_package())
        requirement = parameter_requirement(pipeline)
        with zipfile.ZipFile(parent_archive) as archive_file:
            assert not any(name.startswith("child/") for name in archive_file.namelist())
            metadata = json.loads(archive_file.read("parent/algorithm-parameters.json"))
            assert metadata["shared_parameters"]["child"]["parameter_id"] == "training_cutoff_time_20000916T000000Z-C42"
        parent_binding = store.publish(parent_archive, requirement)
        assert parent_binding.child_parameter_ids == {"child": "training_cutoff_time_20000916T000000Z-C42"}
        composition = json.loads(Path(pipeline._write_fixed_composition("predict")).read_text())
        assert set(composition["algorithms"]) == {"parent@1.0.0", "child@1.0.0"}
        assert pipeline._parameter_arguments() == []
        resumed, _ = parent_pipeline(tmp_path / "resumed", monkeypatch, shared=True)
        resumed_plan = TrainingJobPlan(
            "parent@1.0.0",
            DAY,
            PREFIX,
            {path: node.algorithm_definition for path, node in walk_pipeline(resumed)},
            {},
            resumed.data_environment,
        )
        for _, node in walk_pipeline(resumed):
            monkeypatch.setattr(node, "_step_encode", forbidden)
            monkeypatch.setattr(node, "_step_train", forbidden)
        TrainingExecution(resumed, resumed_plan, store)
        resumed.run_all(materialize_parameter_package=False)
        assert Path(resumed.dependency_pipelines["child"].parameter_file_path()).read_bytes() == b"trained"


@pytest.mark.parametrize(
    "task,workload,use_history",
    [
        ("encode", None, True),
        ("predict", None, True),
        ("performance-test", None, False),
        ("performance-test", "realtime", False),
        ("performance-test", "batch", True),
    ],
)
def test_nested_shared_parameter_selection_matches_task(tmp_path, monkeypatch, task, workload, use_history):
    from types import SimpleNamespace

    pipeline, _ = parent_pipeline(tmp_path, monkeypatch, shared=True)
    child = pipeline.dependency_pipelines["child"]
    state = SimpleNamespace(
        algorithm_definition={"parameter_updates": {"patch_interval": "PT15M"}},
        algorithm_id_slug=lambda: "state@1",
        algorithm_jar_path=lambda: tmp_path / "state.jar",
        parameter_source_path=lambda: tmp_path / "state.parameters",
        shared_dependencies=set(),
        dependency_pipelines={},
    )
    child.dependency_pipelines["state"] = state
    child.shared_dependencies.add("state")
    execution = MagicMock()
    execution.replay_snapshot.return_value = tmp_path / "snapshot" / "snapshot-snapshot.zip"
    execution.selected_parameter.return_value = tmp_path / "selected" / "selected-patch.zip"
    if workload is not None:
        pipeline.algorithm_definition["hotvect_execution_parameters"] = {
            "performance-test": {"workload_mode": workload}
        }
    pipeline.algorithm_pipeline_context = pipeline.algorithm_pipeline_context._replace(training_execution=execution)
    monkeypatch.setattr(pipeline, "validate_shared_composition", lambda: None)

    composition = json.loads(Path(pipeline._write_fixed_composition(task)).read_text())

    selected = execution.replay_snapshot if use_history else execution.selected_parameter
    unused = execution.selected_parameter if use_history else execution.replay_snapshot
    selected.assert_called_once_with(state, pipeline)
    unused.assert_not_called()
    assert composition["algorithms"]["state@1"]["parameter"]["uri"] == selected.return_value.as_uri()


def test_plan_roundtrip_contains_no_selected_parameters(tmp_path, monkeypatch):
    pipeline, child_definition = parent_pipeline(tmp_path, monkeypatch)
    store = ParameterStore(PREFIX, client=MemoryS3())
    binding = store.publish(archive(tmp_path, child_definition), ParameterRequirement(child_definition, DAY))
    plan = make_plan(pipeline, binding)
    serialized = plan.to_dict()
    assert set(serialized) == {
        "root",
        "training_cutoff_time",
        "parameter_store",
        "definitions",
        "produce",
        "rebuild",
        "data_environment",
        "generations",
        "shared_artifacts",
        "run_target",
        "initial_training",
    }
    assert "training_cutoff_time_20000916T000000Z-C42" not in json.dumps(serialized)
    assert set(serialized["produce"]["parent@1.0.0"]) == {"parameter_id", "publish"}
    assert TrainingJobPlan.from_dict(json.loads(json.dumps(serialized))) == plan


@pytest.mark.parametrize("fail_parent", [False, True])
def test_grouped_outputs_publish_independently(tmp_path, monkeypatch, fail_parent):
    pipeline, child_definition = parent_pipeline(tmp_path, monkeypatch)
    store = ParameterStore(PREFIX, client=MemoryS3())
    initial = make_plan(pipeline, None, produce_child=True)
    plan = TrainingJobPlan(
        initial.root,
        initial.training_cutoff_time,
        initial.parameter_store,
        initial.definitions,
        {path: ProducedParameter(item.parameter_id, True) for path, item in initial.produce.items()},
        initial.data_environment,
    )
    child = pipeline.dependency_pipelines["child"]
    for node in (pipeline, child):
        monkeypatch.setattr(node, "_step_encode", lambda result: None)

        def train(result, current=node):
            if current is pipeline and fail_parent:
                raise RuntimeError("Parent training failed after child publication")
            path = Path(current.parameter_file_path())
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(current.algorithm_name.encode())

        monkeypatch.setattr(node, "_step_train", train)
    TrainingExecution(pipeline, plan, store)
    if fail_parent:
        with pytest.raises(RuntimeError, match="Parent training failed"):
            pipeline.run_all(materialize_parameter_package=False)
    else:
        result = pipeline.run_all(materialize_parameter_package=False)
        assert set(result["published_parameters"]) == set(plan.produce)
        saved = json.loads((Path(pipeline.metadata_path()) / "result.json").read_text())
        assert saved["published_parameters"] == result["published_parameters"]
        assert saved["published_parameter"] == saved["published_parameters"][plan.root]
        for path, record in saved["published_parameters"].items():
            node = dict(walk_pipeline(pipeline))[path]
            assert record["uri"] == store.uri_for(
                ParameterRequirement(node.algorithm_definition, DAY), record["parameter_id"]
            )
        child_result = saved["dependencies"]["child"]["published_parameter"]
        assert child_result == saved["published_parameters"]["parent@1.0.0/child"]
        parent_binding = store.resolve(
            ParameterRequirement(
                pipeline.algorithm_definition,
                DAY,
                {
                    "child": ParameterRequirement(child_definition, DAY),
                },
            )
        )
        assert parent_binding.child_parameter_ids == {"child": "training_cutoff_time_20000916T000000Z-C43"}
        assert parent_binding.parameter_id == "training_cutoff_time_20000916T000000Z-P99"
    child_binding = store.resolve(ParameterRequirement(child_definition, DAY))
    assert child_binding.parameter_id == "training_cutoff_time_20000916T000000Z-C43"
    assert child_binding.child_parameter_ids == {}
    assert len(store.client.objects) == (1 if fail_parent else 2)


@pytest.mark.parametrize("failed_evaluation", [None, "child", "parent"])
def test_each_output_waits_for_its_own_evaluation_not_its_parents(tmp_path, monkeypatch, failed_evaluation):
    pipeline, _ = parent_pipeline(tmp_path, monkeypatch)
    child = pipeline.dependency_pipelines["child"]
    store = ParameterStore(PREFIX, client=MemoryS3())
    events = []
    registered = []

    def register(requirement, binding, uri):
        name = requirement.definition["algorithm_name"]
        assert (name, "evaluate") in events
        assert store.inspect(uri).bind(requirement) == binding
        registered.append(name)

    for node in (pipeline, child):
        node.algorithm_definition["test_data_prefix"] = f"{node.algorithm_name}-test"
        node.execute_performance_test = False
        monkeypatch.setattr(node, "_step_encode", lambda result: None)
        monkeypatch.setattr(node, "test_data_paths", lambda: ["test-input"])
        monkeypatch.setattr(node, "_step_predict", lambda *args: None)
        monkeypatch.setattr(node, "_step_encode_test_data", lambda *args: None)
        monkeypatch.setattr(node, "_step_execute_audit", lambda *args: None)

        def train(result, current=node):
            events.append((current.algorithm_name, "train"))
            if current is pipeline:
                assert store.resolve(ParameterRequirement(child.algorithm_definition, DAY)) is not None
            path = Path(current.parameter_file_path())
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(current.algorithm_name.encode())

        def evaluate(result, enabled, current=node):
            assert enabled
            events.append((current.algorithm_name, "evaluate"))
            if current.algorithm_name == failed_evaluation:
                raise RuntimeError(f"{current.algorithm_name} evaluation failed")

        monkeypatch.setattr(node, "_step_train", train)
        monkeypatch.setattr(node, "_step_evaluate", evaluate)

    initial = make_plan(pipeline, None, produce_child=True)
    plan = TrainingJobPlan(
        initial.root,
        initial.training_cutoff_time,
        initial.parameter_store,
        initial.definitions,
        {path: ProducedParameter(item.parameter_id, True) for path, item in initial.produce.items()},
        initial.data_environment,
    )
    execution = TrainingExecution(pipeline, plan, store, register_output=register)
    if failed_evaluation:
        with pytest.raises(RuntimeError, match=f"{failed_evaluation} evaluation failed"):
            pipeline.run_all(target=execution.target(pipeline), materialize_parameter_package=False)
    else:
        pipeline.run_all(target=execution.target(pipeline), materialize_parameter_package=False)
    child_binding = store.resolve(ParameterRequirement(child.algorithm_definition, DAY))
    if failed_evaluation == "child":
        assert child_binding is None
        assert events == [("child", "train"), ("child", "evaluate")]
    else:
        assert child_binding.parameter_id == "training_cutoff_time_20000916T000000Z-C43"
        assert events == [("child", "train"), ("child", "evaluate"), ("parent", "train"), ("parent", "evaluate")]
    parent_requirement = ParameterRequirement(
        pipeline.algorithm_definition, DAY, {"child": ParameterRequirement(child.algorithm_definition, DAY)}
    )
    assert (store.resolve(parent_requirement) is not None) == (failed_evaluation is None)
    assert set(registered) == (
        set() if failed_evaluation == "child" else {"child"} if failed_evaluation == "parent" else {"child", "parent"}
    )


@pytest.mark.parametrize("conflict", [False, True])
def test_multipart_publication_has_conditional_commit_and_abort(tmp_path, conflict):
    class MultipartS3(MemoryS3):
        def __init__(self):
            super().__init__()
            self.parts = []
            self.aborted = False

        def create_multipart_upload(self, *, Bucket, Key):
            return {"UploadId": "upload1"}

        def upload_part(self, *, Bucket, Key, UploadId, PartNumber, Body):
            assert UploadId == "upload1"
            assert PartNumber == len(self.parts) + 1
            self.parts.append(Body)
            return {"ETag": f"part-{PartNumber}"}

        def complete_multipart_upload(self, *, Bucket, Key, UploadId, MultipartUpload, IfNoneMatch):
            assert IfNoneMatch == "*"
            assert len(MultipartUpload["Parts"]) == 2
            if conflict:
                self.objects[Key] = (b"existing unrelated object", {})
                raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "CompleteMultipartUpload")
            self.objects[Key] = (b"".join(self.parts), {})

        def abort_multipart_upload(self, **_):
            self.aborted = True

    client = MultipartS3()
    store = ParameterStore(PREFIX, client=client)
    expected = definition("child")
    path = archive(tmp_path, expected, model=b"x" * (65 * 1024 * 1024))
    requirement = ParameterRequirement(expected, DAY)
    if conflict:
        with pytest.raises(zipfile.BadZipFile):
            store.publish(path, requirement)
        assert client.aborted
    else:
        assert store.publish(path, requirement).parameter_id == "training_cutoff_time_20000916T000000Z-C42"
        assert not client.aborted


def test_cli_prepares_parameter_reuse_without_scheduler_or_definition_mutation(tmp_path, monkeypatch):
    pipeline, child_definition = parent_pipeline(tmp_path, monkeypatch)
    store = ParameterStore(PREFIX, client=MemoryS3())
    binding = store.publish(archive(tmp_path, child_definition), ParameterRequirement(child_definition, DAY))
    definition_jar(tmp_path / "algo.jar", pipeline.algorithm_definition, child_definition)
    monkeypatch.setattr(hv_config, "try_load_config", lambda: {})
    monkeypatch.setattr("boto3.Session", lambda **_: MagicMock())
    monkeypatch.setattr("hotvect.parameter_store.ParameterStore", lambda *_, **__: store)
    factory = MagicMock(return_value=pipeline)
    monkeypatch.setattr("hotvect.pyhotvect.AlgorithmPipeline", factory)
    monkeypatch.setattr(pipeline, "run_all", MagicMock())
    command = cli_train.TrainCommand()
    parser = argparse.ArgumentParser()
    command.add_arguments(parser)
    args = parser.parse_args(
        [
            "--algorithm-name",
            "parent",
            "--training-cutoff-time",
            DAY.isoformat(),
            "--parameter-store",
            PREFIX,
            "--algorithm-jar",
            str(tmp_path / "algo.jar"),
            "--data-base-dir",
            str(tmp_path / "data"),
            "--output-base-dir",
            str(tmp_path / "output"),
        ]
    )
    command.execute(args)
    execution = pipeline.algorithm_pipeline_context.training_execution
    assert set(execution.plan.produce) == {"parent@1.0.0"}
    assert "bindings" not in execution.plan.to_dict()
    execution.prepare()
    assert execution.binding(pipeline.dependency_pipelines["child"]) == binding
    assert "with_parameter" not in json.dumps(pipeline.algorithm_definition)
    pipeline.run_all.assert_called_once_with()


@pytest.mark.parametrize("worker_registration", [False, True])
def test_sagemaker_payload_roundtrip_preserves_execution_plan(tmp_path, monkeypatch, worker_registration):
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder, SagemakerTrainingExecutor

    pipeline, child_definition = parent_pipeline(tmp_path, monkeypatch)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "algo.jar").write_bytes(b"exact-algorithm-jar")
    store = ParameterStore(PREFIX, client=MemoryS3())
    binding = store.publish(archive(tmp_path, child_definition), ParameterRequirement(child_definition, DAY))
    plan = make_plan(pipeline, binding)
    TrainingExecution(pipeline, plan, store)
    pipeline.run_target = plan.target(plan.root)
    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor.algorithm_pipeline = pipeline
    executor._s3_client = MagicMock()
    executor._partition_cache_channel_names_by_root = {}
    executor._build_pipeline_benchmark_contract = lambda: {}
    executor.training_job_definition = {"HyperParameters": {"s3_uri_metadata": "s3://test/job/metadata"}}
    executor._add_s3_uri_predict_parameters_zip()
    assert "s3_uri_predict_parameters_zip" not in executor.hyperparameters
    executor._add_algorithm_pipeline_as_hyperparameter()
    payload = json.loads(executor._s3_client.put_object.call_args.kwargs["Body"])
    assert set(payload) == {"params", "context", "execution_plan"}
    assert payload["params"]["parameter_version"] == plan.produce[plan.root].parameter_id
    assert payload["params"]["run_target"] == plan.target(plan.root)
    assert "training_cutoff_time_20000916T000000Z-C42" not in json.dumps(payload)
    assert "sha256" not in json.dumps(payload)
    assert "algorithm_jar_sha256" not in executor.hyperparameters
    assert TrainingJobPlan.from_dict(payload["execution_plan"]) == plan
    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder._s3_client = store.client
    mounts = mount_parameter_channels(store.client, plan.parameter_input_channels(store.client), tmp_path / "mounts")
    rebuilder.sagemaker_env = MagicMock(
        hyperparameters={
            "s3_uri_algorithm_jar": "s3://test/algo.jar",
        }
    )
    registrar = MagicMock()
    registrar_factory = MagicMock(return_value=registrar)
    client_factory = MagicMock()
    auth_factory = MagicMock()
    monkeypatch.setattr("hotvect.schedule.aws.EmsOutputRegistrar", registrar_factory)
    monkeypatch.setattr("hotvect.experiment_management.ExperimentManagementClient", client_factory)
    monkeypatch.setattr("hotvect.experiment_management.SecretsManagerAuth", auth_factory)
    if worker_registration:
        rebuilder.sagemaker_env.hyperparameters.update(
            ems_uri="https://ems.invalid", ems_token_secret_id="dev/ems/token"
        )
    monkeypatch.setattr(rebuilder, "_download_algorithm_jar", lambda *_: None)
    monkeypatch.setattr(rebuilder, "_get_algorithm_definition", lambda *_: pipeline.algorithm_definition)
    monkeypatch.setattr(rebuilder, "_load_algorithm_pipeline_hyperparameter", lambda: payload)
    monkeypatch.setattr(
        rebuilder,
        "_rebuild_algorithm_pipeline_context",
        lambda *_: pipeline.algorithm_pipeline_context._replace(training_execution=None, input_data_channels=mounts),
    )
    rebuilt = rebuilder.rebuild_algorithm_pipeline()
    assert rebuilt.algorithm_pipeline_context.training_execution.plan == plan
    rebuilt.algorithm_pipeline_context.training_execution.prepare()
    execution = rebuilt.algorithm_pipeline_context.training_execution
    assert not execution.plan.initial_training
    if worker_registration:
        auth_factory.assert_called_once_with("dev/ems/token")
        client_factory.assert_called_once_with(base_url="https://ems.invalid", auth=auth_factory.return_value)
        registrar_factory.assert_called_once_with(client_factory.return_value)
        assert execution.register_output is registrar
    else:
        registrar_factory.assert_not_called()
        assert execution.register_output is None
    assert rebuilt.dependency_pipelines["child"].parameter_version == binding.parameter_id
    assert rebuilt.algorithm_definition == pipeline.algorithm_definition
    rebuilder.algorithm_pipeline = rebuilt
    rebuilder.sagemaker_env.hyperparameters["should_update_ems_parameter"] = True
    with pytest.raises(ValueError, match="combined ZIP/EMS"):
        rebuilder._check_parameter_publication_is_supported()
