"""Exercise admission from local JARs without an Airflow or cloud integration."""

import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock

import pytest

from hotvect.algorithm_inspection import inspect_algorithms
from hotvect.experiment_management.algorithm_definitions import bundled_definitions
from hotvect.input_revisions import Generation, InputWindow, SourcePartition
from hotvect.parameter_store import ParameterStore, same_requirement
from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext
from hotvect.sagemaker.execution import SagemakerTrainingExecutor
from hotvect.schedule.admission import discover_committed_targets, freeze_preparation, requires_parameters
from hotvect.schedule.inputs import observe_ready_inputs
from hotvect.test.unit.test_training_coordinator import NOW, Store
from hotvect.test.unit.test_training_execution import MemoryS3, add_object, archive
from hotvect.training.execution import TrainingExecution, TrainingJobPlan, walk_pipeline
from hotvect.training.sources import CommittedInputs


def definition(name, **extra):
    return {
        "algorithm_name": name,
        "algorithm_version": "1.0.0",
        "hotvect_version": "11.0.3",
        "training_container": "example-image",
        "algorithm_factory_classname": "example.Factory",
        "training": {"command": "train"},
        "train_data_prefix": name + "-data",
        "number_of_training_days": 1,
        **extra,
    }


def jar(*definitions):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for item in definitions:
            archive.writestr(item["algorithm_name"] + "-algorithm-definition.json", json.dumps(item))
    return stream.getvalue()


@pytest.mark.parametrize(
    "kind,required",
    [
        ("parameterless", False),
        ("trained", True),
        ("state", True),
        ("private-child", True),
        ("shared-child", True),
    ],
)
def test_requires_parameters_includes_owned_children(kind, required):
    root = {
        "algorithm_name": "parent",
        "algorithm_version": "1.0.0",
        "hotvect_version": "11.0.3",
        "algorithm_factory_classname": "example.Factory",
        "training_container": "example-image",
    }
    if kind == "trained":
        root.update(definition("parent"))
    elif kind == "state":
        del root["algorithm_factory_classname"]
        root["snapshot_generator_factory_classname"] = "example.Generator"
    elif kind == "private-child":
        root["dependencies"] = {"child": {}}
    elif kind == "shared-child":
        root["dependencies"] = {"child@1.0.0": {"scope": "shared"}}
    registry = Registry({"s3://test/parent.jar": jar(root, definition("child"))})
    registry.artifacts["s3://test/child.jar"] = jar(definition("child"))

    def inspect(identity):
        with inspect_algorithms(
            providers={identity: "s3://test/parent.jar"},
            training_cutoff_time=NOW.date(),
            data_environment="test",
            definitions=registry.published,
            resolve_algorithm=registry.resolve,
        ) as graph:
            return requires_parameters(graph[identity].pipeline)

    assert inspect("parent@1.0.0") is required
    if kind == "shared-child":
        assert registry.lookups == [("child", "1.0.0")]
        assert registry.reads == ["s3://test/parent.jar", "s3://test/child.jar"]
    with pytest.raises(ValueError, match="identity differs from its JAR"):
        inspect("parent@2.0.0")


class Registry:
    def __init__(self, artifacts):
        self.artifacts = artifacts
        self.downloads = []
        self.reads = []
        self.lookups = []

    def resolve(self, name, version):
        self.lookups.append((name, version))
        return SimpleNamespace(
            algorithm_name=name,
            algorithm_version=version,
            state="ACTIVE",
            parameter_mode="REQUIRED",
            absolute_s3_jar_path=f"s3://test/{name}.jar",
        )

    def download(self, uri, destination):
        self.downloads.append(uri)
        destination.write_bytes(self.artifacts[uri])

    def published(self, identity, uri):
        self.reads.append(uri)
        with zipfile.ZipFile(io.BytesIO(self.artifacts[uri])) as archive:
            return bundled_definitions(archive, identity.split("@", 1)[0])

    def definitions(self, algorithm):
        with zipfile.ZipFile(io.BytesIO(self.artifacts[algorithm.absolute_s3_jar_path])) as archive:
            return bundled_definitions(archive, algorithm.algorithm_name)

    def pipeline(self, directory, name, training_cutoff_time=NOW.date()):
        """Build the pipeline a worker runs from the registered JAR."""
        path = directory / f"{name}.jar"
        path.write_bytes(self.artifacts[f"s3://test/{name}.jar"])
        return AlgorithmPipeline(
            AlgorithmPipelineContext(path, directory / "data", directory / "metadata", directory / "output"),
            name,
            training_cutoff_time,
            evaluation_func=None,
            data_environment="test",
            execute_performance_test=False,
        )


