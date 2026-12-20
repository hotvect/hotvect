import copy
import zipfile
from datetime import datetime, timezone

import pytest

from hotvect.parameter_store import ParameterRequirement, ParameterStore
from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext
from hotvect.test.unit.test_parameter_fastfile import forbid_reads, mounted_store
from hotvect.test.unit.test_training_execution import DAY, PREFIX, MemoryS3, archive, definition, scheduled_generation
from hotvect.training.execution import ProducedParameter, TrainingExecution, prepare_training, walk_pipeline
from hotvect.training.preparation import prepare
from hotvect.training.sources import CommittedInputs

TARGET = datetime(2000, 9, 16, 6, tzinfo=timezone.utc)
STAMP = TARGET.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-")


def generation(algorithm_definition):
    return CommittedInputs(None, data_environment="production").selection(algorithm_definition, TARGET)


def scheduled_requirement(algorithm_definition, children=None):
    return ParameterRequirement(algorithm_definition, DAY, children or {}, generation=generation(algorithm_definition))


def publish_scheduled(store, tmp_path, algorithm_definition, parameter_id, children=None, **extra):
    requirement = scheduled_requirement(algorithm_definition, children)
    path = archive(
        tmp_path, algorithm_definition, parameter_id=STAMP + parameter_id, generation=requirement.generation, **extra
    )
    return store.publish(path, requirement)


@pytest.fixture
def graph(tmp_path, monkeypatch):
    def make(dependencies, *, profiles=None, initial_training=False):
        definitions = {
            name: definition(
                name,
                training={"command": f"train-{name}"},
                train_data_spec={
                    "data_prefix": f"{name}-data",
                    "uri": {"production": f"s3://test/data/{name}-data/"},
                    "window": "PT1H",
                    "lag": "PT0S",
                    "partition_duration": "PT1H",
                },
                parameter_updates={"snapshot_interval": "PT1H"},
                dependencies={child: copy.deepcopy(declaration) for child, declaration in children.items()},
            )
            for name, children in dependencies.items()
        }
        monkeypatch.setattr(
            "hotvect.pyhotvect.read_algorithm_definition_from_jar",
            lambda *, algorithm_name, **_: copy.deepcopy(definitions[algorithm_name]),
        )
        pipeline = AlgorithmPipeline(
            AlgorithmPipelineContext(
                tmp_path / "algo.jar",
                tmp_path / "data",
                tmp_path / "metadata",
                tmp_path / "output",
                shared_algorithm_jars={f"{name}@1.0.0": tmp_path / "algo.jar" for name in definitions},
            ),
            definitions["parent"],
            TARGET,
            evaluation_func=None,
        )
        store = ParameterStore(PREFIX, client=MemoryS3())
        providers = {f"{name}@1.0.0": "immutable-provider" for name in definitions}
        selected_profiles = {f"{name}@1.0.0": {"instance_type": "cpu"} for name in definitions}
        selected_profiles.update(profiles or {})

        def preparation():
            return prepare(
                pipeline,
                store=store,
                providers=providers,
                profiles=selected_profiles,
                generations={path: generation(node.algorithm_definition) for path, node in walk_pipeline(pipeline)},
                initial_training=initial_training,
            )

        return preparation, pipeline, store, definitions

    return make


def jobs(preparation, *ready, running=()):
    return preparation.ready_jobs(ready_inputs=set(ready), running=set(running), attempt_id="attempt1")


def test_existing_child_prunes_production_and_data_wait(graph, tmp_path):
    make, pipeline, store, definitions = graph({"parent": {"child": {}}, "child": {}})
    binding = publish_scheduled(store, tmp_path, definitions["child"], "training_cutoff_time_20000916T000000Z-C42")
    preparation = make()
    [(plan, _)] = jobs(preparation, "parent@1.0.0")
    assert set(plan.produce) == {"parent@1.0.0"}
    assert "bindings" not in plan.to_dict()
    assert preparation.bindings["parent@1.0.0/child"] == binding
    TrainingExecution(pipeline, plan, store)


@pytest.mark.parametrize("invalid", ["parent", "child"])
@pytest.mark.parametrize("error", [ValueError("Invalid metadata"), zipfile.BadZipFile("Invalid ZIP")])
def test_invalid_publication_blocks_target_without_authorizing_replacement(graph, monkeypatch, invalid, error):
    make, _, store, _ = graph({"parent": {"child": {}}, "child": {}})

    def candidates(requirement):
        if requirement.namespace == invalid:
            raise error
        return []

    monkeypatch.setattr(store, "candidates", candidates)
    preparation = make()
    path = "parent@1.0.0" if invalid == "parent" else "parent@1.0.0/child"
    assert str(error) in preparation.blocked[path]
    assert jobs(preparation, *preparation.nodes) == []


