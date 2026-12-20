"""Real admission/planning with in-memory AWS boundaries; no cloud side effects."""

import copy
import json
import zipfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from time import time_ns
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

from hotvect.experiment_management import AlgorithmParameterSummary, AlgorithmWithLatestParameter
from hotvect.input_revisions import Generation, InputWindow, SourcePartition
from hotvect.offline.source_manifest import OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER
from hotvect.parameter_store import ParameterRequirement, ParameterStore
from hotvect.s3_utils import require_s3_uri
from hotvect.schedule.aws import EmsOutputRegistrar, SageMakerJobIntegration
from hotvect.schedule.coordinator import TrainingCoordinator, attempt_plan
from hotvect.schedule.inputs import InputReadiness
from hotvect.schedule.runtime import TrainingRuntime
from hotvect.schedule.state import S3TickState
from hotvect.test.unit.test_training_admission import scheduled_definition
from hotvect.test.unit.test_training_aws import Ems as ParameterRegistry
from hotvect.test.unit.test_training_coordinator import NOW, Ledger, all_attempts, attempt_owner, target, view
from hotvect.test.unit.test_training_execution import archive
from hotvect.test.unit.test_training_jobs import SageMaker
from hotvect.test.unit.test_training_requests import (
    IMAGE,
    S3,
    TAG_IMAGE,
    algorithm,
    definition,
    freeze,
    jar,
    registered_definitions,
    spec,
)
from hotvect.training.execution import ProducedParameter, scheduled_production
from hotvect.training.sources import CommittedInputs


class Ems(ParameterRegistry):
    def __init__(self):
        super().__init__()
        self.records = {}

    def get_algorithm(self, name, version):
        return self.records[name, version]

    def seed(self, name, *, state, ready):
        self.records[name, "1.0.0"] = AlgorithmWithLatestParameter(
            **algorithm(name).model_dump(exclude={"state", "algorithm_training_image_name"}),
            algorithm_training_image_name="registry/image:1",
            state=state,
            latest_algorithm_parameter=(
                {
                    "algorithm_parameter_id": name + "-parameter",
                    "absolute_s3_algorithm_parameter_path": "s3://test/p.zip",
                }
                if ready
                else None
            ),
        )

    def create_algorithm_parameter(self, parameter):
        super().create_algorithm_parameter(parameter)
        key = parameter.algorithm.algorithm_name, parameter.algorithm.algorithm_version
        self.records[key] = self.records[key].model_copy(
            update={
                "latest_algorithm_parameter": AlgorithmParameterSummary(
                    algorithm_parameter_id=parameter.algorithm_parameter_id,
                    absolute_s3_algorithm_parameter_path=parameter.absolute_s3_path,
                )
            }
        )


def algorithm_target(state, name):
    [selected] = [item for item in state["targets"] if item["preparation"].root == name + "@1.0.0"]
    return selected


def algorithm_view(state, name):
    return view(state, algorithm_target(state, name)["preparation"])


@pytest.fixture
def system():
    s3, ledger = S3(), Ledger()
    cloud = SageMaker(ledger)
    store = ParameterStore("s3://test/final", client=s3)
    integration = SageMakerJobIntegration("s3://test/jobs", s3, cloud)
    registrations = []
    coordinator = TrainingCoordinator(
        parameter_store=store,
        jobs=integration,
        register_output=lambda definition, binding, uri, dry_run=False: (
            None if dry_run else registrations.append(binding)
        ),
        job_prefix="hv-test",
        max_attempts=2,
    )
    inventory, queue = [], []
    ems = SimpleNamespace(
        get_active_algorithms=lambda: list(inventory),
        get_algorithm=lambda name, version: algorithm(name),
        get_algorithm_definitions=lambda name, version: registered_definitions(s3)(algorithm(name)),
    )

    class Records(S3TickState):
        def write(self, state, *, started_at):
            super().write(state, started_at=started_at)
            ledger.write(coordinator.state)

    runtime = TrainingRuntime(
        coordinator=coordinator,
        state_store=Records(s3, "s3://test/control", "training"),
        ems=ems,
        prepare_target=lambda spec, algorithm, **options: freeze(
            s3, algorithm, spec, resolve_algorithm=ems.get_algorithm, **options
        ),
        observe_inputs=lambda prepared: InputReadiness(set(prepared.nodes)),
        discover_targets=lambda: list(queue)
        + [spec(f"{item.algorithm_name}@{item.algorithm_version}") for item in inventory],
        discover_initial_targets=lambda item: [spec(f"{item.algorithm_name}@{item.algorithm_version}")],
    )

    def admit(prepared):
        coordinator.admit(prepared)
        runtime.state_store.write(runtime.record(), started_at=time_ns())

    def tick(*args, **kwargs):
        try:
            coordinator.tick(*args, **kwargs)
            return coordinator.state
        finally:
            runtime.state_store.write(runtime.record(), started_at=time_ns())

    def records():
        return [json.loads(s3.objects[key]) for key in sorted(s3.objects) if key.startswith("control/training/ticks/")]

    return SimpleNamespace(**locals())


def test_tick_submits_all_ready_algorithms_without_a_local_job_limit(system):
    s = system
    names = [f"model-{index}" for index in range(12)]
    jar(s.s3, *(definition(name) for name in names))
    s.inventory.extend(algorithm(name) for name in names)

    s.runtime.run()

    assert s.cloud.submissions == len(names)
    assert len(all_attempts(s.ledger.state)) == len(names)
    s.runtime.run()
    assert s.cloud.submissions == len(names)


@pytest.mark.parametrize("manual", [None, "backfill"])
def test_tick_selects_latest_and_backfill_selects_every_configured_snapshot(system, manual):

    from hotvect.schedule.admission import discover_committed_targets
    from hotvect.schedule.inputs import observe_ready_inputs
    from hotvect.test.unit.test_training_input_generations import definition as state_definition

    s = system
    state = state_definition(window="PT15M", lag="PT0S", partition_duration="PT15M", environment="production")
    state["hotvect_version"] = "12.0.0"
    state["training_container"] = IMAGE
    state["parameter_updates"] = {"snapshot_interval": "PT15M"}
    del state["patch_generator_factory_classname"]
    jar(s.s3, state)
    s.inventory.append(algorithm("state"))
    start = datetime(2000, 9, 22, tzinfo=timezone.utc)
    for offset in range(10):
        marker = (start + timedelta(minutes=15 * offset)).strftime("dt=%Y-%m-%d/hour=%H/minute=%M/_SUCCESS")
        s.s3.objects["inputs/events/" + marker] = b""
    sources = CommittedInputs(s.s3, data_environment="production")
    s.runtime.discover_targets = lambda: discover_committed_targets(
        algorithms=s.ems.get_active_algorithms(),
        algorithm_definitions=registered_definitions(s.s3),
        source_inputs=sources,
        parameter_store=s.store,
        until=start + timedelta(minutes=150),
        start=start + timedelta(minutes=15) if manual else None,
    )
    s.runtime.prepare_target = lambda spec, algorithm, **options: freeze(
        s.s3, algorithm, spec, source_inputs=sources, **options
    )
    s.runtime.observe_inputs = lambda prepared: observe_ready_inputs(
        prepared, source_inputs=sources, parameter_store=s.store
    )

    (
        s.runtime.submit(worker_registration={"ems_uri": "https://ems.invalid", "ems_token_secret_id": "token"})
        if manual
        else s.runtime.run()
    )

    expected = 10 if manual else 1
    assert s.cloud.submissions == expected
    attempts = all_attempts(s.coordinator.state)
    assert len(attempts) == expected
    assert {
        attempt_owner(s.coordinator.state, attempt)["preparation"]
        .nodes["state@1.0.0"]
        .generation.training_cutoff_time.isoformat()
        for attempt in attempts.values()
    } == {(start + timedelta(minutes=15 * offset)).isoformat() for offset in (range(1, 11) if manual else [10])}
    assert len(s.runtime.state_store.read()["targets"]) == (0 if manual else expected)
    if manual:
        return
    s.runtime.run()
    assert s.cloud.submissions == expected


def explain_readonly(system, monkeypatch):
    s = system
    before = copy.deepcopy((s.s3.objects, s.cloud.jobs, s.cloud.configs, s.registrations))

    def forbidden(*_, **__):
        raise AssertionError("Explain must never write, submit or register")

    with monkeypatch.context() as patch:
        patch.setattr(s.s3, "put_object", forbidden)
        patch.setattr(s.s3, "delete_object", forbidden)
        patch.setattr(s.cloud, "create_training_job", forbidden)
        patch.setattr(s.runtime.state_store, "write", forbidden)
        result = s.runtime.run(dry_run=True)
    assert (s.s3.objects, s.cloud.jobs, s.cloud.configs, s.registrations) == before
    return result


def test_explain_and_tick_choose_the_same_job_groups(system, monkeypatch):
    s = system
    jar(s.s3, definition("parent", {"child": {}}), definition("child"))
    s.queue.append(spec("parent@1.0.0"))
    result = explain_readonly(s, monkeypatch)
    assert result["errors"] == []
    assert result["targets"][0]["outcomes"]["parent@1.0.0"]["status"] == "Planned"
    [action] = result["actions"]
    assert action["action"] == "submit"
    assert action["attempt_count"] == 1
    assert result == explain_readonly(s, monkeypatch)
    s.runtime.run()
    [attempt] = all_attempts(s.coordinator.state).values()
    prepared = attempt_owner(s.coordinator.state, attempt)["preparation"]
    assert action["target"] == prepared.target_spec(attempt["plan"]["root"])
    assert action["produces"] == [prepared.target_spec(path) for path in attempt["plan"]["produce"]]
    assert s.cloud.submissions == 1


@pytest.mark.parametrize(
    "status,reason,submits",
    [
        ("InProgress", "", False),
        ("Failed", "CapacityError: capacity unavailable", True),
        ("Failed", "AlgorithmError: deterministic failure", False),
    ],
)
def test_explain_recovers_jobs_and_uses_the_real_retry_policy(system, monkeypatch, status, reason, submits):
    s = system
    jar(s.s3, definition("parent"))
    s.queue.append(spec("parent@1.0.0"))
    s.runtime.run()
    [job] = s.cloud.jobs
    s.cloud.jobs[job] = status
    s.cloud.failure_reasons[job] = reason
    result = explain_readonly(s, monkeypatch)
    actions = [item for item in result["actions"] if item["action"] == "submit"]
    assert bool(actions) == submits
    if submits:
        assert actions[0]["attempt_count"] == 2
    if status == "Failed" and not submits:
        assert result["errors"]
        with pytest.raises(ExceptionGroup):
            s.runtime.run()
    else:
        assert result["errors"] == []
        s.runtime.run()
    assert s.cloud.submissions == 1 + int(submits)