def freeze(registry, name, **options):
    spec = {
        "training_cutoff_time": NOW.isoformat(),
        "algorithm": name + "@1.0.0",
    }
    return freeze_preparation(
        spec=spec,
        algorithm=registry.resolve(name, "1.0.0"),
        resolve_algorithm=registry.resolve,
        algorithm_definitions=registry.definitions,
        execution_profile=lambda algorithm, definition: {"executor": "local"},
        data_environment="test",
        store=Store(),
        source_inputs=options.pop("source_inputs", CommittedInputs(MemoryS3(), data_environment="test")),
        **options,
    )


def test_shared_implementation_comes_from_independent_registration_and_is_frozen_once():
    child = scheduled_definition("child", algorithm_parameters={"source": "registered"})
    bundled = scheduled_definition("child", algorithm_parameters={"source": "wrong bundle"})
    parent = scheduled_definition("parent", dependencies={"child@1.0.0": {"scope": "shared"}})
    other = scheduled_definition("other", dependencies={"child@1.0.0": {"scope": "shared"}})
    registry = Registry(
        {
            "s3://test/parent.jar": jar(parent, bundled),
            "s3://test/other.jar": jar(other, bundled),
            "s3://test/child.jar": jar(child),
        }
    )
    prepared = freeze(registry, "parent")
    first, second = "parent@1.0.0/child", "other@1.0.0/child"
    assert prepared.nodes[first].definition == child
    assert registry.lookups.count(("child", "1.0.0")) == 1
    other_prepared = freeze(registry, "other")
    assert same_requirement(prepared.requirement(first), other_prepared.requirement(second))
    assert prepared.nodes[first].provider == "s3://test/child.jar"
    assert prepared.ready_jobs(ready_inputs=set(prepared.nodes), running=set(), attempt_id="first") == []


def test_missing_independent_provider_cannot_use_the_bundled_copy():
    registry = Registry(
        {
            "s3://test/parent.jar": jar(
                scheduled_definition("parent", dependencies={"child@1.0.0": {"scope": "shared"}}),
                scheduled_definition("child"),
            ),
        }
    )
    with pytest.raises(KeyError, match="child.jar"):
        freeze(registry, "parent")


def scheduled_definition(name="parent", **extra):
    return definition(
        name,
        hotvect_version="12.0.0",
        train_data_spec={
            "data_prefix": "events",
            "window": "PT5M",
            "lag": "PT0S",
            "partition_duration": "PT5M",
            "uri": {"test": "s3://test/events/"},
        },
        parameter_updates={"snapshot_interval": "PT5M"},
        **extra,
    )


@pytest.mark.parametrize("initial_training", [False, True])
def test_daily_parent_binds_the_latest_due_weekly_shared_snapshot(tmp_path, initial_training):
    child = scheduled_definition("child")
    child["train_data_spec"].update(window="P14D", lag="P1D", partition_duration="P1D")
    child["parameter_updates"] = {"snapshot_interval": "P7D"}
    parent = scheduled_definition("parent")
    parent["train_data_spec"].update(window="P1D", lag="P1D", partition_duration="P1D")
    parent["parameter_updates"] = {"snapshot_interval": "P1D"}
    parent["dependencies"] = {"child@1.0.0": {"scope": "shared"}}
    client = MemoryS3()
    inputs = CommittedInputs(client, data_environment="test")
    store = ParameterStore("s3://test/final/", client=client)
    first_week = datetime(2000, 9, 14, tzinfo=timezone.utc)
    parameter_ids = {}
    published_keys = {}
    for target in (first_week, first_week + timedelta(days=7)):
        parameter_id = f"{target.strftime('training_cutoff_time_%Y%m%dT%H%M%SZ')}-weekly"
        generation = inputs.selection(child, target)
        artifact = archive(tmp_path, child, parameter_id=parameter_id, generation=generation)
        published_keys[target] = add_object(client, artifact, "child", parameter_id)
        parameter_ids[target] = parameter_id

    registry = Registry({"s3://test/parent.jar": jar(parent), "s3://test/child.jar": jar(child)})

    def prepare(target):
        return freeze_preparation(
            spec={
                "training_cutoff_time": target.isoformat(),
                "algorithm": "parent@1.0.0",
            },
            algorithm=registry.resolve("parent", "1.0.0"),
            resolve_algorithm=registry.resolve,
            store=store,
            algorithm_definitions=registry.definitions,
            execution_profile=lambda algorithm, definition: {"executor": "local"},
            data_environment="test",
            source_inputs=inputs,
            initial_training=initial_training,
        )

    for target, expected_child_target in (
        (first_week, first_week),
        (first_week + timedelta(days=1), first_week),
        (first_week + timedelta(days=6), first_week),
        (first_week + timedelta(days=7), first_week + timedelta(days=7)),
    ):
        prepared = prepare(target)
        child_path = "parent@1.0.0/child"
        assert prepared.nodes[child_path].generation.training_cutoff_time == expected_child_target
        assert prepared.bindings[child_path].parameter_id == parameter_ids[expected_child_target]
        [(plan, _)] = prepared.ready_jobs(ready_inputs=set(prepared.nodes), running=set(), attempt_id="one")
        assert set(plan.produce) == {"parent@1.0.0"}
        assert "bindings" not in plan.to_dict()
        assert plan.generations[child_path].training_cutoff_time == expected_child_target

    next_week = first_week + timedelta(days=7)
    del client.objects[published_keys[next_week]]
    prepared = prepare(next_week)
    assert child_path not in prepared.bindings
    assert child_path in prepared.blocked
    assert prepared.ready_jobs(ready_inputs=set(prepared.nodes), running=set(), attempt_id="waiting") == []