@pytest.mark.parametrize(
    "ready,expected",
    [
        (("parent@1.0.0", "parent@1.0.0/child"), {"parent@1.0.0", "parent@1.0.0/child"}),
        (("parent@1.0.0/child",), {"parent@1.0.0/child"}),
    ],
)
def test_auto_readiness_groups_when_parent_and_child_are_ready(graph, ready, expected):
    make, _, _, _ = graph({"parent": {"child": {}}, "child": {}})
    preparation = make()
    planned = jobs(preparation, *ready)
    assert {path for plan, _ in planned for path in plan.produce} == expected
    assert len(planned) <= 1
    for plan, _ in planned:
        assert plan.produce[plan.root].publish


def test_shared_child_is_external_to_parent_production(graph):
    make, _, _, _ = graph({"parent": {"child@1.0.0": {"scope": "shared"}}, "child": {}})
    preparation = make()
    assert "parent@1.0.0/child" in preparation.blocked
    assert "parent@1.0.0/child" not in preparation.producer_for
    assert jobs(preparation, *preparation.nodes) == []


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("mounted", [False, True])
@pytest.mark.parametrize(
    "direct,compatible,private_left",
    [(True, True, False), (False, True, False), (False, False, False), (False, True, True)],
)
def test_shared_graph_selection_is_coherent_and_independent_of_declaration_order(
    graph, tmp_path, direct, compatible, private_left, reverse, mounted, monkeypatch
):
    children = {
        name + "@1.0.0": {"scope": "shared"} for name in (("embedding", "ranker") if direct else ("left", "right"))
    }
    if reverse:
        children = dict(reversed(children.items()))
    if private_left:
        children["left@1.0.0"] = {}
    dependencies = {
        "parent": children,
        "embedding": {},
        **{name: {"embedding@1.0.0": {"scope": "shared"}} for name in (("ranker",) if direct else ("left", "right"))},
    }
    make, pipeline, store, definitions = graph(dependencies)
    embedding_requirement = scheduled_requirement(definitions["embedding"])
    embeddings = {}
    for parameter_id in ("E5", "E6"):
        binding = publish_scheduled(store, tmp_path, definitions["embedding"], parameter_id)
        embeddings[parameter_id] = store.inspect(store.uri_for(embedding_requirement, binding.parameter_id)).metadata[
            "embedding"
        ]

    def publish(name, parameter_id, embedding):
        publish_scheduled(
            store,
            tmp_path,
            definitions[name],
            parameter_id,
            {"embedding": embedding_requirement},
            shared_parameters={"embedding": embeddings[embedding]},
        )

    if direct:
        publish("ranker", "R5", "E5")
    else:
        publish("left", "L6", "E6")
        if compatible and not private_left:
            publish("left", "L5", "E5")
        publish("right", "R5", "E5")
    preparation = make()
    root = "parent@1.0.0"
    if mounted:
        mount_plan = preparation.job_plan(
            root, {root: ProducedParameter("training_cutoff_time_20000916T000000Z-P99", True)}
        )
        store = mounted_store(tmp_path, store.client, mount_plan)
        forbid_reads(store.client, monkeypatch)
    if not compatible:
        plan = preparation.job_plan(root, {root: ProducedParameter("training_cutoff_time_20000916T000000Z-P99", True)})
        execution = TrainingExecution(pipeline, plan, store)
        assert root in preparation.blocked
        assert jobs(preparation, *preparation.nodes) == []
        before = {path: node.parameter_version for path, node in execution.pipelines.items()}
        with pytest.raises(ValueError, match="No coherent published parameter graph"):
            execution.prepare()
        assert execution.bindings == {}
        assert execution.aliases == {}
        assert not execution.prepared
        assert {path: node.parameter_version for path, node in execution.pipelines.items()} == before
        return

    assert not preparation.blocked
    [(scheduled, _)] = jobs(preparation, *preparation.nodes)
    assert set(scheduled.produce) == ({root, root + "/left"} if private_left else {root})
    assert not any(parameter_id in str(scheduled.to_dict()) for parameter_id in ("E5", "E6", "L5", "R5"))
    execution = TrainingExecution(pipeline, scheduled, store)
    calls = []
    candidates = store.candidates

    def counted(requirement):
        calls.append(requirement.namespace)
        return candidates(requirement)

    monkeypatch.setattr(store, "candidates", counted)
    execution.prepare()
    assert len(calls) == len(set(calls))
    if direct:
        assert execution.bindings[root + "/embedding"].parameter_id == STAMP + "E5"
        assert execution.bindings[root + "/ranker"].parameter_id == STAMP + "R5"
    elif not private_left:
        assert execution.bindings[root + "/left"].parameter_id == STAMP + "L5"
        assert execution.bindings[root + "/right"].parameter_id == STAMP + "R5"
    else:
        assert execution.bindings[root + "/left/embedding"].parameter_id == STAMP + "E5"
        assert execution.bindings[root + "/right"].parameter_id == STAMP + "R5"
        ordinary = prepare_training(pipeline, store)
        assert set(ordinary.plan.produce) == {root, root + "/left"}
        ordinary.prepare()
        assert ordinary.bindings[root + "/left/embedding"].parameter_id == STAMP + "E5"
    assert all(
        binding.child_parameter_ids.get("embedding", STAMP + "E5") == STAMP + "E5"
        for binding in execution.bindings.values()
    )