def test_explain_reports_registration_without_performing_it(system, tmp_path, monkeypatch):
    s = system
    jar(s.s3, definition("parent"))
    request = spec("parent@1.0.0")
    s.queue.append(request)
    binding = publish_existing(s, tmp_path, freeze(s.s3, algorithm("parent"), request), "parent@1.0.0")
    result = explain_readonly(s, monkeypatch)
    assert result["errors"] == []
    assert result["actions"] == [
        {"action": "register", "algorithm": "parent@1.0.0", "parameter_id": binding.parameter_id}
    ]
    s.runtime.run()
    assert s.cloud.submissions == 0
    assert s.registrations == [binding]


@pytest.mark.parametrize("unreadable_sibling", [False, True])
def test_fresh_ticks_only_register_a_reused_parameter_once(system, tmp_path, unreadable_sibling):
    s = system
    jar(s.s3, definition("parent"))
    request = spec("parent@1.0.0")
    prepared = freeze(s.s3, algorithm("parent"), request)
    binding = publish_existing(s, tmp_path, prepared, prepared.root)
    ems = ParameterRegistry()
    s.coordinator.register_output = EmsOutputRegistrar(ems)

    def discover():
        yield request
        if unreadable_sibling:
            raise OSError("cannot read sibling JAR")

    s.runtime.discover_targets = discover
    for _ in range(2):
        if unreadable_sibling:
            with pytest.raises(ExceptionGroup) as failure:
                s.runtime.run()
            assert any("cannot read sibling JAR" in str(error) for error in failure.value.exceptions)
        else:
            s.runtime.run()
        assert s.runtime.state_store.read() == {"targets": []}

    assert s.cloud.submissions == 0
    assert ems.calls == 1
    assert set(ems.parameters) == {binding.parameter_id}
    report = s.runtime.run(dry_run=True)
    assert report["actions"] == []
    assert report["targets"][0]["status"] == "Succeeded"
    assert bool(report["errors"]) == unreadable_sibling


def test_parent_with_unpublished_shared_child_waits_for_child_target(system, tmp_path):
    s = system
    jar(s.s3, definition("parent", {"child@1.0.0": {"scope": "shared"}}), definition("child"))
    parent_spec = spec("parent@1.0.0")
    s.queue.append(parent_spec)

    waiting = s.runtime.run(dry_run=True)

    assert any(item["target"] == parent_spec and item["status"] == "Waiting" for item in waiting["targets"])
    assert [action["target"]["algorithm"] for action in waiting["actions"]] == ["child@1.0.0"]
    assert s.cloud.submissions == 0

    s.runtime.run()
    [(name, attempt)] = all_attempts(s.coordinator.state).items()
    assert attempt["plan"]["root"] == "child@1.0.0"
    publish(s, tmp_path, attempt["plan"], "child@1.0.0")
    s.cloud.jobs[name] = "Completed"

    s.runtime.run()

    assert s.cloud.submissions == 2
    parent_attempt = next(
        item for item in all_attempts(s.coordinator.state).values() if item["plan"]["root"] == "parent@1.0.0"
    )
    assert set(parent_attempt["plan"]["produce"]) == {"parent@1.0.0"}


def test_explain_checks_job_configuration_before_proposing_submission(system, monkeypatch):
    s = system
    parent = definition("parent")
    parent["sagemaker_training_job_definition"] = {"ResourceConfig": {"InstanceCount": 2}}
    jar(s.s3, parent)
    s.queue.append(spec("parent@1.0.0"))
    result = explain_readonly(s, monkeypatch)
    assert result["actions"] == []
    assert "instance_count=1" in str(result["errors"])
    with pytest.raises(ExceptionGroup):
        s.runtime.run()
    assert s.cloud.submissions == 0


def train_package(system, target=None):
    return system.runtime.train(
        target or spec("parent@1.0.0"), ems_uri="https://ems.invalid", token_secret_id="dev/ems/token"
    )


def publish_existing(system, tmp_path, prepared, path, name="existing", **extra):
    node = prepared.nodes[path]
    return system.store.publish(
        archive(
            tmp_path,
            node.definition,
            parameter_id=node.generation.training_cutoff_time.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-") + name,
            generation=node.generation,
            **extra,
        ),
        prepared.requirement(path),
    )


def test_adhoc_returns_after_submission_without_polling_or_control_state(system, monkeypatch):
    s = system
    jar(s.s3, definition("parent"))
    s.ems.get_algorithm = lambda name, version: algorithm(name).model_copy(update={"state": "NEW"})

    def forbidden(*_, **__):
        raise AssertionError("Ad-hoc submission must not discover, poll or access tick records")

    s.runtime.discover_targets = forbidden
    s.runtime.state_store.read = forbidden
    s.runtime.state_store.write = forbidden
    monkeypatch.setattr(s.cloud, "describe_training_job", forbidden)
    result = train_package(s)
    assert result == {
        "ok": True,
        "status": "Submitted",
        "job_name": next(iter(s.cloud.jobs)),
        "training_cutoff_time": NOW.isoformat(),
    }
    assert s.cloud.jobs[result["job_name"]] == "InProgress"
    parameters = s.cloud.configs[result["job_name"]]["HyperParameters"]
    assert parameters["ems_uri"] == "https://ems.invalid"
    assert parameters["ems_token_secret_id"] == "dev/ems/token"
    assert parameters["initial_training"] == "true"
    assert s.registrations == []
    assert s.records() == []


def test_adhoc_submits_package_tree_as_one_job(system):
    s = system
    jar(s.s3, definition("parent", {"child": {}}), definition("child"))
    s.ems.get_algorithm = lambda name, version: algorithm(name).model_copy(update={"state": "NEW"})
    result = train_package(s)
    assert s.cloud.submissions == 1
    parameters = s.cloud.configs[result["job_name"]]["HyperParameters"]
    assert json.loads(parameters["produce"]) == {"parent@1.0.0": True, "parent@1.0.0/child": False}
    assert s.registrations == []
    assert s.records() == []


def test_adhoc_missing_inputs_fail_before_submission(system):
    s = system
    jar(s.s3, definition("parent"))
    s.runtime.observe_inputs = lambda _: InputReadiness(set())
    with pytest.raises(ValueError, match="all inputs ready"):
        train_package(s)
    assert s.cloud.submissions == 0


def test_adhoc_external_child_must_already_have_parameters(system):
    s = system
    jar(s.s3, definition("parent", {"child@1.0.0": {"scope": "shared"}}))
    jar(s.s3, definition("child"), key="external.jar")
    s.ems.get_algorithm = lambda name, version: algorithm(name).model_copy(
        update={"absolute_s3_jar_path": "s3://test/external.jar" if name == "child" else "s3://test/algorithms.jar"}
    )
    with pytest.raises(ValueError, match="Cannot train the package"):
        train_package(s)
    assert s.cloud.submissions == 0


@pytest.mark.parametrize("child_state,external", [("NEW", True), ("NEW", False), ("INACTIVE", False)])
def test_adhoc_requires_active_shared_children(system, child_state, external):
    s = system
    jar(s.s3, definition("parent", {"child@1.0.0": {"scope": "shared"}}), definition("child"))
    jar(s.s3, definition("child"), key="external.jar")
    s.ems.get_algorithm = lambda name, version: algorithm(name).model_copy(
        update={
            "state": child_state if name == "child" else "NEW",
            "absolute_s3_jar_path": (
                "s3://test/external.jar" if name == "child" and external else "s3://test/algorithms.jar"
            ),
        }
    )
    with pytest.raises(ValueError, match="must be ACTIVE"):
        train_package(s)
    assert s.cloud.submissions == 0


@pytest.mark.parametrize("day", [18, 24])
def test_initial_training_uses_one_cutoff_despite_child_cadence(system, day):
    s = system
    child, parent = scheduled_definition("child"), scheduled_definition("parent")
    for item, cadence in ((child, "P7D"), (parent, "P1D")):
        item["train_data_spec"].update(
            window="P1D", lag="P1D", partition_duration="P1D", uri={"production": "s3://test/events/"}
        )
        item["parameter_updates"] = {"snapshot_interval": cadence}
    child["train_data_spec"].update(window="P3D", lag="P2D")
    parent["dependencies"] = {"child": {}}
    jar(s.s3, parent, child)
    s.ems.get_algorithm = lambda name, version: algorithm(name).model_copy(update={"state": "NEW"})
    inputs = CommittedInputs(s.s3, data_environment="production")
    s.runtime.prepare_target = lambda spec, algorithm, **options: freeze(
        s.s3, algorithm, spec, resolve_algorithm=s.ems.get_algorithm, source_inputs=inputs, **options
    )
    target = {
        "algorithm": "parent@1.0.0",
        "training_cutoff_time": datetime(2000, 9, day, tzinfo=timezone.utc).isoformat(),
    }
    prepared = s.runtime._prepare(target, initial_training=True)
    boundary = datetime(2000, 9, day, tzinfo=timezone.utc)
    assert {node.generation.training_cutoff_time for node in prepared.nodes.values()} == {boundary}
    child_window = prepared.nodes["parent@1.0.0/child"].generation.inputs["train"]
    assert child_window.end == boundary - timedelta(days=2)
    assert child_window.start == boundary - timedelta(days=5)
    result = train_package(s, target)
    assert s.cloud.submissions == 1
    assert set(json.loads(s.cloud.configs[result["job_name"]]["HyperParameters"]["produce"])) == {
        "parent@1.0.0",
        "parent@1.0.0/child",
    }


def test_adhoc_parent_reuse_registers_shared_child_without_job(system, tmp_path):
    s = system
    jar(s.s3, definition("parent", {"child@1.0.0": {"scope": "shared"}}), definition("child"))
    s.ems.get_algorithm = lambda name, version: algorithm(name).model_copy(
        update={"state": "ACTIVE" if name == "child" else "NEW"}
    )
    prepared = s.runtime.prepare_target(spec("parent@1.0.0"), algorithm("parent"), initial_training=True)
    child = publish_existing(s, tmp_path, prepared, "parent@1.0.0/child", "child")
    provenance = s.store.inspect(s.store.uri_for(prepared.requirement("parent@1.0.0/child"), child.parameter_id))
    parent = publish_existing(
        s, tmp_path, prepared, "parent@1.0.0", "parent", shared_parameters={"child": provenance.metadata["child"]}
    )
    assert train_package(s) == {"ok": True, "status": "Ready", "training_cutoff_time": NOW.isoformat()}
    assert {binding.parameter_id for binding in s.registrations} == {child.parameter_id, parent.parameter_id}
    assert s.cloud.submissions == 0


def test_adhoc_registration_failure_can_resume_without_training(system, tmp_path):
    s = system
    jar(s.s3, definition("parent"))
    prepared = s.runtime.prepare_target(spec("parent@1.0.0"), algorithm("parent"), initial_training=True)
    publish_existing(s, tmp_path, prepared, "parent@1.0.0")
    register = s.coordinator.register_output

    def unavailable(*_, **__):
        raise ConnectionError("EMS unavailable")

    s.coordinator.register_output = unavailable
    with pytest.raises(ExceptionGroup, match="registration failed"):
        train_package(s)
    s.coordinator.register_output = register
    assert train_package(s)["status"] == "Ready"
    assert s.cloud.submissions == 0