def generation(uri="s3://test/events/dt=2000-09-16/hour=05/minute=55/"):
    partition = SourcePartition("train", NOW - timedelta(minutes=5), uri)
    window = InputWindow(NOW - timedelta(minutes=5), NOW, (partition,), "train", "s3://test/events/")
    return Generation(NOW, "snapshot", {"train": window})


class Inputs:
    def __init__(self, selected=None):
        self.selected = selected or generation()
        self.validated = []

    def opportunities(self, definition, *, until, latest_only=False, published_snapshot=None):
        return [self.selected]

    def patch_opportunities(self, definition, *, until):
        return []

    def selection(self, definition, boundary, **kwargs):
        assert boundary == NOW
        return self.selected

    def validate_generation(self, definition, selected):
        self.validated.append(selected)
        if selected != self.selected:
            raise ValueError("changed selection")
        return selected


@pytest.mark.parametrize(
    "version,owned",
    [
        ("11.0.3", False),
        ("11.9.0rc1", False),
        ("12.0.0", True),
        ("12.0.0rc1", True),
        ("13.0.0", True),
        ("99.0.0", True),
        (None, False),
    ],
)
def test_tick_ownership_uses_declared_hotvect_major_before_source_discovery(version, owned):
    from unittest.mock import Mock

    configured = scheduled_definition()
    configured["training_container"] = "example:99.0.0"
    if version is None:
        del configured["hotvect_version"]
    else:
        configured["hotvect_version"] = version
    registry = Registry({"s3://test/parent.jar": jar(configured)})
    inputs = Mock()
    inputs.opportunities.return_value = [generation()]
    inputs.patch_opportunities.return_value = []

    requests = list(
        discover_committed_targets(
            algorithms=[registry.resolve("parent", "1.0.0")],
            algorithm_definitions=registry.definitions,
            source_inputs=inputs,
            parameter_store=ParameterStore("s3://test/final", client=MemoryS3()),
            until=NOW,
        )
    )

    assert requests == ([{"algorithm": "parent@1.0.0", "training_cutoff_time": NOW.isoformat()}] if owned else [])
    assert inputs.opportunities.call_count == int(owned)
    if not owned:
        inputs.patch_opportunities.assert_not_called()


@pytest.mark.parametrize("version", ["invalid", "", None])
def test_tick_rejects_malformed_version_without_inspecting_source_inputs(version):
    from unittest.mock import Mock

    configured = scheduled_definition()
    configured["hotvect_version"] = version
    registry = Registry({"s3://test/parent.jar": jar(configured)})
    inputs = Mock()

    with pytest.raises(ExceptionGroup, match="Cannot discover some training targets") as raised:
        list(
            discover_committed_targets(
                algorithms=[registry.resolve("parent", "1.0.0")],
                algorithm_definitions=registry.definitions,
                source_inputs=inputs,
                parameter_store=ParameterStore("s3://test/final", client=MemoryS3()),
                until=NOW,
            )
        )

    assert raised.value.exceptions[0].__notes__ == ["Discovering parent@1.0.0"]
    inputs.opportunities.assert_not_called()
    inputs.patch_opportunities.assert_not_called()