def test_scheduled_parameter_id_uses_the_logical_target_and_attempt_name(graph):
    make, _, store, _ = graph({"parent": {}})
    preparation = make()
    root = preparation.root
    preparation.nodes[root].generation = scheduled_generation(datetime(2000, 9, 24, 10, 5, tzinfo=timezone.utc))

    [(plan, _)] = jobs(preparation, root)
    parameter_id = plan.produce[root].parameter_id
    assert parameter_id == "training_cutoff_time_20000924T100500Z-attempt1-0"
    [(repeated, _)] = jobs(preparation, root)
    assert repeated.produce[root].parameter_id == parameter_id
    [(retry, _)] = preparation.ready_jobs(ready_inputs={root}, running=set(), attempt_id="attempt2")
    assert retry.produce[root].parameter_id != parameter_id
    assert store.uri_for(preparation.requirement(root), parameter_id).endswith(f"/{parameter_id}-snapshot.zip")


def test_grouped_child_evaluation_inputs_are_attached_even_when_root_stops_at_parameters(graph):
    make, root, store, _ = graph({"parent": {"child": {}}, "child": {}})
    child = root.dependency_pipelines["child"].algorithm_definition
    child["test_data_spec"] = {
        **child["train_data_spec"],
        "data_prefix": "child-test",
        "uri": {"production": "s3://test/data/child-test/"},
    }
    preparation = make()
    [(plan, _)] = jobs(preparation, *preparation.nodes)
    TrainingExecution(root, plan, store)
    assert {(item.algorithm_name, item.data_type) for item in root.data_dependencies(target="parameters")} == {
        ("parent", "train"),
        ("child", "train"),
        ("child", "test"),
    }


def test_incompatible_profiles_split_auto_group(graph):
    make, _, _, _ = graph(
        {"parent": {"child": {}}, "child": {}},
        profiles={"child@1.0.0": {"instance_type": "gpu"}},
    )
    preparation = make()
    [(plan, _)] = jobs(preparation, *preparation.nodes)
    assert plan.root == "parent@1.0.0/child"


def test_initial_package_with_incompatible_private_child_fails(graph):
    make, _, _, _ = graph(
        {"parent": {"child": {}}, "child": {}},
        profiles={"child@1.0.0": {"instance_type": "gpu"}},
        initial_training=True,
    )
    preparation = make()
    with pytest.raises(ValueError, match="compatible provider and execution profile"):
        jobs(preparation, *preparation.nodes)


def test_producer_identity_is_stable_across_preparations(graph):
    make, _, _, _ = graph({"parent": {"child": {}}, "child": {}})
    assert make().producer_for == make().producer_for


def test_unresolved_slot_is_not_silently_ignored(graph):
    make, _, _, _ = graph({"parent": {"candidate-slot": {"scope": "slot"}}})
    with pytest.raises(ValueError, match="concrete training bindings"):
        make()


def test_performance_flag_propagates_to_all_descendants(graph):
    _, pipeline, _, definitions = graph({"parent": {"child": {}}, "child": {"leaf": {}}, "leaf": {}})
    root = AlgorithmPipeline(
        pipeline.algorithm_pipeline_context,
        definitions["parent"],
        DAY,
        evaluation_func=None,
        execute_performance_test=False,
    )
    assert not root.dependency_pipelines["child"].execute_performance_test
    assert not root.dependency_pipelines["child"].dependency_pipelines["leaf"].execute_performance_test


def test_diamond_publishes_child_once_before_grouping_parents(graph, tmp_path):
    make, _, store, definitions = graph(
        {
            "parent": {"left": {}, "right": {}},
            "left": {"child": {}},
            "right": {"child": {}},
            "child": {},
        }
    )
    preparation = make()
    [(plan, mapping)] = jobs(preparation, *preparation.nodes)
    assert len(plan.produce) == 1
    assert plan.root.endswith("/child")
    binding = publish_scheduled(store, tmp_path, definitions["child"], "training_cutoff_time_20000916T000000Z-C42")
    preparation.completed(next(iter(mapping)), binding)
    [(parent_plan, _)] = jobs(preparation, *preparation.nodes)
    assert len(parent_plan.produce) == 3
    assert "bindings" not in parent_plan.to_dict()
    assert not any(path.endswith("/child") for path in parent_plan.produce)