def test_adhoc_submission_failure_propagates_without_wait_or_retry(system, monkeypatch):
    s = system
    jar(s.s3, definition("parent"))
    s.cloud.lose_response = True
    with pytest.raises(TimeoutError, match="Submission response lost") as error:
        train_package(s)
    assert s.cloud.submissions == 1
    assert next(iter(s.cloud.jobs)) in error.value.__notes__[0]
    assert s.records() == []


def test_periodic_scheduler_rejects_new_shared_children(system):
    s = system
    jar(s.s3, definition("parent", {"child@1.0.0": {"scope": "shared"}}), definition("child"))
    s.ems.get_algorithm = lambda name, version: algorithm(name).model_copy(
        update={"state": "NEW" if name == "child" else "ACTIVE"}
    )
    s.inventory.append(algorithm("parent"))
    with pytest.raises(ExceptionGroup, match="reconciliation failed"):
        s.runtime.run()
    assert s.cloud.submissions == 0


@pytest.mark.parametrize("failure", [None, "parent", "registration"])
def test_submitted_worker_publishes_and_registers_without_the_cli(system, tmp_path, monkeypatch, failure):
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder
    from hotvect.training.execution import parameter_requirement, walk_pipeline

    s = system
    ems = Ems()
    parent = definition("parent", {"child": {}})
    child = definition("child")
    definitions = [parent, child]
    for item in definitions:
        item["training_container"] = "registry/image:1"
        item["train_data_spec"].update(window="P1D", lag="PT0S", partition_duration="P1D")
        item["parameter_updates"] = {"snapshot_interval": "P1D"}
    child["parameter_updates"] = {"snapshot_interval": "P7D"}
    child["train_data_spec"].update(window="P3D", lag="P2D")
    jar(s.s3, *definitions)
    ems.seed("parent", state="NEW", ready=False)
    s.ems.get_algorithm = ems.get_algorithm
    sources = CommittedInputs(s.s3, data_environment="production")
    s.runtime.prepare_target = lambda spec, algorithm, **options: freeze(
        s.s3, algorithm, spec, resolve_algorithm=ems.get_algorithm, source_inputs=sources, **options
    )
    s.coordinator.register_output = EmsOutputRegistrar(ems)
    boundary = datetime(2000, 9, 18, tzinfo=timezone.utc)
    submitted = train_package(s, {"algorithm": "parent@1.0.0", "training_cutoff_time": boundary.isoformat()})
    assert all(row.latest_algorithm_parameter is None for row in ems.records.values())
    config = s.cloud.configs[submitted["job_name"]]
    registered = []
    register = ems.create_algorithm_parameter

    def register_parameter(parameter):
        assert s.store.inspect(parameter.absolute_s3_path)  # Publication precedes registration.
        if failure == "registration":
            raise ConnectionError("EMS unavailable")
        register(parameter)
        registered.append(parameter.algorithm.algorithm_name)

    ems.create_algorithm_parameter = register_parameter

    def worker_client(*, base_url, auth):
        assert base_url == "https://ems.invalid"
        assert auth._secret_id == "dev/ems/token"
        return ems

    monkeypatch.setattr("hotvect.experiment_management.ExperimentManagementClient", worker_client)
    monkeypatch.chdir(tmp_path)
    channels = {}
    for item in config["InputDataConfig"]:
        directory = tmp_path / "input/data" / item["ChannelName"]
        directory.mkdir(parents=True)
        channels[item["ChannelName"]] = str(directory)
    worker = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    worker.sagemaker_env = SimpleNamespace(
        hyperparameters={
            key: (
                json.loads(value)
                if key in {"schedule_target", "produce", "shared_algorithm_jar_s3_uris", "initial_training"}
                else value
            )
            for key, value in config["HyperParameters"].items()
        },
        job_name=submitted["job_name"],
        input_dir=tmp_path / "input",
        channel_input_dirs=channels,
    )
    worker._s3_client = s.s3
    worker._download_algorithm_jar = lambda path, uri: Path(path).write_bytes(s.s3.objects[require_s3_uri(uri)[1]])
    worker._get_metadata_dir = lambda: str(tmp_path / "metadata")
    worker._get_output_dir = lambda: str(tmp_path / "output")
    pipeline = worker.rebuild_algorithm_pipeline()
    execution = pipeline.algorithm_pipeline_context.training_execution
    assert execution.plan.initial_training
    assert {generation.training_cutoff_time for generation in execution.plan.generations.values()} == {boundary}
    trained = []
    for path, node in walk_pipeline(pipeline):
        for window in execution.plan.generations[path].inputs.values():
            for partition in window.partitions:
                mounts = node.algorithm_pipeline_context.input_data_channels
                uri = next(uri for uri in mounts if partition.data_uri.startswith(uri))
                directory = mounts[uri] / partition.data_uri[len(uri) :]
                directory.mkdir(parents=True, exist_ok=True)
                (directory / "_SUCCESS").write_bytes(b"")
        monkeypatch.setattr(node, "_step_encode", lambda result: None)

        def train(result, current=node):
            trained.append(current.algorithm_name)
            if current is pipeline:
                assert registered == []
                if failure == "parent":
                    raise RuntimeError("Parent failed")
            parameter = Path(current.parameter_file_path())
            parameter.parent.mkdir(parents=True, exist_ok=True)
            parameter.write_bytes(current.algorithm_name.encode())

        monkeypatch.setattr(node, "_step_train", train)
    if failure:
        with pytest.raises(ConnectionError if failure == "registration" else RuntimeError):
            pipeline.run_all()
    else:
        pipeline.run_all()
        assert registered == ["parent"]
    assert trained == ["child", "parent"]
    binding = s.store.resolve(parameter_requirement(pipeline))
    assert (binding is None) == (failure == "parent")
    if binding is not None:
        metadata = s.store.inspect(s.store.uri_for(parameter_requirement(pipeline), binding.parameter_id)).metadata
        assert metadata["child"]["training_cutoff_time"] == boundary.isoformat()
    assert (ems.get_algorithm("parent", "1.0.0").latest_algorithm_parameter is None) == bool(failure)
    assert s.records() == []
    assert all(row.state == "NEW" for row in ems.records.values())


def test_reconciled_jobs_can_expire_while_source_history_remains_discoverable(system, tmp_path):
    s = system
    jar(s.s3, definition("child"))
    for day in range(10):
        request = spec("child@1.0.0")
        request["training_cutoff_time"] = (NOW + timedelta(days=day)).isoformat()
        s.queue.append(request)  # Discovery keeps offering the older input windows too.
        s.runtime.run()
        [(name, attempt)] = [
            (name, attempt)
            for name, attempt in all_attempts(s.coordinator.state).items()
            if s.cloud.jobs[name] == "InProgress"
        ]
        publish(s, tmp_path, attempt["plan"], "child@1.0.0")
        s.cloud.jobs[name] = "Completed"
        s.runtime.run()
        assert s.runtime.state_store.read() == {"targets": []}
        # Simulate lifecycle expiration; the scheduler itself never deletes objects.
        for key in list(s.s3.objects):
            if key.startswith("jobs/") or (
                key.startswith("control/training/ticks/")
                and key != max(key for key in s.s3.objects if key.startswith("control/training/ticks/"))
            ):
                del s.s3.objects[key]
        s.cloud.jobs.clear()
    s.runtime.run()
    assert s.cloud.submissions == 10
    assert not any("/inputs/" in key for key in s.s3.objects)
    s.queue.clear()
    s.runtime.run()
    assert s.runtime.state_store.read() == {"targets": []}


@pytest.mark.parametrize("reused", [False, True])
def test_completed_job_carries_until_registration_recovers_after_discovery_moves_on(system, tmp_path, reused):
    s = system
    jar(s.s3, definition("child"))
    s.queue.append(spec("child@1.0.0"))
    s.runtime.run()
    [(name, attempt)] = all_attempts(s.coordinator.state).items()
    binding = publish(
        s,
        tmp_path,
        attempt["plan"],
        "child@1.0.0",
        parameter_id=NOW.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-reused") if reused else None,
    )
    s.cloud.jobs[name] = "Completed"
    s.queue.clear()
    register = s.coordinator.register_output

    def unavailable(*_, **__):
        raise ConnectionError("EMS unavailable")

    s.coordinator.register_output = unavailable
    with pytest.raises(ExceptionGroup):
        s.runtime.run()
    [saved] = s.runtime.state_store.read()["targets"]
    assert saved["job_name"] == name
    assert saved["completed_parameters"] == {"child@1.0.0": binding.parameter_id}
    for key in list(s.s3.objects):
        if key.startswith("jobs/"):
            del s.s3.objects[key]
    s.cloud.jobs.clear()
    s.coordinator.register_output = register
    s.runtime.run()
    assert s.runtime.state_store.read() == {"targets": []}
    assert s.cloud.submissions == 1