@pytest.mark.parametrize("legacy_generator", [False, True])
def test_tick_discovers_new_targets_in_a_mixed_legacy_inventory(legacy_generator):
    from unittest.mock import Mock

    legacy, current = scheduled_definition("legacy"), scheduled_definition("current")
    legacy["hotvect_version"] = "11.0.3"
    legacy["train_data_spec"]["s3_uri"] = legacy["train_data_spec"].pop("uri")
    if legacy_generator:
        del legacy["algorithm_factory_classname"]
        legacy["generator_factory_classname"] = "example.LegacyGenerator"
    registry = Registry({"s3://test/legacy.jar": jar(legacy), "s3://test/current.jar": jar(current)})
    inputs = Mock()
    inputs.opportunities.return_value = [generation()]
    inputs.patch_opportunities.return_value = []

    requests = list(
        discover_committed_targets(
            algorithms=[registry.resolve("legacy", "1.0.0"), registry.resolve("current", "1.0.0")],
            algorithm_definitions=registry.definitions,
            source_inputs=inputs,
            parameter_store=ParameterStore("s3://test/final", client=MemoryS3()),
            until=NOW,
        )
    )

    assert requests == [{"algorithm": "current@1.0.0", "training_cutoff_time": NOW.isoformat()}]
    inputs.opportunities.assert_called_once_with(current, until=NOW, latest_only=True, published_snapshot=ANY)


def test_discovery_reads_registered_definitions_and_leaves_unregistered_records_to_legacy(caplog):
    registry = Registry(
        {
            "s3://test/first.jar": jar(scheduled_definition("first")),
            "s3://test/second.jar": jar(scheduled_definition("second")),
        }
    )

    def definitions(algorithm):
        if algorithm.algorithm_name == "broken":
            raise ValueError("EMS unavailable")
        if algorithm.algorithm_name == "legacy":
            return None
        return registry.definitions(algorithm)

    algorithms = [registry.resolve(name, "1.0.0") for name in ("broken", "legacy", "first", "second")]
    collected = []
    with caplog.at_level("INFO"), pytest.raises(ExceptionGroup, match="Cannot discover some training targets"):
        for item in discover_committed_targets(
            algorithms=algorithms,
            algorithm_definitions=definitions,
            source_inputs=Inputs(),
            parameter_store=ParameterStore("s3://test/final", client=MemoryS3()),
            until=NOW,
        ):
            collected.append(item)

    assert [item["algorithm"] for item in collected] == ["first@1.0.0", "second@1.0.0"]
    assert "Leaving legacy@1.0.0 to legacy Airflow training: no definitions registered in EMS" in caplog.text
    assert registry.downloads == []


def test_algorithms_sharing_a_jar_keep_independent_definitions_and_training():
    child = scheduled_definition("child")
    parent = scheduled_definition("parent", dependencies={"child@1.0.0": {"scope": "shared"}})
    registry = Registry({"s3://test/parent.jar": jar(parent, child)})
    resolve = registry.resolve

    def resolve_registered(name, version):
        algorithm = resolve(name, version)
        algorithm.absolute_s3_jar_path = "s3://test/parent.jar"
        return algorithm

    registry.resolve = resolve_registered
    assert registry.definitions(registry.resolve("parent", "1.0.0")) == {"parent": parent}

    prepared = freeze(registry, "parent", initial_training=True)
    node = prepared.nodes["parent@1.0.0/child"]
    assert node.definition == child
    assert node.provider == "s3://test/parent.jar"
    assert not node.package_training
    assert not prepared.can_produce("parent@1.0.0/child")


def test_freeze_accepts_null_dependencies_in_registered_definition():
    parent = scheduled_definition(dependencies=None)
    registry = Registry({"s3://test/parent.jar": jar(parent)})

    prepared = freeze(registry, "parent")

    assert set(prepared.nodes) == {"parent@1.0.0"}


def test_freeze_requires_registered_definitions():
    registry = Registry({"s3://test/parent.jar": jar(scheduled_definition("parent"))})
    with pytest.raises(ValueError, match="EMS has no definitions for parent@1.0.0"):
        freeze_preparation(
            spec={"training_cutoff_time": NOW.isoformat(), "algorithm": "parent@1.0.0"},
            algorithm=registry.resolve("parent", "1.0.0"),
            resolve_algorithm=registry.resolve,
            store=Store(),
            algorithm_definitions=lambda algorithm: None,
            execution_profile=lambda algorithm, definition: {"executor": "local"},
            data_environment="test",
            source_inputs=CommittedInputs(MemoryS3(), data_environment="test"),
        )