@pytest.mark.parametrize(
    "kind",
    [
        "snapshot",
        "patch",
        "private-child",
        "shared-child",
        "private-grandchild",
        "grouped",
        "dated",
        "state",
        "evaluate",
    ],
)
@pytest.mark.parametrize("existing_parameters", [False, True])
def test_worker_derives_scheduled_plan_from_packages_and_target(
    system, tmp_path, monkeypatch, kind, existing_parameters
):
    from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder
    from hotvect.training.sources import CommittedInputs

    s = system
    shared = kind == "shared-child"
    reference = "child@1.0.0" if shared else "child"
    declaration = {"scope": "shared"} if shared else {}
    if kind == "private-child":
        declaration["train_data_spec"] = {"window": "PT20M"}
    definitions = [
        definition("parent", {reference: declaration}),
        definition("child", {"grandchild": {}}),
        definition("grandchild"),
    ]
    for item in definitions:
        if kind == "dated":
            item["parameter_updates"] = {"snapshot_interval": "P1D"}
            item["train_data_spec"].update(window="P2D", lag="PT0S", partition_duration="P1D", partition="dt=%Y-%m-%d")
        else:
            item["parameter_updates"] = {"snapshot_interval": "PT5M"}
            item["train_data_spec"].update(
                window="PT15M", lag="PT0S", partition_duration="PT5M", partition="dt=%Y-%m-%d/hour=%H/minute=%M"
            )
        if kind in {"state", "patch"}:
            item["snapshot_generator_factory_classname"] = "example.Generator"
            if item["algorithm_name"] == "parent":
                item["parameter_updates"]["patch_interval"] = "PT5M"
                item["patch_generator_factory_classname"] = "example.PatchGenerator"
            item["source_data"] = {"events": item.pop("train_data_spec")}
            del item["training"]
        if kind == "evaluate":
            item["test_data_spec"] = {**item["train_data_spec"], "window": "PT5M"}
    if "child" in kind:
        definitions[1]["parameter_updates"] = {"snapshot_interval": "P1D"}
    if shared:
        jar(s.s3, definitions[0])
        jar(s.s3, *definitions[1:], key="shared.jar")
    else:
        jar(s.s3, *definitions)

    def provider(name, version):
        return algorithm(name).model_copy(
            update={"absolute_s3_jar_path": "s3://test/shared.jar" if name == "child" else "s3://test/algorithms.jar"}
        )

    request = spec("parent@1.0.0")
    if kind == "dated":
        request["training_cutoff_time"] = NOW.replace(hour=0, minute=0, second=0).isoformat()
    if kind == "patch":
        request["base_training_cutoff_time"] = (NOW - timedelta(minutes=5)).isoformat()
    prepared = freeze(
        s.s3,
        algorithm("parent"),
        request,
        resolve_algorithm=provider,
        source_inputs=CommittedInputs(s.s3, data_environment="production"),
    )
    selected = "parent@1.0.0"
    if kind in {"private-child", "shared-child", "private-grandchild"}:
        selected += "/child"
    if kind == "private-grandchild":
        selected += "/grandchild"
    # Select the actual scope, without requiring external children to have completed in this reconstruction test.
    plan = prepared.job_plan(
        selected,
        (
            {path: ProducedParameter("allocation", path == selected) for path in prepared.nodes}
            if kind == "grouped"
            else {selected: ProducedParameter("allocation", True)}
        ),
    )
    plan = replace(
        plan,
        produce=scheduled_production(
            "worker-reconstruction",
            {path: output.publish for path, output in plan.produce.items()},
            plan.generations,
        ),
    )
    if existing_parameters:
        s.s3.objects["final/available"] = b"presence makes the read-only mount available"
    config = s.integration.prepare(plan, prepared, "worker-reconstruction")
    assert "s3_uri_algorithm_jar" not in config["HyperParameters"]
    assert "s3_uri_algorithm_definition" not in config["HyperParameters"]
    assert "_pipeline_s3_uri" not in config["HyperParameters"]
    _, manifest_key = require_s3_uri(config["HyperParameters"][OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER])
    assert {key for key in s.s3.objects if key.startswith("jobs/")} == {manifest_key}
    source = json.loads(s.s3.objects[manifest_key])["source"]
    assert source["algorithm_jar_s3_uri"] == "s3://test/algorithms.jar"
    assert source["algorithm_definition"]["algorithm_name"] == "parent"

    s.cloud.create_training_job(**config)
    if existing_parameters:
        del s.s3.objects["final/available"]
    else:
        s.s3.objects["final/available"] = b"parameters published after submission"

    monkeypatch.chdir(tmp_path)
    channels = {
        item["ChannelName"]: str(tmp_path / "input" / "data" / item["ChannelName"])
        for item in config.get("InputDataConfig", [])
    }
    for directory in channels.values():
        Path(directory).mkdir(parents=True)
    worker = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    worker.sagemaker_env = SimpleNamespace(
        hyperparameters={
            key: (
                json.loads(value)
                if key
                in {
                    "schedule_target",
                    "produce",
                    "shared_algorithm_jar_s3_uris",
                    "domain_model_jar_s3_uris",
                    "initial_training",
                }
                else value
            )
            for key, value in config["HyperParameters"].items()
        },
        job_name=config["TrainingJobName"],
        input_dir=tmp_path / "input",
        channel_input_dirs=channels,
    )
    worker._s3_client = s.s3
    worker._download_algorithm_jar = lambda path, uri: Path(path).write_bytes(s.s3.objects[require_s3_uri(uri)[1]])
    worker._get_metadata_dir = lambda: str(tmp_path / "metadata")
    worker._get_output_dir = lambda: str(tmp_path / "output")
    worker._check_mandatory_parameters()
    rebuilt = worker.rebuild_algorithm_pipeline()
    actual = rebuilt.algorithm_pipeline_context.training_execution.plan
    assert actual == plan
    assert (
        rebuilt.algorithm_pipeline_context.algorithm_jar_path.read_bytes()
        == s.s3.objects["shared.jar" if shared else "algorithms.jar"]
    )
    assert rebuilt.run_target == plan.target(selected)
    assert rebuilt.run_target == ("evaluate" if kind == "evaluate" else "parameters")
    assert rebuilt.parameter_version == plan.produce[selected].parameter_id
    assert rebuilt.algorithm_pipeline_context.input_data_channels == {
        item["DataSource"]["S3DataSource"]["S3Uri"]: Path(channels[item["ChannelName"]])
        for item in config.get("InputDataConfig", [])
    }
    if "child" in kind:
        assert actual.generations[selected].training_cutoff_time == NOW.replace(hour=0, minute=0, second=0)
    if kind == "private-child":
        assert rebuilt.algorithm_definition["train_data_spec"]["window"] == "PT20M"


@pytest.mark.parametrize("code", ["ResourceInUse", "ValidationException"])
def test_duplicate_create_with_delayed_describe_keeps_the_recorded_attempt(system, monkeypatch, code):
    s = system
    jar(s.s3, definition("child"))
    s.admit(freeze(s.s3, algorithm("child")))
    create = s.cloud.create_training_job
    saved = []

    def competing_create(**config):
        saved.append(config)
        raise ClientError({"Error": {"Code": code, "Message": "Training job already exists"}}, "CreateTrainingJob")

    monkeypatch.setattr(s.cloud, "create_training_job", competing_create)
    with pytest.raises(ExceptionGroup) as failure:
        s.tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    assert failure.value.subgroup(ClientError) is not None
    [attempt] = all_attempts(s.coordinator.state).values()
    assert attempt["status"] is None
    create(**saved[0])  # The competing job becomes observable.
    monkeypatch.setattr(s.cloud, "create_training_job", create)
    s.tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    assert len(all_attempts(s.coordinator.state)) == 1
    assert s.cloud.submissions == 1
    assert attempt["status"] == "InProgress"


@pytest.mark.parametrize("code", ["ResourceLimitExceeded", "ThrottlingException"])
def test_submission_quota_recovers_the_same_job_name_on_later_ticks(system, monkeypatch, code):
    s = system
    jar(s.s3, definition("child"))
    s.queue.append(spec("child@1.0.0"))
    create = s.cloud.create_training_job
    attempted_names = []

    def reject(**config):
        attempted_names.append(config["TrainingJobName"])
        raise ClientError({"Error": {"Code": code, "Message": "Try again later"}}, "CreateTrainingJob")

    monkeypatch.setattr(s.cloud, "create_training_job", reject)
    for _ in range(3):
        previous_calls = len(attempted_names)
        with pytest.raises(ExceptionGroup) as failure:
            s.runtime.run()
        assert failure.value.subgroup(ClientError) is not None
        assert len(attempted_names) > previous_calls
        [(name, attempt)] = all_attempts(s.ledger.state).items()
        assert attempt["status"] is None
        assert algorithm_view(s.ledger.state, "child")["status"] == "Active"
        assert s.cloud.submissions == 0

    assert len(set(attempted_names)) == 1
    monkeypatch.setattr(s.cloud, "create_training_job", create)
    s.runtime.run()
    assert s.cloud.submissions == 1
    [submitted] = all_attempts(s.ledger.state).values()
    assert submitted["status"] == "InProgress"
    s.runtime.run()
    assert s.cloud.submissions == 1


def test_submission_failure_does_not_starve_other_jobs_or_completed_outputs(system, monkeypatch, tmp_path):
    s = system
    jar(s.s3, definition("blocked"), definition("ready"))
    s.queue.extend(spec(name + "@1.0.0") for name in ("blocked", "ready"))
    submit = s.cloud.create_training_job

    def reject_blocked(**config):
        attempt = all_attempts(s.coordinator.state)[config["TrainingJobName"]]
        if attempt["plan"]["root"] == "blocked@1.0.0":
            raise ClientError(
                {"Error": {"Code": "ResourceLimitExceeded", "Message": "No capacity for this instance type"}},
                "CreateTrainingJob",
            )
        return submit(**config)

    monkeypatch.setattr(s.cloud, "create_training_job", reject_blocked)
    with pytest.raises(ExceptionGroup) as failure:
        s.runtime.run()
    assert failure.value.subgroup(ClientError) is not None
    attempts = all_attempts(s.ledger.state)
    assert len(attempts) == 2
    [(ready_name, ready)] = [(name, item) for name, item in attempts.items() if item["plan"]["root"] == "ready@1.0.0"]
    binding = publish(s, tmp_path, ready["plan"], "ready@1.0.0")
    s.cloud.jobs[ready_name] = "Completed"

    with pytest.raises(ExceptionGroup) as failure:
        s.runtime.run()
    assert failure.value.subgroup(ClientError) is not None
    assert algorithm_view(s.ledger.state, "ready")["status"] == "Succeeded"
    assert algorithm_view(s.ledger.state, "blocked")["status"] == "Active"
    assert s.registrations == [binding]
    assert s.cloud.submissions == 1
    assert len(all_attempts(s.ledger.state)) == len(attempts)


def publish(system, tmp_path, plan, path, *, parameter_id=None):
    [(name, attempt)] = [
        (name, item) for name, item in all_attempts(system.coordinator.state).items() if item["plan"] == plan
    ]
    plan = attempt_plan(attempt_owner(system.coordinator.state, attempt), attempt).to_dict()
    definition = plan["definitions"][path]
    generation = Generation.from_dict(plan["generations"][path]) if plan.get("generations") else None
    day = datetime.fromisoformat(plan["training_cutoff_time"])
    binding = system.store.publish(
        archive(
            tmp_path,
            definition,
            parameter_id=parameter_id or plan["produce"][path]["parameter_id"],
            day=day,
            generation=generation,
        ),
        ParameterRequirement(definition, day, generation=generation),
    )
    outputs = {key: {"parameter_id": item["parameter_id"]} for key, item in plan["produce"].items() if item["publish"]}
    outputs[path] = binding.to_dict()
    bucket, key = require_s3_uri(system.integration.job_uri(name) + "/result.json")
    system.s3.put_object(Bucket=bucket, Key=key, Body=json.dumps({"published_parameters": outputs}).encode())
    return binding


def state_child():
    child = definition("child", train=False)
    child.update(
        snapshot_generator_factory_classname="example.Generator",
        patch_generator_factory_classname="example.PatchGenerator",
        source_data={"train": {"data_prefix": "child-data", "uri": {"production": "s3://test/data/child-data/"}}},
        parameter_updates={"snapshot_interval": "P1D", "patch_interval": "PT15M"},
    )
    return child


def patch_generation():
    base = NOW - timedelta(minutes=15)
    partition = SourcePartition(
        "train",
        base,
        "s3://test/data/child-data/" + base.strftime("dt=%Y-%m-%d/hour=%H/minute=%M/"),
    )
    window = InputWindow(
        base,
        NOW,
        (partition,),
        "train",
        "s3://test/data/child-data/",
    )
    return Generation(NOW, "patch", {"train": window}, base)


def snapshot_generation():
    patch = patch_generation()
    return Generation(NOW, "snapshot", patch.inputs)


class FrozenGeneration:
    def __init__(self, generation):
        self.generation = generation

    def validate_generation(self, definition, generation):
        assert generation == self.generation
        return generation

    def selection(self, definition, boundary, **kwargs):
        assert boundary == self.generation.training_cutoff_time
        return self.generation


@pytest.mark.parametrize("artifact_type", ["snapshot", "patch"])
def test_store_publications_are_rediscovered_without_tick_receipts(system, tmp_path, artifact_type):
    s = system
    child = state_child()
    jar(s.s3, child)
    generation = patch_generation() if artifact_type == "patch" else snapshot_generation()
    request = spec("child@1.0.0")
    if artifact_type == "patch":
        request["base_training_cutoff_time"] = generation.base_training_cutoff_time.isoformat()
    s.queue.append(request)
    s.runtime.prepare_target = lambda spec, algorithm, **options: freeze(
        s.s3, algorithm, spec, source_inputs=FrozenGeneration(generation), **options
    )
    requirement = ParameterRequirement(child, NOW.date(), generation=generation)
    s.store.publish(
        archive(
            tmp_path,
            child,
            generation=generation,
            parameter_id=generation.training_cutoff_time.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-existing"),
        ),
        requirement,
    )
    for _ in range(3):
        s.runtime.run()
        assert algorithm_view(s.coordinator.state, "child")["status"] == "Succeeded"
    assert s.cloud.submissions == 0
    assert s.records() == [{"targets": []}] * 3
    assert not any(key.startswith("jobs/") for key in s.s3.objects)


def test_tick_submits_patch_without_predecessor_and_replay_waits_for_the_gap(system, tmp_path, monkeypatch):
    from hotvect.parameter_store import ParameterHistoryUnavailable
    from hotvect.schedule.inputs import observe_ready_inputs
    from hotvect.test.unit.test_training_input_generations import definition as state_definition

    s = system
    child = state_definition(window="PT5M", lag="PT0S", partition_duration="PT5M", environment="production")
    child["parameter_updates"]["patch_interval"] = "PT5M"
    child["training_container"] = IMAGE
    jar(s.s3, child)
    sources = CommittedInputs(s.s3, data_environment="production")
    start = datetime(2000, 9, 22, tzinfo=timezone.utc)

    def publish_history(minute, base=None):
        boundary = start + timedelta(minutes=minute)
        generation = sources.selection(
            child,
            boundary,
            artifact_type="snapshot" if base is None else "patch",
            base_training_cutoff_time=start + timedelta(minutes=base) if base is not None else None,
        )
        return s.store.publish(
            archive(
                tmp_path,
                child,
                parameter_id=boundary.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-") + "history",
                generation=generation,
            ),
            ParameterRequirement(child, boundary.date(), generation=generation),
        )

    publish_history(0)
    publish_history(10, 5)  # The intermediate 00:05 state is missing.
    s.s3.objects["inputs/events/dt=2000-09-22/hour=00/minute=10/_SUCCESS"] = b""
    s.queue.append(
        {
            "algorithm": "state@1.0.0",
            "training_cutoff_time": (start + timedelta(minutes=15)).isoformat(),
            "base_training_cutoff_time": (start + timedelta(minutes=10)).isoformat(),
        }
    )
    s.runtime.prepare_target = lambda spec, algorithm, **options: freeze(
        s.s3, algorithm, spec, source_inputs=sources, **options
    )
    s.runtime.observe_inputs = lambda prepared: observe_ready_inputs(
        prepared, source_inputs=sources, parameter_store=s.store
    )

    explanation = explain_readonly(s, monkeypatch)
    assert len(explanation["actions"]) == 1
    assert explanation["actions"][0]["target"]["training_cutoff_time"] == (start + timedelta(minutes=15)).isoformat()
    assert explanation["errors"] == []
    s.runtime.run()
    assert s.cloud.submissions == 1
    s.runtime.run()
    assert s.cloud.submissions == 1
    request_time = start + timedelta(minutes=20)
    request_end = request_time + timedelta(minutes=5)
    with pytest.raises(ParameterHistoryUnavailable, match="Incomplete replay history"):
        s.store.require_replay_coverage(child, start=request_time, end=request_end)
    publish_history(15, 10)
    with pytest.raises(ParameterHistoryUnavailable, match="Incomplete replay history"):
        s.store.require_replay_coverage(child, start=request_time, end=request_end)
    publish_history(5, 0)
    s.store.require_replay_coverage(child, start=request_time, end=request_end)


def test_parent_waits_for_timestamp_history_without_reading_request_rows(system, tmp_path, monkeypatch):
    from hotvect.schedule.inputs import observe_ready_inputs
    from hotvect.test.unit.test_training_input_generations import definition as state_definition

    s = system
    child = state_definition(window="PT5M", lag="PT0S", partition_duration="PT5M", environment="production")
    child["parameter_updates"] = {"snapshot_interval": "PT5M", "patch_interval": "PT5M", "assumed_delay": "PT0S"}
    child["training_container"] = IMAGE
    parent = scheduled_definition("parent")
    parent["train_data_spec"].update(window="PT10M", uri={"production": "s3://test/requests/"})
    parent["dependencies"] = {"state@1.0.0": {"scope": "shared"}}
    jar(s.s3, parent, child)
    sources = CommittedInputs(s.s3, data_environment="production")
    start = datetime(2000, 9, 22, tzinfo=timezone.utc)

    def publish_history(minute):
        boundary = start + timedelta(minutes=minute)
        generation = sources.selection(child, boundary)
        s.store.publish(
            archive(
                tmp_path,
                child,
                generation=generation,
                parameter_id=boundary.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-snapshot"),
            ),
            ParameterRequirement(child, boundary.date(), generation=generation),
        )

    publish_history(0)
    publish_history(10)
    for minute in (0, 5):
        directory = f"requests/dt=2000-09-22/hour=00/minute={minute:02d}/"
        s.s3.objects[directory + "_SUCCESS"] = b""
        s.s3.objects[directory + "rows.jsonl"] = b"Request contents must not be read by the scheduler"
    s.queue.append({"algorithm": "parent@1.0.0", "training_cutoff_time": (start + timedelta(minutes=10)).isoformat()})
    s.runtime.prepare_target = lambda spec, algorithm, **options: freeze(
        s.s3, algorithm, spec, source_inputs=sources, resolve_algorithm=s.ems.get_algorithm, **options
    )
    s.runtime.observe_inputs = lambda prepared: observe_ready_inputs(
        prepared, source_inputs=sources, parameter_store=s.store
    )
    explanation = explain_readonly(s, monkeypatch)
    assert not any(action["action"] == "submit" for action in explanation["actions"])
    assert "Incomplete replay history" in str(explanation["targets"])
    s.runtime.run()
    assert s.cloud.submissions == 0
    assert s.records() == [{"targets": []}]
    publish_history(5)
    s.runtime.run()
    assert s.cloud.submissions == 1
    assert all(not key.endswith("rows.jsonl") for key in s.s3.reads)
    [config] = s.cloud.configs.values()
    assert json.loads(config["HyperParameters"]["produce"]) == {"parent@1.0.0": True}


def test_published_patch_recovers_before_job_failure_and_advances_once(system, tmp_path):
    s = system
    child = state_child()
    jar(s.s3, child)
    generation = patch_generation()
    request = spec("child@1.0.0")
    request["base_training_cutoff_time"] = generation.base_training_cutoff_time.isoformat()
    prepared = freeze(
        s.s3,
        algorithm("child"),
        request,
        source_inputs=FrozenGeneration(generation),
    )
    root = prepared.root
    s.admit(prepared)
    s.tick(lambda item: InputReadiness(set(item.nodes)))
    [(name, attempt)] = all_attempts(s.coordinator.state).items()
    binding = publish(s, tmp_path, attempt["plan"], root)
    s.cloud.jobs[name] = "Failed"

    s.tick(lambda item: InputReadiness(set(item.nodes)))

    assert s.store.resolve(ParameterRequirement(child, generation.training_cutoff_time.date(), generation=generation))
    assert view(s.coordinator.state, prepared)["status"] == "Succeeded"
    assert s.registrations == [binding]
    s.tick(lambda item: InputReadiness(set(item.nodes)))
    assert s.cloud.submissions == 1


@pytest.mark.parametrize("kind", ["snapshot", "patch"])
def test_revision_registers_with_ems_and_is_discoverable_for_replay(system, tmp_path, kind):
    s = system
    child = state_child()
    jar(s.s3, child)
    generation = snapshot_generation() if kind == "snapshot" else patch_generation()
    request = spec("child@1.0.0")
    if kind == "patch":
        request["base_training_cutoff_time"] = generation.base_training_cutoff_time.isoformat()
    prepared = freeze(
        s.s3,
        algorithm("child"),
        request,
        source_inputs=FrozenGeneration(generation),
    )
    root = prepared.root
    s.admit(prepared)
    s.tick(lambda item: InputReadiness(set(item.nodes)))
    [(name, attempt)] = all_attempts(s.coordinator.state).items()
    publish(s, tmp_path, attempt["plan"], root)
    s.cloud.jobs[name] = "Completed"

    def unavailable(*_, **__):
        raise ConnectionError("EMS unavailable")

    s.coordinator.register_output = unavailable
    with pytest.raises(ExceptionGroup, match="registration failed"):
        s.tick(lambda item: InputReadiness(set(item.nodes)))
    assert s.runtime.record()["targets"]  # Keep completion until registration succeeds, including patches.
    assert view(s.coordinator.state, prepared)["outcomes"][root]["status"] == "Published"
    ems = ParameterRegistry()
    s.coordinator.register_output = EmsOutputRegistrar(ems)
    s.tick(lambda item: InputReadiness(set(item.nodes)))
    assert s.cloud.submissions == 1
    assert s.runtime.record()["targets"] == []
    [payload] = ems.parameters.values()
    assert payload.artifact_type == kind
    assert payload.base_training_cutoff_time == generation.base_training_cutoff_time

    assert s.store.resolve(ParameterRequirement(child, generation.training_cutoff_time, generation=generation))
    assert view(s.coordinator.state, prepared)["status"] == "Succeeded"
    assert payload.algorithm_parameter_id == attempt["plan"]["produce"][root]["parameter_id"]