def test_discovery_latest_only_false_streams_iter_opportunities_lazily():
    registry = Registry({"s3://test/parent.jar": jar(scheduled_definition("parent"))})
    pulled = []

    class StreamingInputs:
        def iter_opportunities(self, definition, *, until):
            for offset in (0, 5, 10):
                pulled.append(offset)
                cutoff = until - timedelta(minutes=offset)
                yield Generation(cutoff, "snapshot", {})

    stream = discover_committed_targets(
        algorithms=[registry.resolve("parent", "1.0.0")],
        algorithm_definitions=registry.definitions,
        source_inputs=StreamingInputs(),
        parameter_store=ParameterStore("s3://test/final", client=MemoryS3()),
        until=NOW,
        latest_only=False,
    )
    first = next(stream)
    stream.close()
    assert first == {"algorithm": "parent@1.0.0", "training_cutoff_time": NOW.isoformat()}
    assert pulled == [0]


def test_discovery_and_input_readiness_freeze_the_exact_committed_selection():
    inputs = Inputs()
    registry = Registry({"s3://test/parent.jar": jar(scheduled_definition())})
    algorithm = registry.resolve("parent", "1.0.0")

    def discover():
        return list(
            discover_committed_targets(
                algorithms=[algorithm],
                algorithm_definitions=registry.definitions,
                source_inputs=inputs,
                parameter_store=ParameterStore("s3://test/final", client=MemoryS3()),
                until=NOW,
            )
        )

    [before] = discover()
    assert before == {"algorithm": "parent@1.0.0", "training_cutoff_time": NOW.isoformat()}
    assert discover() == [before]
    prepared = freeze(registry, "parent", source_inputs=inputs)
    ready = observe_ready_inputs(prepared, source_inputs=inputs, parameter_store=Store()).ready
    assert ready == {"parent@1.0.0"}
    assert prepared.nodes["parent@1.0.0"].generation == generation()
    inputs.selected = generation("s3://test/events/dt=2000-09-16/hour=00/minute=00-corrected/")
    with pytest.raises(ValueError, match="changed selection"):
        observe_ready_inputs(prepared, source_inputs=inputs, parameter_store=Store())


def test_discovery_includes_all_patch_targets_without_published_predecessors():
    configured = scheduled_definition()
    del configured["training"], configured["number_of_training_days"]
    configured["source_data"] = {"train": configured.pop("train_data_spec")}
    configured["snapshot_generator_factory_classname"] = "example.Generator"
    configured["patch_generator_factory_classname"] = "example.PatchGenerator"
    configured["parameter_updates"]["patch_interval"] = "PT5M"
    registry = Registry({"s3://test/parent.jar": jar(configured)})
    inputs = Inputs()
    inputs.patch_opportunities = lambda *args, **kwargs: [
        Generation(
            NOW - timedelta(minutes=5 * offset),
            "patch",
            generation().inputs,
            base_training_cutoff_time=NOW - timedelta(minutes=5 * (offset + 1)),
        )
        for offset in range(10)
    ]
    found = list(
        discover_committed_targets(
            algorithms=[registry.resolve("parent", "1.0.0")],
            algorithm_definitions=registry.definitions,
            source_inputs=inputs,
            parameter_store=ParameterStore("s3://test/final", client=MemoryS3()),
            until=NOW,
        )
    )
    assert len(found) == 11
    assert len([item for item in found if "base_training_cutoff_time" in item]) == 10
    assert {item["training_cutoff_time"] for item in found if "base_training_cutoff_time" in item} == {
        (NOW - timedelta(minutes=5 * offset)).isoformat() for offset in range(10)
    }


def test_history_requiring_patches_are_discovered_only_after_their_base_is_published():
    configured = scheduled_definition()
    del configured["training"], configured["number_of_training_days"]
    configured["source_data"] = {"train": configured.pop("train_data_spec")}
    configured["snapshot_generator_factory_classname"] = "example.Generator"
    configured["patch_generator_factory_classname"] = "example.PatchGenerator"
    configured["parameter_updates"]["patch_interval"] = "PT5M"
    configured["patch_requires_parameter_history"] = True
    registry = Registry({"s3://test/parent.jar": jar(configured)})
    snapshot_cutoff = NOW - timedelta(minutes=15)
    patches = [
        Generation(
            snapshot_cutoff + timedelta(minutes=5 * offset),
            "patch",
            generation().inputs,
            base_training_cutoff_time=snapshot_cutoff + timedelta(minutes=5 * (offset - 1)),
        )
        for offset in (1, 2, 3)
    ]
    inputs = Inputs(selected=Generation(snapshot_cutoff, "snapshot", generation().inputs))
    inputs.patch_opportunities = lambda *args, **kwargs: patches
    client = MemoryS3()
    store = ParameterStore("s3://test/final", client=client)
    store.latest_snapshot_cutoff = lambda definition, *, until: snapshot_cutoff

    def publish(cutoff, artifact_type):
        parameter_id = f"training_cutoff_time_{cutoff.strftime('%Y%m%dT%H%M%SZ')}-test"
        key = f"{store.key}parent/1.0.0/{parameter_id}/{parameter_id}-{artifact_type}.zip"
        client.objects[key] = (b"", {})

    def discover():
        return list(
            discover_committed_targets(
                algorithms=[registry.resolve("parent", "1.0.0")],
                algorithm_definitions=registry.definitions,
                source_inputs=inputs,
                parameter_store=store,
                until=NOW,
            )
        )

    publish(snapshot_cutoff, "snapshot")
    first = discover()
    assert [item["training_cutoff_time"] for item in first if "base_training_cutoff_time" in item] == [
        patches[0].training_cutoff_time.isoformat()
    ]

    publish(patches[0].training_cutoff_time, "patch")
    second = discover()
    assert [item["training_cutoff_time"] for item in second if "base_training_cutoff_time" in item] == [
        patches[0].training_cutoff_time.isoformat(),
        patches[1].training_cutoff_time.isoformat(),
    ]


@pytest.mark.parametrize("initial_training", [False, True])
@pytest.mark.parametrize("repeated_rule", [False, True])
def test_parameterless_private_dependency_needs_no_input_window(initial_training, repeated_rule):
    parent = scheduled_definition("parent", dependencies={"rule": {}})
    rule = {
        "algorithm_name": "rule",
        "algorithm_version": "1.0.0",
        "hotvect_version": "12.0.0",
        "algorithm_factory_classname": "example.RuleFactory",
    }
    definitions = [parent, rule]
    if repeated_rule:
        parent["dependencies"]["model"] = {}
        definitions.append(scheduled_definition("model", dependencies={"rule": {}}))
    registry = Registry({"s3://test/parent.jar": jar(*definitions)})
    s3 = MemoryS3()
    inputs = CommittedInputs(s3, data_environment="test")
    prepared = freeze(registry, "parent", source_inputs=inputs, initial_training=initial_training)
    waiting = observe_ready_inputs(prepared, source_inputs=inputs, parameter_store=Store())
    assert waiting.ready == {path for path in prepared.nodes if path.endswith("/rule")}
    assert prepared.ready_jobs(ready_inputs=waiting.ready, running=set(), attempt_id="waiting") == []
    s3.objects["events/" + (NOW - timedelta(minutes=5)).strftime("dt=%Y-%m-%d/hour=%H/minute=%M/_SUCCESS")] = (
        b"",
        {},
    )
    readiness = observe_ready_inputs(
        prepared, source_inputs=CommittedInputs(s3, data_environment="test"), parameter_store=Store()
    )
    assert readiness.blocked == {}
    assert readiness.ready == set(prepared.nodes)
    [(plan, _)] = prepared.ready_jobs(ready_inputs=readiness.ready, running=set(), attempt_id="first")
    assert plan.generations["parent@1.0.0/rule"] == Generation(NOW, "snapshot", {})
    assert len(plan.produce) == (3 if repeated_rule else 2)
    assert sum(path.endswith("/rule") for path in plan.produce) == 1


def test_scheduled_private_child_can_start_before_parent_inputs_exist():
    parent, child = scheduled_definition(), scheduled_definition("child")
    parent["dependencies"] = {"child": {}}
    child["train_data_spec"]["uri"] = {"test": "s3://test/child-events/"}
    registry = Registry({"s3://test/parent.jar": jar(parent, child)})
    s3 = MemoryS3()
    label = NOW - timedelta(minutes=5)
    s3.objects["child-events/" + label.strftime("dt=%Y-%m-%d/hour=%H/minute=%M/_SUCCESS")] = (b"", {})
    inputs = CommittedInputs(s3, data_environment="test")
    [request] = discover_committed_targets(
        algorithms=[registry.resolve("parent", "1.0.0")],
        algorithm_definitions=registry.definitions,
        source_inputs=inputs,
        parameter_store=ParameterStore("s3://test/final", client=MemoryS3()),
        until=NOW,
    )
    assert request["training_cutoff_time"] == NOW.isoformat()
    prepared = freeze(registry, "parent", source_inputs=inputs)
    ready = observe_ready_inputs(prepared, source_inputs=inputs, parameter_store=Store()).ready
    assert ready == {"parent@1.0.0/child"}
    [(plan, _)] = prepared.ready_jobs(ready_inputs=ready, running=set(), attempt_id="early")
    assert set(plan.produce) == {"parent@1.0.0/child"}