def test_equivalent_untracked_patch_can_recover_failed_target(system, tmp_path):
    s = system
    child = state_child()
    jar(s.s3, child)
    generation = patch_generation()
    request = spec("child@1.0.0")
    request["base_training_cutoff_time"] = generation.base_training_cutoff_time.isoformat()
    prepared = freeze(s.s3, algorithm("child"), request, source_inputs=FrozenGeneration(generation))
    s.admit(prepared)
    s.tick(lambda item: InputReadiness(set(item.nodes)))
    [(name, attempt)] = all_attempts(s.coordinator.state).items()
    s.cloud.jobs[name] = "Failed"
    s.tick(lambda item: InputReadiness(set(item.nodes)))
    assert algorithm_view(s.coordinator.state, "child")["status"] == "Failed"

    root = prepared.root
    binding = publish(
        s,
        tmp_path,
        attempt["plan"],
        root,
        parameter_id=attempt["plan"]["produce"][root]["parameter_id"] + "duplicate",
    )
    s.tick(lambda item: InputReadiness(set(item.nodes)))
    assert algorithm_view(s.coordinator.state, "child")["status"] == "Succeeded"
    assert target(s.coordinator.state, prepared)["preparation"].bindings[root] == binding
    assert s.cloud.submissions == 1
    assert s.registrations == [binding]


def test_empty_inventory_does_not_create_an_obligation_or_archive(system):
    s = system
    s.runtime.run()
    jar(s.s3, definition("unexpected"))
    s.inventory.append(algorithm("unexpected"))
    s.runtime.run()
    assert s.cloud.submissions == 1
    assert algorithm_view(s.coordinator.state, "unexpected")["status"] == "Active"


def test_repeated_discovery_compares_target_without_an_identifier(system):
    s = system
    jar(s.s3, definition("child"))
    first = spec("child@1.0.0")
    s.queue.append(first)
    s.runtime.run()
    repeated = dict(reversed(list(first.items())))
    s.queue[:] = [repeated]
    s.runtime.run()
    assert s.cloud.submissions == 1
    assert len(s.coordinator.state["targets"]) == 1


def test_persisted_record_contains_only_logical_target_and_attempt_names(system):
    s = system
    jar(s.s3, definition("child"))
    s.queue.append(spec("child@1.0.0"))
    s.runtime.run()
    [name] = s.cloud.jobs
    assert s.runtime.state_store.read() == {
        "targets": [
            {
                "algorithm": "child@1.0.0",
                "training_cutoff_time": "2000-09-16T06:00:00+00:00",
                "root": "child@1.0.0",
                "produce": {"child@1.0.0": True},
                "job_name": name,
                "attempt_count": 1,
            }
        ],
    }
    assert "_pipeline_s3_uri" not in s.cloud.configs[name]["HyperParameters"]
    assert {key for key in s.s3.objects if key.startswith("jobs/")} == {f"jobs/{name}/offline-source/manifest.json"}
    s.runtime.run()
    assert s.cloud.submissions == 1


def test_grouped_child_and_parent_have_one_flat_parent_job_row(system):
    s = system
    parent = definition("parent", {"child": {}})
    jar(s.s3, parent, definition("child"))
    s.queue.append(spec("parent@1.0.0"))
    s.runtime.run()
    [row] = s.records()[-1]["targets"]
    assert row["algorithm"] == row["root"] == "parent@1.0.0"
    assert row["produce"] == {"parent@1.0.0": True, "parent@1.0.0/child": False}
    [attempt] = all_attempts(s.coordinator.state).values()
    assert set(attempt["plan"]["produce"]) == {"parent@1.0.0", "parent@1.0.0/child"}
    s.runtime.run()
    assert s.cloud.submissions == 1
    assert len(s.records()[-1]["targets"]) == 1


def test_delayed_older_target_requires_explicit_backfill(system, tmp_path):

    from hotvect.schedule.admission import discover_committed_targets
    from hotvect.schedule.inputs import observe_ready_inputs
    from hotvect.test.unit.test_training_input_generations import S3 as InputS3
    from hotvect.training.sources import CommittedInputs

    s = system
    input_s3 = InputS3()
    child = definition("child")
    parent = definition("parent", {"child@1.0.0": {"scope": "shared"}})
    for configured in (parent, child):
        configured["hotvect_version"] = "12.0.0"
        configured["parameter_updates"] = {"snapshot_interval": "PT5M"}
        configured["train_data_spec"].update(window="PT5M", lag="PT0S", partition_duration="PT5M")
    jar(s.s3, parent, child)
    until = NOW

    def inputs():
        return CommittedInputs(input_s3, data_environment="production")

    s.runtime.prepare_target = lambda spec, algorithm, **options: freeze(
        s.s3, algorithm, spec, source_inputs=inputs(), **options
    )
    s.runtime.observe_inputs = lambda prepared: observe_ready_inputs(
        prepared, source_inputs=inputs(), parameter_store=s.store
    )
    s.runtime.discover_targets = lambda: discover_committed_targets(
        algorithms=[algorithm("parent")],
        algorithm_definitions=registered_definitions(s.s3),
        source_inputs=inputs(),
        parameter_store=s.store,
        until=until,
    )
    input_s3.marker(NOW - timedelta(minutes=5), root="data/parent-data")
    s.runtime.run()
    assert s.cloud.submissions == 0
    assert s.runtime.state_store.read() == {"targets": []}
    until += timedelta(minutes=5)
    input_s3.marker(until - timedelta(minutes=5), root="data/parent-data")
    s.runtime.run()
    assert s.cloud.submissions == 0
    # Only the older parent's child requirement becomes available.
    generation = inputs().selection(child, NOW)
    s.store.publish(
        archive(
            tmp_path,
            child,
            parameter_id=NOW.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-child"),
            generation=generation,
        ),
        ParameterRequirement(child, NOW.date(), generation=generation),
    )
    s.runtime.run()
    assert s.cloud.submissions == 0
    discover = s.runtime.discover_targets
    s.runtime.discover_targets = lambda: [{"algorithm": "parent@1.0.0", "training_cutoff_time": NOW.isoformat()}]
    s.runtime.submit(worker_registration={"ems_uri": "https://ems.invalid", "ems_token_secret_id": "token"})
    s.runtime.discover_targets = discover
    [config] = s.cloud.configs.values()
    row = json.loads(config["HyperParameters"]["schedule_target"])
    assert row["algorithm"] == "parent@1.0.0"
    assert row["training_cutoff_time"] == NOW.isoformat()
    assert s.cloud.submissions == 1
    s.runtime.run()
    assert s.cloud.submissions == 1


def test_child_row_records_parent_target_and_retires_before_parent_is_ready(system, tmp_path):
    from hotvect.test.unit.test_training_input_generations import S3 as InputS3
    from hotvect.training.sources import CommittedInputs

    s = system
    parent = definition("parent", {"child": {}})
    child = definition("child")
    for configured in (parent, child):
        configured["parameter_updates"] = {"snapshot_interval": "PT5M"}
        configured["train_data_spec"].update(window="PT5M", lag="PT0S", partition_duration="PT5M")
    child["parameter_updates"] = {"snapshot_interval": "P1D"}
    jar(s.s3, parent, child)
    sources = CommittedInputs(InputS3(), data_environment="production")
    s.runtime.prepare_target = lambda spec, algorithm, **options: freeze(
        s.s3, algorithm, spec, source_inputs=sources, **options
    )
    s.runtime.observe_inputs = lambda prepared: InputReadiness({"parent@1.0.0/child"})
    s.queue.append(spec("parent@1.0.0"))
    s.runtime.run()
    [row] = s.records()[-1]["targets"]
    assert row["algorithm"] == "parent@1.0.0"
    assert row["training_cutoff_time"] == NOW.isoformat()
    assert row["root"] == "parent@1.0.0/child"
    [attempt] = all_attempts(s.coordinator.state).values()
    assert attempt["plan"]["produce"]["parent@1.0.0/child"]["parameter_id"].startswith(
        NOW.replace(hour=0, minute=0, second=0).strftime("training_cutoff_time_%Y%m%dT%H%M%SZ")
    )
    s.runtime.run()
    assert s.cloud.submissions == 1
    [prepared] = s.coordinator.preparations().values()
    assert prepared.target_spec()["training_cutoff_time"] == NOW.isoformat()
    [(name, attempt)] = all_attempts(s.coordinator.state).items()
    publish(s, tmp_path, attempt["plan"], "parent@1.0.0/child")
    s.cloud.jobs[name] = "Completed"
    s.runtime.run()
    assert s.runtime.state_store.read() == {"targets": []}
    for key in list(s.s3.objects):
        if key.startswith("jobs/"):
            del s.s3.objects[key]
    s.runtime.run()
    assert s.cloud.submissions == 1
    assert algorithm_view(s.coordinator.state, "parent")["status"] == "Active"


def test_sagemaker_read_failure_preserves_record_and_never_submits_replacement(system, monkeypatch):
    s = system
    jar(s.s3, definition("child"))
    s.queue.append(spec("child@1.0.0"))
    s.runtime.run()
    before = s.runtime.state_store.inspect()

    def unavailable(**_):
        raise ConnectionError("SageMaker unavailable")

    monkeypatch.setattr(s.cloud, "describe_training_job", unavailable)
    with pytest.raises(ConnectionError):
        s.runtime.run()
    assert s.runtime.state_store.inspect() == before
    assert s.cloud.submissions == 1


def test_unknown_job_lookup_aborts_before_isolating_an_invalid_recorded_plan(system, monkeypatch):
    s = system
    jar(s.s3, definition("child"), definition("other"))
    s.queue.extend([spec("child@1.0.0"), spec("other@1.0.0")])
    s.runtime.run()
    child, other = s.runtime.state_store.read()["targets"]
    child["root"] = "child@1.0.0/missing"
    s.runtime.state_store.write({"targets": [child, other]}, started_at=time_ns())
    before = s.runtime.state_store.inspect()
    describe = s.coordinator.jobs.describe

    def unavailable(name):
        if name == other["job_name"]:
            raise ConnectionError("SageMaker unavailable")
        return describe(name)

    monkeypatch.setattr(s.coordinator.jobs, "describe", unavailable)
    with pytest.raises(ConnectionError, match="SageMaker unavailable"):
        s.runtime.run()
    assert s.runtime.state_store.inspect() == before
    assert s.cloud.submissions == 2


def test_malformed_recorded_target_preserves_record_and_never_submits_replacement(system):
    s = system
    jar(s.s3, definition("child"))
    s.queue.append(spec("child@1.0.0"))
    s.runtime.run()
    [recorded] = s.runtime.state_store.read()["targets"]
    recorded["algorithm"] = "child"
    s.runtime.state_store.write({"targets": [recorded]}, started_at=time_ns())
    before = s.runtime.state_store.inspect()

    with pytest.raises(ValueError, match="exact algorithm@version"):
        s.runtime.run()
    assert s.runtime.state_store.inspect() == before
    assert s.cloud.submissions == 1