@pytest.mark.parametrize("placement", ["root", "private"])
def test_generator_admission_uses_the_same_derived_target_in_every_placement(placement):
    generator = {
        "algorithm_name": "state",
        "hotvect_version": "12.2.0",
        "algorithm_version": "1.0.0",
        "snapshot_generator_factory_classname": "example.Generator",
        "source_data": {"events": scheduled_definition()["train_data_spec"]},
        "parameter_updates": {"snapshot_interval": "PT5M"},
        "training_container": "example-image",
    }
    parent = scheduled_definition(
        "parent",
        test_data_spec={
            "data_prefix": "parent-test",
            "window": "PT5M",
            "lag": "PT0S",
            "partition_duration": "PT5M",
            "uri": {"test": "s3://test/parent-test/"},
        },
        dependencies={"state": {}},
    )
    registry = Registry({"s3://test/state.jar": jar(generator), "s3://test/parent.jar": jar(parent, generator)})
    name = "state" if placement == "root" else "parent"
    prepared = freeze(registry, name)
    jobs = prepared.ready_jobs(ready_inputs=set(prepared.nodes), running=set(), attempt_id="one")
    assert jobs
    for plan, _ in jobs:
        generator_path = next(path for path, item in plan.definitions.items() if item["algorithm_name"] == "state")
        assert generator_path in plan.produce
        assert plan.target(generator_path) == "parameters"
        expected_root_target = "evaluate" if plan.definitions[plan.root]["algorithm_name"] == "parent" else "parameters"
        with inspect_algorithms(
            providers={f"{name}@1.0.0": f"s3://test/{name}.jar"},
            resolve_algorithm=registry.resolve,
            definitions=registry.published,
            training_cutoff_time=NOW.date(),
            data_environment="test",
        ) as graph:
            pipeline = dict(walk_pipeline(graph[f"{name}@1.0.0"].pipeline))[plan.root]
            TrainingExecution(pipeline, plan, ParameterStore(prepared.parameter_store, client=MemoryS3()))
            pipeline.run_target = plan.target(plan.root)
            executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
            executor.algorithm_pipeline = pipeline
            executor._s3_client = MagicMock()
            executor._partition_cache_channel_names_by_root = {}
            executor._build_pipeline_benchmark_contract = lambda: {}
            executor.training_job_definition = {"HyperParameters": {"s3_uri_metadata": "s3://test/job/metadata"}}
            executor._add_algorithm_pipeline_as_hyperparameter()
            payload = json.loads(executor._s3_client.put_object.call_args.kwargs["Body"])
            assert payload["params"]["run_target"] == expected_root_target
            assert TrainingJobPlan.from_dict(payload["execution_plan"]) == plan


@pytest.mark.parametrize("operation", ["inspect", "admit"])
def test_shared_graph_inspection_rejects_wrong_independent_version(operation):
    parent = scheduled_definition(
        "parent", dependencies={"child@1.0.0": {"scope": "shared"}}, training_container="image"
    )
    registry = Registry(
        {
            "s3://test/parent.jar": jar(parent, scheduled_definition("child")),
            "s3://test/child.jar": jar(scheduled_definition("child", algorithm_version="2.0.0")),
        }
    )
    with pytest.raises(ValueError, match="identity differs"):
        if operation == "admit":
            freeze(registry, "parent")
        else:
            with inspect_algorithms(
                providers={"parent@1.0.0": "s3://test/parent.jar"},
                training_cutoff_time=NOW.date(),
                data_environment="test",
                definitions=registry.published,
                resolve_algorithm=registry.resolve,
            ) as graph:
                requires_parameters(graph["parent@1.0.0"].pipeline)