@pytest.mark.parametrize("dry_run", [False, True])
def test_invalid_restored_shared_dependency_isolates_target_and_preserves_jobs(system, tmp_path, monkeypatch, dry_run):
    s = system
    child = definition("child")
    parent = definition("parent", {"child@1.0.0": {"scope": "shared"}})
    jar(s.s3, parent, child, definition("other"))
    prepared = s.runtime.prepare_target(spec("parent@1.0.0"), algorithm("parent"))
    publish_existing(s, tmp_path, prepared, "parent@1.0.0/child", "child")
    s.queue.append(spec("parent@1.0.0"))
    s.runtime.run()
    [recorded_parent] = s.runtime.state_store.read()["targets"]
    inactive = algorithm("child").model_copy(update={"state": "INACTIVE"})
    s.ems.get_algorithm = lambda name, version: inactive if name == "child" else algorithm(name)
    s.queue.append(spec("other@1.0.0"))

    for _ in range(2):
        if dry_run:
            result = explain_readonly(s, monkeypatch)
            assert "Shared training dependency must be ACTIVE" in str(result["errors"])
            assert recorded_parent["job_name"] in str(result["errors"])
            assert any(item["target"]["algorithm"] == "other@1.0.0" for item in result["targets"])
            assert s.cloud.submissions == 1
        else:
            with pytest.raises(ExceptionGroup, match="reconciliation failed") as failure:
                s.runtime.run()
            assert "Shared training dependency must be ACTIVE" in str(failure.value.exceptions)
            assert recorded_parent in s.runtime.state_store.read()["targets"]
            assert s.cloud.submissions == 2
            assert algorithm_view(s.coordinator.state, "other")["status"] == "Active"

    s.ems.get_algorithm = lambda name, version: algorithm(name)
    s.runtime.run()
    assert s.cloud.submissions == 2
    assert algorithm_view(s.coordinator.state, "parent")["status"] == "Active"
    assert recorded_parent in s.runtime.state_store.read()["targets"]


@pytest.mark.parametrize("reverse", [False, True])
def test_failed_restored_job_plan_preserves_all_jobs_for_its_target(system, reverse):
    s = system
    jar(s.s3, definition("child"), definition("other"))
    s.queue.append(spec("child@1.0.0"))
    s.runtime.run()
    [first] = s.runtime.state_store.read()["targets"]
    second = {
        **first,
        "job_name": "hv-test-unrestorable-child",
        "root": "child@1.0.0/missing",
        "produce": {"child@1.0.0/missing": True},
    }
    s.cloud.jobs[second["job_name"]] = "InProgress"
    s.cloud.configs[second["job_name"]] = s.cloud.configs[first["job_name"]]
    rejection = {
        **first,
        "job_name": "hv-test-rejected-child",
        "submission_error": "Invalid configuration",
    }
    recorded = [first, second, rejection]
    s.runtime.state_store.write({"targets": recorded[::-1] if reverse else recorded}, started_at=time_ns())
    s.queue.append(spec("other@1.0.0"))

    for _ in range(2):
        with pytest.raises(ExceptionGroup, match="reconciliation failed"):
            s.runtime.run()

        saved = s.runtime.state_store.read()["targets"]
        assert first in saved and second in saved
        assert rejection in saved
        assert not any(item["preparation"].root == "child@1.0.0" for item in s.coordinator.state["targets"])
        assert algorithm_view(s.coordinator.state, "other")["status"] == "Active"
        assert s.cloud.submissions == 2


def test_retry_limit_survives_reconstruction_without_saved_job_status(system):
    s = system
    jar(s.s3, definition("child"))
    s.queue.append(spec("child@1.0.0"))
    s.runtime.run()
    [first] = s.cloud.jobs
    s.cloud.jobs[first] = "Failed"
    s.cloud.failure_reasons[first] = "CapacityError: capacity unavailable"
    s.runtime.run()
    [second] = s.cloud.jobs.keys() - {first}
    s.cloud.jobs[second] = "Failed"
    s.cloud.failure_reasons[second] = "CapacityError: capacity unavailable"
    for _ in range(2):
        with pytest.raises(ExceptionGroup, match="reconciliation failed"):
            s.runtime.run()
    assert s.cloud.submissions == 2
    assert [entry["job_name"] for entry in s.runtime.state_store.read()["targets"]] == [second]
    assert s.runtime.state_store.read()["targets"][0]["attempt_count"] == 2


def test_uncreated_submission_error_requires_explicit_retry(system, monkeypatch):
    s = system
    jar(s.s3, definition("child"))
    s.queue.append(spec("child@1.0.0"))
    calls = []

    def reject(**config):
        calls.append(config["TrainingJobName"])
        raise ClientError(
            {"Error": {"Code": "ValidationException", "Message": "Invalid configuration"}}, "CreateTrainingJob"
        )

    monkeypatch.setattr(s.cloud, "create_training_job", reject)
    for _ in range(3):
        with pytest.raises(ExceptionGroup, match="reconciliation failed"):
            s.runtime.run()
    assert len(calls) == 1
    with pytest.raises(ExceptionGroup):
        s.runtime.submit(worker_registration={"ems_uri": "https://ems.invalid", "ems_token_secret_id": "token"})
    assert len(set(calls)) == 2
    [attempt] = s.runtime.state_store.read()["targets"]
    assert attempt["attempt_count"] == 1
    assert "manual" not in attempt
    assert "Invalid configuration" in attempt["submission_error"]


def test_uncreated_private_child_rejection_does_not_block_another_parent(system, monkeypatch):
    s = system
    definitions = [definition("child")]
    for name, days in (("first", 4), ("second", 5)):
        definitions.append(
            definition(
                name,
                {
                    "child": {
                        "number_of_training_days": days,
                    }
                },
            )
        )
    jar(s.s3, *definitions)
    submit = s.cloud.create_training_job

    def reject_first(**config):
        if json.loads(config["HyperParameters"]["schedule_target"])["algorithm"] == "first@1.0.0":
            raise ClientError(
                {"Error": {"Code": "ValidationException", "Message": "Invalid first profile"}}, "CreateTrainingJob"
            )
        submit(**config)

    monkeypatch.setattr(s.cloud, "create_training_job", reject_first)
    s.queue.append(spec("first@1.0.0"))
    with pytest.raises(ExceptionGroup):
        s.runtime.run()
    [rejection] = s.runtime.state_store.read()["targets"]
    assert rejection["algorithm"] == "first@1.0.0"
    s.queue.append(spec("second@1.0.0"))
    with pytest.raises(ExceptionGroup):
        s.runtime.run()
    assert s.cloud.submissions == 1
    [submitted] = s.cloud.configs.values()
    assert json.loads(submitted["HyperParameters"]["schedule_target"])["algorithm"] == "second@1.0.0"


def test_absent_ambiguous_job_reuses_the_recorded_name(system, monkeypatch):
    s = system
    jar(s.s3, definition("child"))
    s.queue.append(spec("child@1.0.0"))
    create = s.cloud.create_training_job
    monkeypatch.setattr(
        s.cloud, "create_training_job", lambda **_: (_ for _ in ()).throw(TimeoutError("Unknown create outcome"))
    )
    with pytest.raises(ExceptionGroup):
        s.runtime.run()
    [attempt] = s.runtime.state_store.read()["targets"]
    before = {key: body for key, body in s.s3.objects.items() if key.startswith("jobs/")}
    monkeypatch.setattr(s.cloud, "create_training_job", create)
    s.runtime.run()
    assert len(s.cloud.jobs) == 1
    assert attempt["job_name"] in s.cloud.jobs
    assert all(s.s3.objects[key] == body for key, body in before.items())


def test_corrupt_accepted_output_does_not_prevent_independent_target_after_restore(system, tmp_path):
    s = system
    jar(s.s3, definition("child"), definition("other"))
    s.queue.append(spec("child@1.0.0"))
    s.runtime.run()
    [attempt] = all_attempts(s.coordinator.state).values()
    binding = publish(s, tmp_path, attempt["plan"], "child@1.0.0")
    s.runtime.run()  # Recover an early publication while its job is still running.
    uri = s.store.uri_for(ParameterRequirement(definition("child"), NOW.date()), binding.parameter_id)
    s.s3.objects[require_s3_uri(uri)[1]] = b"broken ZIP"
    s.queue.append(spec("other@1.0.0"))
    with pytest.raises(ExceptionGroup, match="reconciliation failed"):
        s.runtime.run()
    assert s.cloud.submissions == 2
    assert algorithm_view(s.coordinator.state, "child")["status"] == "Failed"
    assert algorithm_view(s.coordinator.state, "other")["status"] == "Active"


def test_discovery_outage_does_not_prevent_recovery_of_an_existing_job(system, monkeypatch):
    s = system
    jar(s.s3, definition("child"))
    s.queue.append(spec("child@1.0.0"))
    s.runtime.run()
    [job_name] = s.cloud.jobs

    def unavailable():
        raise ConnectionError("Discovery is unavailable")

    monkeypatch.setattr(s.runtime, "discover_targets", unavailable)
    with pytest.raises(ExceptionGroup, match="reconciliation failed"):
        s.runtime.run()
    assert s.cloud.submissions == 1
    assert list(all_attempts(s.coordinator.state)) == [job_name]


def test_deterministic_submission_rejection_does_not_repeat_or_block_other_jobs(system, monkeypatch):
    from botocore.exceptions import ClientError

    s = system
    jar(s.s3, definition("bad"), definition("good"))
    for name in ("bad", "good"):
        s.admit(freeze(s.s3, algorithm(name), spec(name + "@1.0.0")))
    submit = s.cloud.create_training_job

    def reject_bad(**config):
        attempt = all_attempts(s.coordinator.state)[config["TrainingJobName"]]
        if attempt["plan"]["root"] == "bad@1.0.0":
            raise ClientError(
                {"Error": {"Code": "ValidationException", "Message": "Invalid configuration"}},
                "CreateTrainingJob",
            )
        return submit(**config)

    monkeypatch.setattr(s.cloud, "create_training_job", reject_bad)
    for _ in range(2):
        s.tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    assert s.cloud.submissions == 1
    assert algorithm_view(s.coordinator.state, "bad")["status"] == "Failed"
    assert len(all_attempts(s.coordinator.state)) == 2


def test_bad_new_request_does_not_stop_existing_publication_recovery(system, tmp_path):
    s = system
    jar(s.s3, definition("child"))
    s.inventory.append(algorithm("child"))
    s.runtime.run()
    name, attempt = next(iter(all_attempts(s.coordinator.state).items()))
    binding = publish(s, tmp_path, attempt["plan"], "child@1.0.0")
    s.cloud.jobs[name] = "Completed"
    s.queue.append(spec("missing@1.0.0"))
    with pytest.raises(ExceptionGroup, match="reconciliation failed"):
        s.runtime.run()
    assert s.registrations == [binding]
    assert s.cloud.submissions == 1