@pytest.mark.parametrize("placement", ["root", "private"])
def test_admitted_generator_target_executes_and_publishes_without_inference(monkeypatch, tmp_path, placement):
    generator = {
        "algorithm_name": "state",
        "hotvect_version": "12.2.0",
        "algorithm_version": "1.0.0",
        "snapshot_generator_factory_classname": "example.Generator",
        "source_data": {"events": scheduled_definition()["train_data_spec"]},
        "parameter_updates": {"snapshot_interval": "PT5M"},
    }
    parent = {
        "algorithm_name": "parent",
        "hotvect_version": "12.2.0",
        "algorithm_version": "1.0.0",
        "algorithm_factory_classname": "example.Factory",
        "train_data_spec": scheduled_definition()["train_data_spec"],
        "parameter_updates": {"snapshot_interval": "PT5M"},
        "dependencies": {"state": {}},
    }
    registry = Registry({"s3://test/state.jar": jar(generator), "s3://test/parent.jar": jar(parent, generator)})
    name = "state" if placement == "root" else "parent"
    prepared = freeze(registry, name)
    store = ParameterStore(prepared.parameter_store, client=MemoryS3())
    calls = []
    [(plan, producers)] = prepared.ready_jobs(ready_inputs=set(prepared.nodes), running=set(), attempt_id="0")
    plan = TrainingJobPlan.from_dict(plan.to_dict())
    root_name = plan.definitions[plan.root]["algorithm_name"]
    pipeline = registry.pipeline(tmp_path, root_name)
    for _, node in walk_pipeline(pipeline):
        if not node.algorithm_is_state:
            continue
        partition = Path(node.algorithm_pipeline_context.data_base_path) / (NOW - timedelta(minutes=5)).strftime(
            "events/dt=%Y-%m-%d/hour=%H/minute=%M"
        )
        partition.mkdir(parents=True)
        (partition / "_SUCCESS").touch()

        def run_generator(*, stage, cmd, current=node):
            assert stage == "generate-state"
            assert "generate-snapshot" in cmd
            request = json.loads(Path(cmd[cmd.index("--request") + 1]).read_text())
            destination_dir = Path(request["destination_dir"])
            destination_dir.mkdir(parents=True, exist_ok=True)
            (destination_dir / "lookup.txt").write_text("generated state")
            Path(current._stage_metadata_file(stage)).write_text(json.dumps({"records": 1}))
            calls.append(current.algorithm_name)

        monkeypatch.setattr(node, "_stream_output_to_stage_log", run_generator)
    TrainingExecution(pipeline, plan, store)
    result = pipeline.run_all(materialize_parameter_package=False)
    for producer, path in producers.items():
        if plan.produce[path].publish:
            assert path in result["published_parameters"]
            prepared.completed(producer, store.resolve(prepared.requirement(path)))
    if root_name == "state":
        assert result["evaluate"]["skipped"] == "This algorithm is a state"
    assert calls == ["state"]
    assert prepared.is_satisfied(prepared.root)
    assert len(store.client.objects) == 1


def test_split_child_result_uses_its_own_generation_cutoff(monkeypatch, tmp_path):
    child = {
        "algorithm_name": "state",
        "hotvect_version": "12.2.0",
        "algorithm_version": "1.0.0",
        "snapshot_generator_factory_classname": "example.Generator",
        "source_data": {"events": scheduled_definition()["train_data_spec"]},
        "parameter_updates": {"snapshot_interval": "P1D"},
    }
    parent = scheduled_definition(dependencies={"state": {}})
    registry = Registry({"s3://test/parent.jar": jar(parent, child)})
    prepared = freeze(registry, "parent")
    [(plan, _)] = prepared.ready_jobs(ready_inputs={"parent@1.0.0/state"}, running=set(), attempt_id="child")
    expected = NOW.replace(hour=0, minute=0, second=0).isoformat()
    pipeline = dict(walk_pipeline(registry.pipeline(tmp_path, "parent", NOW)))[plan.root]
    generation = plan.generations[plan.root]
    label = generation.inputs["events"].partitions[0].label
    directory = Path(pipeline.algorithm_pipeline_context.data_base_path) / label.strftime(
        "events/dt=%Y-%m-%d/hour=%H/minute=%M"
    )
    directory.mkdir(parents=True)
    (directory / "_SUCCESS").touch()

    def generate(*, stage, cmd):
        request = json.loads(Path(cmd[cmd.index("--request") + 1]).read_text())
        assert request["training_cutoff_time"] == expected
        destination = Path(request["destination_dir"])
        destination.mkdir(parents=True, exist_ok=True)
        (destination / "state.txt").write_text("state")
        Path(pipeline._stage_metadata_file(stage)).write_text("{}")

    monkeypatch.setattr(pipeline, "_stream_output_to_stage_log", generate)
    TrainingExecution(pipeline, plan, ParameterStore(prepared.parameter_store, client=MemoryS3()))
    result = pipeline.run_all()
    metadata = json.loads(Path(pipeline._algorithm_parameter_metadata_path()).read_text())
    assert metadata["training_cutoff_time"] == expected
    assert result["test_data_time"] == expected