def test_child_reuse_precedes_containing_job_completion_and_survives_parent_failure(system, tmp_path):
    s = system
    jar(
        s.s3,
        definition("child"),
        definition("parent", {"child": {}}),
        definition("later", {"child": {}}),
    )
    s.inventory.extend([algorithm("parent"), algorithm("child")])
    s.runtime.run()
    name, attempt = next(iter(all_attempts(s.coordinator.state).items()))
    child_path = next(path for path in attempt["plan"]["produce"] if path.endswith("/child"))
    binding = publish(s, tmp_path, attempt["plan"], child_path)
    s.queue.append(spec("later@1.0.0"))
    s.runtime.run()
    assert binding in s.registrations
    later = next(item for item in all_attempts(s.coordinator.state).values() if item["plan"]["root"] == "later@1.0.0")
    assert set(later["plan"]["produce"]) == {"later@1.0.0"}
    s.cloud.jobs[name] = "Failed"
    with pytest.raises(ExceptionGroup, match="reconciliation failed"):
        s.runtime.run()
    for item in list(all_attempts(s.coordinator.state).values())[1:]:
        assert all(not path.endswith("/child") for path in item["plan"]["produce"])


def test_private_child_is_not_joined_across_targets(system):
    s = system
    jar(
        s.s3,
        definition("child"),
        definition("parent", {"child": {}}),
        definition("later", {"child": {}}),
    )
    s.admit(freeze(s.s3, algorithm("parent"), spec("parent@1.0.0")))
    s.admit(freeze(s.s3, algorithm("later"), spec("later@1.0.0")))
    s.tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    produced = sorted(
        path for attempt in all_attempts(s.coordinator.state).values() for path in attempt["plan"]["produce"]
    )
    assert produced == ["later@1.0.0", "later@1.0.0/child", "parent@1.0.0", "parent@1.0.0/child"]


@pytest.mark.parametrize("order", [("child", "parent"), ("parent", "child")])
@pytest.mark.parametrize("private_override", [False, True])
@pytest.mark.parametrize(
    "parent_image,child_image", [(TAG_IMAGE, TAG_IMAGE + "-child"), (IMAGE, IMAGE[:-64] + "b" * 64)]
)
def test_private_child_ignores_other_target_provider_definition_and_profile(
    system, order, private_override, parent_image, child_image
):
    s = system
    child_definition = definition("child")
    child_definition["training_container"] = child_image
    child_definition["algorithm_parameters"] = {"dimensions": 128}
    declaration = {"algorithm_parameters": {"dimensions": 64}} if private_override else {}
    jar(s.s3, child_definition, key="child.jar")
    jar(
        s.s3,
        child_definition,
        {**definition("parent", {"child": declaration}), "training_container": parent_image},
    )
    registered = {
        "parent": algorithm("parent").model_copy(update={"algorithm_training_image_name": parent_image}),
        "child": algorithm("child").model_copy(
            update={
                "absolute_s3_jar_path": "s3://test/child.jar",
                "algorithm_training_image_name": child_image,
            }
        ),
    }
    s.ems.get_algorithm = lambda name, version: registered[name]
    s.runtime.prepare_target = lambda spec, algorithm, **options: freeze(
        s.s3,
        algorithm,
        spec,
        resolve_algorithm=s.ems.get_algorithm,
        **options,
    )
    s.inventory.extend(registered[name] for name in order)

    for _ in range(2):
        s.runtime.run()
        parent = algorithm_target(s.coordinator.state, "parent")["preparation"]
        independent = algorithm_target(s.coordinator.state, "child")["preparation"]
        private = parent.nodes["parent@1.0.0/child"]
        assert private.provider == parent.nodes["parent@1.0.0"].provider == "s3://test/algorithms.jar"
        assert private.profile == parent.nodes["parent@1.0.0"].profile
        assert private.profile != independent.nodes["child@1.0.0"].profile
        assert private.profile["job_definition"]["AlgorithmSpecification"]["TrainingImage"] == parent_image
        assert (
            independent.nodes["child@1.0.0"].profile["job_definition"]["AlgorithmSpecification"]["TrainingImage"]
            == child_image
        )
        assert private.definition["algorithm_parameters"] == {"dimensions": 64 if private_override else 128}
        assert independent.nodes["child@1.0.0"].definition["algorithm_parameters"] == {"dimensions": 128}
        assert parent.producer_for["parent@1.0.0/child"] != independent.producer_for["child@1.0.0"]
        parent_attempt = next(
            attempt
            for attempt in all_attempts(s.coordinator.state).values()
            if attempt["plan"]["root"] == "parent@1.0.0"
        )
        assert set(parent_attempt["plan"]["produce"]) == {"parent@1.0.0", "parent@1.0.0/child"}
        assert s.cloud.submissions == 2


def test_readmitting_same_target_after_child_finishes_does_not_duplicate(system, tmp_path):
    s = system
    jar(s.s3, definition("child"), definition("parent", {"child": {}}))
    early = freeze(s.s3, algorithm("parent"), spec("parent@1.0.0"))
    s.admit(early)
    s.tick(lambda _: InputReadiness({"parent@1.0.0/child"}))
    name, attempt = next(iter(all_attempts(s.coordinator.state).items()))
    publish(s, tmp_path, attempt["plan"], "parent@1.0.0/child")
    s.cloud.jobs[name] = "Completed"
    s.tick(lambda _: InputReadiness(set()))
    late = freeze(s.s3, algorithm("parent"), spec("parent@1.0.0"))
    s.admit(late)
    s.tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    assert s.cloud.submissions == 2


def test_preparation_failure_does_not_record_or_submit_an_attempt(system, monkeypatch):
    s = system
    jar(s.s3, definition("child"))
    s.admit(freeze(s.s3, algorithm("child")))
    prepare = s.coordinator.jobs.prepare
    monkeypatch.setattr(s.coordinator.jobs, "prepare", lambda *_, dry_run=False: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(ExceptionGroup) as failure:
        s.tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    assert failure.value.subgroup(TimeoutError) is not None
    monkeypatch.setattr(s.coordinator.jobs, "prepare", prepare)
    assert not all_attempts(s.coordinator.state)
    s.tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    assert s.cloud.submissions == 1
    assert next(iter(all_attempts(s.coordinator.state).values()))["status"] == "InProgress"


def test_ambiguous_submission_retries_same_recorded_attempt_after_multiple_days(system, monkeypatch):
    s = system
    jar(s.s3, definition("child"), definition("unrelated"))
    s.admit(freeze(s.s3, algorithm("child")))
    create_job = s.cloud.create_training_job
    monkeypatch.setattr(s.cloud, "create_training_job", lambda **_: (_ for _ in ()).throw(TimeoutError()))
    with pytest.raises(ExceptionGroup) as failure:
        s.tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    assert failure.value.subgroup(TimeoutError) is not None
    monkeypatch.setattr(s.cloud, "create_training_job", create_job)
    s.admit(
        freeze(s.s3, algorithm("unrelated"), spec("unrelated@1.0.0")),
    )
    s.tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    attempt = next(item for item in all_attempts(s.coordinator.state).values() if item["plan"]["root"] == "child@1.0.0")
    assert attempt["status"] == "InProgress"
    assert algorithm_view(s.coordinator.state, "child")["status"] == "Active"
    assert s.cloud.submissions == 2
    assert algorithm_view(s.coordinator.state, "unrelated")["status"] == "Active"


def test_new_parent_publication_can_use_another_compatible_child(system, tmp_path):
    s = system
    child, parent = definition("child"), definition("parent", {"child": {}})
    jar(s.s3, child, parent)
    publish_existing(
        s,
        tmp_path,
        freeze(s.s3, algorithm("parent")),
        "parent@1.0.0/child",
        "training_cutoff_time_20000916T000000Z-C42",
    )
    prepared = freeze(s.s3, algorithm("parent"))
    s.admit(prepared)
    stamp = prepared.boundary().strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-")
    child43 = archive(
        tmp_path,
        child,
        parameter_id=stamp + "training_cutoff_time_20000916T000000Z-C43",
        generation=prepared.nodes["parent@1.0.0/child"].generation,
    )
    parent_zip = archive(
        tmp_path, parent, parameter_id=stamp + "P43", generation=prepared.nodes["parent@1.0.0"].generation
    )
    with zipfile.ZipFile(parent_zip, "a") as output, zipfile.ZipFile(child43) as source:
        for name in source.namelist():
            output.writestr(name, source.read(name))
    s.store.publish(parent_zip, prepared.requirement("parent@1.0.0"))
    s.tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    assert not all_attempts(s.coordinator.state)
    assert view(s.coordinator.state, prepared)["status"] == "Succeeded"


def test_removed_resource_interface_is_not_silently_ignored(system):
    jar(system.s3, {**definition("child"), "sagemaker_execution_parameters": {"instance_count": 2}})
    with pytest.raises(ValueError, match="removed sagemaker_execution_parameters"):
        freeze(system.s3, algorithm("child"))


def test_tick_submits_ten_committed_patch_intervals_concurrently_without_history(system):

    from hotvect.schedule.admission import discover_committed_targets
    from hotvect.schedule.inputs import observe_ready_inputs
    from hotvect.test.unit.test_training_input_generations import definition as state_definition

    s = system
    state = state_definition(window="PT15M", lag="PT0S", partition_duration="PT15M", environment="production")
    state["hotvect_version"] = "12.0.0"
    state["training_container"] = IMAGE
    jar(s.s3, state)
    s.inventory.append(algorithm("state"))
    start = datetime(2000, 9, 22, tzinfo=timezone.utc)
    for offset in range(10):
        marker = (start + timedelta(minutes=15 * offset)).strftime("dt=%Y-%m-%d/hour=%H/minute=%M/_SUCCESS")
        s.s3.objects["inputs/events/" + marker] = b""
    sources = CommittedInputs(s.s3, data_environment="production")
    s.runtime.discover_targets = lambda: discover_committed_targets(
        algorithms=s.ems.get_active_algorithms(),
        algorithm_definitions=registered_definitions(s.s3),
        source_inputs=sources,
        parameter_store=s.store,
        until=start + timedelta(minutes=150),
    )
    s.runtime.prepare_target = lambda spec, algorithm, **options: freeze(
        s.s3, algorithm, spec, source_inputs=sources, **options
    )
    s.runtime.observe_inputs = lambda prepared: observe_ready_inputs(
        prepared, source_inputs=sources, parameter_store=s.store
    )

    s.runtime.run()

    assert s.cloud.submissions == 10
    attempts = all_attempts(s.coordinator.state)
    assert len(attempts) == 10
    assert {
        attempt_owner(s.coordinator.state, attempt)["preparation"]
        .nodes["state@1.0.0"]
        .generation.training_cutoff_time.isoformat()
        for attempt in attempts.values()
    } == {(start + timedelta(minutes=15 * offset)).isoformat() for offset in range(1, 11)}
    assert len(s.runtime.state_store.read()["targets"]) == 10
    s.runtime.run()
    assert s.cloud.submissions == 10
