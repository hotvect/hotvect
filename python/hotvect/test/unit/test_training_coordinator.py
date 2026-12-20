import copy
import zipfile
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone

import pytest

from hotvect.input_revisions import Generation, InputWindow, SourcePartition
from hotvect.parameter_store import ArtifactBinding, ParameterArtifact, ParameterStore
from hotvect.schedule.aws import SageMakerJobIntegration
from hotvect.schedule.coordinator import TrainingCoordinator, attempt_plan, new_training_state, target_summary
from hotvect.schedule.inputs import InputReadiness
from hotvect.schedule.jobs import JobObservation, JobSubmissionRejected
from hotvect.training.preparation import PreparedNode, PreparedTraining, Producer

DAY = date(2000, 9, 16)
NOW = datetime(2000, 9, 16, 6, tzinfo=timezone.utc)
DEADLINE = NOW + timedelta(hours=24)
PREFIX = "s3://test/final/"


def readiness(paths):
    return lambda _: InputReadiness(paths)


def target(state, prepared=None):
    candidates = state["targets"]
    if prepared is not None:
        candidates = [item for item in candidates if item["preparation"].same_target(prepared)]
    [selected] = candidates
    return selected


def all_attempts(state):
    return {name: attempt for item in state["targets"] for name, attempt in item["attempts"].items()}


def attempt_owner(state, attempt):
    [owner] = [item for item in state["targets"] if attempt in item["attempts"].values()]
    return owner


def view(state, prepared=None):
    return target_summary(
        target(state, prepared)["preparation"],
        state,
        2,
        SageMakerJobIntegration.retryable_failure,
    )


def publications(state):
    return {
        key: request.bindings[producer.occurrence].to_dict()
        for item in state["targets"]
        for request in [item["preparation"]]
        for key, producer in request.producers.items()
        if producer.occurrence in request.bindings
    }


@pytest.mark.parametrize("remote_status", ["InProgress", "Completed", "Failed", "Stopped"])
def test_corrupt_output_does_not_block_unrelated_training(setup, monkeypatch, remote_status):
    factory, ledger, cloud, store, _, _ = setup
    first = preparation()
    owner = factory()
    owner.admit(first)
    owner.tick(lambda _: InputReadiness(set(first.nodes)))
    name = next(iter(all_attempts(ledger.state)))
    cloud.jobs[name] = remote_status
    cloud.failure_reasons[name] = "CapacityError: unavailable"
    second = preparation(days=1)
    owner.admit(second)
    inspect = store.inspect

    def corrupt(uri):
        if any(
            output["parameter_id"] in uri for output in all_attempts(ledger.state)[name]["plan"]["produce"].values()
        ):
            raise zipfile.BadZipFile("damaged output")
        return inspect(uri)

    monkeypatch.setattr(store, "inspect", corrupt)
    with pytest.raises(ExceptionGroup):
        owner.tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    assert cloud.submissions == 2
    assert all_attempts(ledger.state)[name]["status"] == ("InProgress" if remote_status == "InProgress" else "Failed")
    if remote_status != "InProgress":
        factory().tick(lambda prepared: InputReadiness(set(prepared.nodes)))
        assert cloud.submissions == 2


@pytest.mark.parametrize("newest_ready", ["all", "parent_only", "none"])
def test_newer_target_does_not_discard_older_target(setup, newest_ready):
    factory, ledger, cloud, _, _, _ = setup
    owner = factory()
    previous, latest = preparation(), preparation(days=1)
    for prepared in (previous, latest):
        owner.admit(prepared)
    owner.tick(
        lambda prepared: InputReadiness(
            set(prepared.nodes)
            if prepared.same_target(previous) or newest_ready == "all"
            else {prepared.root}
            if newest_ready == "parent_only"
            else set()
        )
    )
    assert cloud.submissions == (2 if newest_ready == "all" else 1)
    assert target(ledger.state, previous)["attempts"]
    assert view(ledger.state, previous)["status"] == "Active"


def test_running_job_limit_submits_oldest_target_first(setup):
    factory, ledger, cloud, _, _, invocations = setup
    older, newer = preparation(), preparation(days=1)
    owner = factory(max_running_jobs=1)
    for prepared in (newer, older):
        owner.admit(prepared)
    owner.tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    assert cloud.submissions == 1
    [(plan, _)] = invocations
    assert plan.training_cutoff_time == older.training_cutoff_time
    assert target(ledger.state, newer)["attempts"] == {}
    [deferred] = [
        item
        for item, stored in zip(owner.summary(owner.readiness), ledger.state["targets"])
        if stored["preparation"].same_target(newer)
    ]
    assert deferred["outcomes"]["parent@1.0.0"]["reason"] == "Waiting for running-job capacity (max_running_jobs)"

    factory(max_running_jobs=1).tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    assert cloud.submissions == 1
    factory(max_running_jobs=2).tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    assert cloud.submissions == 2
    assert target(ledger.state, newer)["attempts"]


class Ledger:
    def __init__(self):
        self.state = new_training_state()
        self.writes = 0

    def read(self):
        return copy.deepcopy(self.state)

    def write(self, state):
        self.state = copy.deepcopy(state)
        self.writes += 1


class SavedTick(TrainingCoordinator):
    """A test host: persist only at the end of each explicit reconciliation call."""

    def __init__(self, *, state_store, **kwargs):
        self.state_store = state_store
        super().__init__(**kwargs)
        self.state = state_store.read()

    def tick(self, *args, **kwargs):
        try:
            super().tick(*args, **kwargs)
            return copy.deepcopy(self.state)
        finally:
            self.state_store.write(self.state)


class Jobs:
    def __init__(self, ledger, invocations):
        self.jobs = {}
        self.configs = {}
        self.ledger = ledger
        self.invocations = invocations
        self.lose_response = False
        self.submissions = 0
        self.failure_reasons = {}
        self.origins = {}

    retryable_failure = staticmethod(SageMakerJobIntegration.retryable_failure)

    def prepare(self, plan, prepared, name, *, dry_run=False):
        config = {"name": name}
        self.invocations.append((plan, config))
        self.origins[name] = prepared.target_spec()
        return config

    def describe(self, name):
        if name not in self.jobs:
            return None
        return JobObservation(
            self.jobs[name],
            failure_reason=self.failure_reasons.get(name, "Deterministic training failure"),
        )

    def submit(self, name, config):
        assert name == config["name"]
        assert name not in self.jobs
        self.configs[name] = config
        self.jobs[name] = "InProgress"
        self.submissions += 1
        if self.lose_response:
            self.lose_response = False
            raise TimeoutError("Submission response lost")

    def outputs(self, name):
        plan = next(plan for plan, invocation in reversed(self.invocations) if invocation["name"] == name)
        return {path: {"parameter_id": output.parameter_id} for path, output in plan.produce.items() if output.publish}


class Store(ParameterStore):
    prefix = PREFIX

    def __init__(self):
        self.artifacts = {}

    def resolve(self, requirement):
        candidates = self.candidates(requirement)
        return candidates[0] if candidates else None

    def candidates(self, requirement):
        matches = [artifact for artifact in self.artifacts.values() if artifact.rejection(requirement) is None]
        return [artifact.bind(requirement) for artifact in reversed(matches)]

    def uri_for(self, requirement, parameter_id):
        return f"{PREFIX}{requirement.namespace}/1.0.0/{parameter_id}/{parameter_id}-snapshot.zip"

    def inspect(self, uri):
        if uri not in self.artifacts:
            raise FileNotFoundError(uri)
        return self.artifacts[uri]

    def finish(self, plan, path, preparation):
        requirement = preparation.requirement(path)
        metadata = {}
        for occurrence, output in plan["produce"].items():
            if occurrence == path or occurrence.startswith(path + "/"):
                definition = preparation.nodes[occurrence].definition
                metadata[definition["algorithm_name"]] = {
                    "algorithm_definition": definition,
                    "algorithm_name": definition["algorithm_name"],
                    "algorithm_version": "1.0.0",
                    **preparation.nodes[occurrence].generation.to_dict(),
                    "parameter_id": output["parameter_id"],
                    "type": "predict",
                }
        for occurrence in preparation.nodes:
            if occurrence.startswith(path + "/") and occurrence not in plan["produce"]:
                binding = self.resolve(preparation.requirement(occurrence)).to_dict()
                child_uri = self.uri_for(preparation.requirement(occurrence), binding["parameter_id"])
                metadata.update(copy.deepcopy(self.artifacts[child_uri].metadata))
        parameter_id = plan["produce"][path]["parameter_id"]
        uri = self.uri_for(requirement, parameter_id)
        self.artifacts[uri] = ParameterArtifact(uri, metadata, frozenset())


def preparation(*, child_target=True, gpu_child=False, days=0):
    """A parent with one child; a later day is a distinct target with its own producers."""
    parent, child = "parent@1.0.0", "parent@1.0.0/child"
    child_profile = {"instance_type": "gpu"} if gpu_child else {}
    cutoff = NOW + timedelta(days=days)
    suffix = str(days) if days else ""

    def definition(name):
        return {"algorithm_name": name, "algorithm_version": "1.0.0"}

    partition = SourcePartition("train", cutoff - timedelta(hours=1), "s3://test/events/partition/")
    generation = Generation(
        cutoff, "snapshot", {"train": InputWindow(partition.label, cutoff, (partition,), "train", "s3://test/events/")}
    )
    nodes = {
        parent: PreparedNode(
            definition("parent"),
            {"child": child},
            "jar",
            {},
            generation,
        ),
        child: PreparedNode(
            definition("child"),
            {},
            "jar",
            child_profile,
            generation,
            "shared" if child_target else "private",
        ),
    }
    return PreparedTraining(
        cutoff,
        PREFIX,
        parent,
        nodes,
        {
            "p" + suffix: Producer(parent, [parent], True),
            "c" + suffix: Producer(child, [child], child_target),
        },
        {parent: "p" + suffix, child: "c" + suffix},
        {},
        "production",
    )


def test_target_comparison_uses_actual_time_kind_and_input_requirements():
    prepared = preparation()
    root = prepared.root
    base = NOW - timedelta(minutes=5)
    partition = SourcePartition("events", base, "s3://test/events/" + base.strftime("dt=%Y-%m-%d/hour=%H/minute=%M/"))
    window = InputWindow(base, NOW, (partition,), "events", "s3://test/events/")
    generation = Generation(NOW, "patch", {"events": window}, base)
    prepared.nodes[root].generation = generation
    spec = prepared.target_spec()
    assert prepared.matches(spec)
    assert set(spec) == {"algorithm", "training_cutoff_time", "base_training_cutoff_time"}
    assert not prepared.matches({**spec, "training_cutoff_time": (NOW + timedelta(minutes=5)).isoformat()})
    assert not prepared.matches({**spec, "base_training_cutoff_time": (base - timedelta(minutes=5)).isoformat()})
    for other in (
        Generation(NOW, "snapshot", {"events": window}),
        replace(generation, training_cutoff_time=NOW + timedelta(minutes=5)),
        replace(generation, base_training_cutoff_time=base - timedelta(minutes=5)),
        replace(generation, inputs={"events": replace(window, start=base - timedelta(minutes=5))}),
        replace(generation, inputs={"events": replace(window, source_uri="s3://test/other/", partitions=())}),
    ):
        changed = copy.deepcopy(prepared)
        changed.nodes[root].generation = other
        assert not prepared.same_target(changed)
    assert not prepared.matches({**spec, "algorithm": "other@1.0.0"})
    implicit_snapshot = {key: value for key, value in spec.items() if key != "base_training_cutoff_time"}
    assert not prepared.matches(implicit_snapshot)
    prepared.nodes[root].generation = Generation(NOW, "snapshot", {"events": window})
    assert prepared.matches(implicit_snapshot)


@pytest.fixture
def setup():
    ledger = Ledger()
    store = Store()
    registrations = []
    invocations = []
    jobs = Jobs(ledger, invocations)

    def coordinator(*, max_attempts=2, max_running_jobs=None):
        return SavedTick(
            state_store=ledger,
            parameter_store=store,
            jobs=jobs,
            register_output=lambda definition, binding, uri, dry_run=False: (
                None if dry_run else registrations.append(binding)
            ),
            job_prefix="hotvect",
            max_attempts=max_attempts,
            max_running_jobs=max_running_jobs,
        )

    return coordinator, ledger, jobs, store, registrations, invocations


def test_lost_submission_response_reuses_exact_recorded_attempt(setup):
    factory, ledger, cloud, _, _, invocations = setup
    prepared = preparation()
    coordinator = factory()
    coordinator.admit(prepared)
    cloud.lose_response = True
    with pytest.raises(ExceptionGroup) as failure:
        coordinator.tick(readiness(set(prepared.nodes)))
    assert failure.value.subgroup(TimeoutError) is not None
    [attempt] = all_attempts(ledger.state).values()
    assert attempt["status"] is None
    frozen_plan = copy.deepcopy(attempt["plan"])
    expanded_plan = invocations[0][0].to_dict()
    frozen_config = copy.deepcopy(attempt["config"])
    recovered = factory()
    recovered.tick(readiness(set(prepared.nodes)))
    assert cloud.submissions == 1
    assert len(invocations) == 1
    assert len(all_attempts(ledger.state)) == 1
    [resumed] = all_attempts(ledger.state).values()
    assert resumed["plan"] == frozen_plan
    assert attempt_plan(attempt_owner(recovered.state, resumed), resumed).to_dict() == expanded_plan
    assert resumed["config"] == frozen_config


def test_independent_allocations_of_same_target_use_distinct_run_ids(monkeypatch):
    run_ids = iter(["a1B2c3", "d4E5f6"])
    monkeypatch.setattr("hotvect.schedule.coordinator.generate_runid", lambda: next(run_ids))
    attempts = []
    for _ in range(2):
        ledger = Ledger()
        coordinator = SavedTick(
            state_store=ledger,
            parameter_store=Store(),
            jobs=Jobs(ledger, []),
            register_output=lambda *_, **__: None,
            job_prefix="hotvect",
            max_attempts=2,
        )
        prepared = preparation()
        coordinator.admit(prepared)
        coordinator.tick(lambda _: InputReadiness(set(prepared.nodes)))
        [(name, attempt)] = all_attempts(ledger.state).items()
        attempts.append((name, attempt))

    (first_name, first), (second_name, second) = attempts
    assert set(first["plan"]["produce"]) == set(second["plan"]["produce"])
    assert first_name != second_name
    first_ids = {output["parameter_id"] for output in first["plan"]["produce"].values()}
    second_ids = {output["parameter_id"] for output in second["plan"]["produce"].values()}
    assert len(first_ids) == len(second_ids) == 2
    assert first_ids.isdisjoint(second_ids)


def test_job_name_identifies_allocated_outputs_not_serialized_plan(setup):
    factory, ledger, _, _, _, _ = setup
    prepared = preparation()
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [(name, attempt)] = all_attempts(ledger.state).items()
    assert name.startswith("hotvect-")
    for index, path in enumerate(sorted(attempt["plan"]["produce"])):
        assert attempt["plan"]["produce"][path]["parameter_id"].endswith(f"-{name}-{index}")


@pytest.mark.parametrize("wrong_child_id", [False, True])
def test_recovery_of_parent_with_identity_only_bound_child(setup, wrong_child_id):
    factory, ledger, cloud, store, _, _ = setup
    prepared = preparation()
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [(first_name, first)] = all_attempts(ledger.state).items()
    store.finish(first["plan"], "parent@1.0.0/child", prepared)
    cloud.jobs[first_name] = "Failed"
    cloud.failure_reasons[first_name] = "InternalError: infrastructure interruption"
    factory().tick(readiness({"parent@1.0.0"}))
    factory().tick(readiness({"parent@1.0.0"}))
    [(name, attempt)] = [(name, attempt) for name, attempt in all_attempts(ledger.state).items() if name != first_name]
    binding = store.resolve(prepared.requirement("parent@1.0.0/child")).to_dict()
    assert set(binding) == {"parameter_id", "child_parameter_ids"}
    store.finish(attempt["plan"], "parent@1.0.0", prepared)
    cloud.jobs[name] = "Completed"
    uri = store.uri_for(
        prepared.requirement("parent@1.0.0"),
        attempt["plan"]["produce"]["parent@1.0.0"]["parameter_id"],
    )
    if wrong_child_id:
        store.artifacts[uri].metadata["child"]["algorithm_version"] = "wrong-version"
        with pytest.raises(ExceptionGroup) as raised:
            factory().tick(readiness(set(prepared.nodes)))
        assert "version mismatch" in str(raised.value.exceptions[0])
        assert "p" not in publications(ledger.state)
    else:
        state = factory().tick(readiness(set(prepared.nodes)))
        assert view(state)["status"] == "Succeeded"
        assert publications(state)["p"]["child_parameter_ids"] == {"child": binding["parameter_id"]}
    assert cloud.submissions == 2


def test_partial_child_publication_survives_parent_failure(setup):
    factory, ledger, cloud, store, registrations, _ = setup
    prepared = preparation()
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [(name, attempt)] = all_attempts(ledger.state).items()
    store.finish(attempt["plan"], "parent@1.0.0/child", prepared)
    cloud.jobs[name] = "Failed"
    cloud.failure_reasons[name] = "InternalError: infrastructure interruption"
    factory().tick(readiness({"parent@1.0.0"}))
    state = factory().tick(readiness({"parent@1.0.0"}))
    assert len(all_attempts(state)) == 2
    retried = [item for item in all_attempts(state).values() if item["status"] == "InProgress"][0]
    assert set(retried["plan"]["produce"]) == {"parent@1.0.0"}
    assert "bindings" not in retried["plan"]
    assert (
        retried["plan"]["produce"]["parent@1.0.0"]["parameter_id"]
        != attempt["plan"]["produce"]["parent@1.0.0"]["parameter_id"]
    )
    assert (
        store.resolve(prepared.requirement("parent@1.0.0/child")).parameter_id
        == attempt["plan"]["produce"]["parent@1.0.0/child"]["parameter_id"]
    )
    assert registrations[0].parameter_id == attempt["plan"]["produce"]["parent@1.0.0/child"]["parameter_id"]


def test_completed_worker_can_report_reused_outputs_instead_of_allocated_ids(setup, monkeypatch):
    factory, ledger, cloud, store, _, _ = setup
    prepared = preparation()
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [(name, attempt)] = all_attempts(ledger.state).items()
    actual = copy.deepcopy(attempt["plan"])
    for path, output in actual["produce"].items():
        output["parameter_id"] = "existing-child" if path.endswith("/child") else "existing-parent"
    store.finish(actual, "parent@1.0.0/child", prepared)
    store.finish(actual, "parent@1.0.0", prepared)
    monkeypatch.setattr(cloud, "outputs", lambda _: actual["produce"])
    cloud.jobs[name] = "Completed"

    state = factory().tick(readiness(set(prepared.nodes)))

    assert view(state)["status"] == "Succeeded"
    assert cloud.submissions == 1
    assert publications(state)["p"]["parameter_id"] == "existing-parent"
    assert all("existing-" in uri for uri in store.artifacts)


def test_child_registers_before_containing_job_finishes(setup):
    factory, ledger, cloud, store, registrations, _ = setup
    prepared = preparation()
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [(name, attempt)] = all_attempts(ledger.state).items()
    store.finish(attempt["plan"], "parent@1.0.0/child", prepared)
    state = factory().tick(readiness(set(prepared.nodes)))
    assert all_attempts(state)[name]["status"] == "InProgress"
    assert [item.parameter_id for item in registrations] == [
        attempt["plan"]["produce"]["parent@1.0.0/child"]["parameter_id"]
    ]
    assert "c" in publications(state)
    assert "p" not in publications(state)
    assert cloud.submissions == 1


def test_readiness_is_observed_after_recovering_new_child_publication(setup):
    factory, ledger, cloud, store, _, _ = setup
    prepared = preparation(gpu_child=True)
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [attempt] = all_attempts(ledger.state).values()
    store.finish(attempt["plan"], "parent@1.0.0/child", prepared)
    observations = []

    def observe(current):
        assert current.is_satisfied("parent@1.0.0/child")
        observations.append(current.root)
        return InputReadiness({"parent@1.0.0"})

    factory().tick(observe)
    assert observations == [prepared.root]
    assert cloud.submissions == 2


def test_cross_job_internal_child_publishes_without_inventing_an_ems_target(setup):
    factory, ledger, _, store, registrations, _ = setup
    prepared = preparation(child_target=False, gpu_child=True)
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [attempt] = all_attempts(ledger.state).values()
    store.finish(attempt["plan"], "parent@1.0.0/child", prepared)
    state = factory().tick(readiness(set(prepared.nodes)))
    assert "c" in publications(state)
    assert registrations == []
    assert len(all_attempts(state)) == 2


def test_successful_parent_satisfies_unpublished_internal_child(setup):
    factory, ledger, cloud, store, registrations, _ = setup
    prepared = preparation(child_target=False)
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [(name, attempt)] = all_attempts(ledger.state).items()
    assert not attempt["plan"]["produce"]["parent@1.0.0/child"]["publish"]
    store.finish(attempt["plan"], "parent@1.0.0", prepared)
    cloud.jobs[name] = "Completed"
    factory().tick(readiness(set(prepared.nodes)))
    assert cloud.submissions == 1
    assert [binding.parameter_id for binding in registrations] == [
        attempt["plan"]["produce"]["parent@1.0.0"]["parameter_id"]
    ]


def test_registration_failure_retries_registration_without_retraining(setup):
    factory, ledger, cloud, store, registrations, _ = setup
    prepared = preparation(child_target=False)
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [(name, attempt)] = all_attempts(ledger.state).items()
    store.finish(attempt["plan"], "parent@1.0.0", prepared)
    cloud.jobs[name] = "Completed"
    failed = factory()

    def unavailable(*_, **__):
        raise ConnectionError("EMS unavailable")

    failed.register_output = unavailable
    with pytest.raises(ExceptionGroup, match="Training output registration failed") as error:
        failed.tick(readiness(set(prepared.nodes)))
    assert str(error.value.exceptions[0]) == "EMS unavailable"
    assert "p" in publications(ledger.state)
    factory().tick(readiness(set(prepared.nodes)))
    assert cloud.submissions == 1
    assert len(registrations) == 1


def test_ems_failure_does_not_block_ready_consumers(setup):
    factory, ledger, cloud, store, _, _ = setup
    prepared = preparation(gpu_child=True)
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [attempt] = all_attempts(ledger.state).values()
    store.finish(attempt["plan"], "parent@1.0.0/child", prepared)
    recovering = factory()

    def unavailable(*_, **__):
        raise ConnectionError("EMS unavailable")

    recovering.register_output = unavailable
    with pytest.raises(ExceptionGroup, match="registration failed"):
        recovering.tick(readiness(set(prepared.nodes)))
    assert "c" in publications(ledger.state)
    assert cloud.submissions == 2
    parent_attempt = next(
        item for item in all_attempts(ledger.state).values() if item["plan"]["root"] == "parent@1.0.0"
    )
    assert set(parent_attempt["plan"]["produce"]) == {"parent@1.0.0"}


def test_registration_failure_does_not_starve_another_completed_output(setup):
    factory, ledger, cloud, store, _, _ = setup
    prepared = preparation()
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [(name, attempt)] = all_attempts(ledger.state).items()
    for path in attempt["plan"]["produce"]:
        store.finish(attempt["plan"], path, prepared)
    cloud.jobs[name] = "Completed"
    recovering = factory()

    def register(requirement, binding, uri, *, dry_run=False):
        if requirement.definition["algorithm_name"] == "parent":
            raise ConnectionError("Parent registration unavailable")

    recovering.register_output = register
    with pytest.raises(ExceptionGroup, match="registration failed"):
        recovering.tick(readiness(set(prepared.nodes)))
    registered = ledger.state["registered"]
    assert len(registered) == 1
    assert registered[0] == attempt["plan"]["produce"]["parent@1.0.0/child"]["parameter_id"]
    assert cloud.submissions == 1


def test_finished_parent_does_not_prevent_child_registration_retry(setup):
    factory, ledger, cloud, store, _, _ = setup
    prepared = preparation()
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(lambda _: InputReadiness(set(prepared.nodes)))
    [(name, attempt)] = all_attempts(ledger.state).items()
    for path in attempt["plan"]["produce"]:
        store.finish(attempt["plan"], path, prepared)
    cloud.jobs[name] = "Completed"

    def unavailable_child(requirement, binding, uri, *, dry_run=False):
        if requirement.namespace == "child":
            raise ConnectionError("Child registration unavailable")

    coordinator.register_output = unavailable_child
    with pytest.raises(ExceptionGroup, match="registration failed"):
        coordinator.tick(lambda _: InputReadiness(set()))
    assert coordinator.summary()[0]["status"] == "Succeeded"
    assert target(coordinator.state, prepared)
    resumed = factory()
    resumed.tick(lambda _: InputReadiness(set()))
    assert all(
        binding.parameter_id in resumed.state["registered"]
        for binding in target(resumed.state, prepared)["preparation"].bindings.values()
    )
    assert cloud.submissions == 1


def test_tick_write_failure_is_reported_after_registration_effects(setup):
    factory, ledger, cloud, store, registrations, _ = setup
    prepared = preparation()
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [(name, attempt)] = all_attempts(ledger.state).items()
    for path in attempt["plan"]["produce"]:
        store.finish(attempt["plan"], path, prepared)
    cloud.jobs[name] = "Completed"

    def failed_save(state, **_):
        raise ConnectionError("Snapshot write failed")

    ledger.write = failed_save
    with pytest.raises(ConnectionError, match="Snapshot write failed"):
        factory().tick(readiness(set(prepared.nodes)))
    assert len(registrations) == 2
    assert registrations[0].parameter_id in {item["parameter_id"] for item in attempt["plan"]["produce"].values()}


def test_submission_does_not_scan_unowned_remote_jobs(setup):
    factory, _, cloud, _, _, _ = setup
    cloud.jobs["another-coordinator-job"] = "InProgress"
    prepared = preparation()
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    assert cloud.submissions == 1


@pytest.mark.parametrize("remote_status", ["InProgress", "Stopping"])
def test_published_child_unblocks_parent_before_its_job_ends(setup, remote_status):
    factory, ledger, cloud, store, _, _ = setup
    prepared = preparation(gpu_child=True)
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    name, attempt = next(iter(all_attempts(ledger.state).items()))
    store.finish(attempt["plan"], "parent@1.0.0/child", prepared)
    cloud.jobs[name] = remote_status
    factory().tick(readiness(set(prepared.nodes)))
    assert cloud.submissions == 2
    assert all_attempts(ledger.state)[name]["status"] == remote_status
    cloud.jobs[name] = "Completed"
    factory().tick(readiness(set(prepared.nodes)))
    assert cloud.submissions == 2


def test_recovery_only_pass_does_not_submit_new_ready_target(setup):
    factory, ledger, cloud, _, _, _ = setup
    prepared = preparation()
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(lambda _: InputReadiness(set(prepared.nodes)), submit_new=False)
    assert all_attempts(ledger.state) == {}
    assert cloud.submissions == 0

    factory().tick(lambda _: InputReadiness(set(prepared.nodes)))
    assert cloud.submissions == 1


def test_completed_job_missing_publication_is_an_error(setup):
    factory, ledger, cloud, _, _, _ = setup
    prepared = preparation()
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    name = next(iter(all_attempts(ledger.state)))
    cloud.jobs[name] = "Completed"
    state = factory().tick(readiness(set(prepared.nodes)))
    assert view(state)["status"] == "Failed"
    assert "missing a required final output" in all_attempts(state)[name]["failure_reason"]
    assert cloud.submissions == 1


@pytest.mark.parametrize("error_type", [FileNotFoundError, ValueError, ConnectionError])
def test_completed_result_failure_preserves_cause_and_does_not_retrain(setup, monkeypatch, error_type):
    factory, ledger, cloud, _, _, _ = setup
    prepared = preparation()
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [name] = cloud.jobs
    cloud.jobs[name] = "Completed"

    def fail(_):
        raise error_type("Cannot read completed result")

    monkeypatch.setattr(cloud, "outputs", fail)
    with pytest.raises(ExceptionGroup) as raised:
        factory().tick(readiness(set(prepared.nodes)))
    assert any(isinstance(error, error_type) for error in raised.value.exceptions)
    attempt = all_attempts(ledger.state)[name]
    if error_type is ConnectionError:
        assert attempt["status"] == "InProgress"
        assert "failure_reason" not in attempt
    else:
        assert attempt["status"] == "Failed"
        assert attempt["failure_reason"] == "Cannot read completed result"
        factory().tick(readiness(set(prepared.nodes)))
    assert cloud.submissions == 1


def test_waits_for_inputs_and_starts_after_multiple_days(setup):
    factory, ledger, cloud, _, _, _ = setup
    prepared = preparation(gpu_child=True)
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(lambda _: InputReadiness(set()))
    later = factory()
    state = later.tick(readiness(set()))
    assert view(state)["status"] == "Active"
    assert view(state)["outcomes"]["parent@1.0.0"]["status"] == "Waiting"
    assert cloud.submissions == 0
    later.tick(readiness(set(prepared.nodes)))
    assert cloud.submissions == 1
    assert target(ledger.state)["preparation"].training_cutoff_time == NOW


@pytest.mark.parametrize("remote_status", ["InProgress", "Stopping"])
def test_job_lifetime_and_retry_follow_backend_not_elapsed_time(setup, remote_status):
    factory, ledger, cloud, _, _, _ = setup
    prepared = preparation(gpu_child=True)
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [name] = cloud.jobs
    cloud.jobs[name] = remote_status
    later = factory()
    state = later.tick(readiness(set(prepared.nodes)))
    assert view(state)["status"] == "Active"
    assert all_attempts(state)[name]["status"] == remote_status
    assert cloud.submissions == 1

    cloud.jobs[name] = "Stopped"
    state = later.tick(readiness(set(prepared.nodes)))
    assert all_attempts(state)[name]["status"] == "Stopped"
    assert cloud.submissions == 1
    assert view(state)["status"] == "Failed"


def test_recovers_lost_submission_response_after_multiple_days(setup):
    factory, ledger, cloud, _, _, _ = setup
    prepared = preparation(gpu_child=True)
    coordinator = factory()
    coordinator.admit(prepared)
    cloud.lose_response = True
    with pytest.raises(ExceptionGroup) as failure:
        coordinator.tick(readiness(set(prepared.nodes)))
    assert failure.value.subgroup(TimeoutError) is not None
    [name] = cloud.jobs
    config = copy.deepcopy(cloud.configs[name])
    state = factory().tick(readiness(set(prepared.nodes)))
    assert view(state)["status"] == "Active"
    assert all_attempts(state)[name]["status"] == "InProgress"
    assert all_attempts(state)[name]["config"] == config
    assert cloud.submissions == 1


def test_repeated_admission_of_finished_target_does_not_repeat_execution(setup):
    factory, ledger, cloud, store, _, _ = setup
    prepared = preparation(child_target=False)
    coordinator = factory()
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [(name, attempt)] = all_attempts(ledger.state).items()
    store.finish(attempt["plan"], "parent@1.0.0", prepared)
    cloud.jobs[name] = "Completed"
    coordinator = factory()
    state = coordinator.tick(readiness(set(prepared.nodes)))
    assert view(state)["status"] == "Succeeded"
    assert ledger.state["registered"]
    assert "completed" not in ledger.state
    resumed = factory()
    resumed.admit(prepared)
    resumed.tick(readiness(set(prepared.nodes)))
    assert cloud.submissions == 1
    assert view(resumed.state, prepared)["status"] == "Succeeded"


def test_registration_receipt_contains_only_the_acknowledged_parameter_id(setup):
    factory, ledger, _, _, registrations, _ = setup
    coordinator = factory()
    prepared = preparation()
    binding = ArtifactBinding("same-id", {})
    child = prepared.requirement("parent@1.0.0/child")
    assert coordinator._try_register(child, binding) is None
    assert coordinator._try_register(child, binding) is None
    assert registrations == [binding]
    assert coordinator.state["registered"] == ["same-id"]


def test_completed_child_is_not_failed_again_when_its_original_attempt_exhausts(setup):
    factory, ledger, cloud, store, _, _ = setup
    prepared = preparation()
    coordinator = factory(max_attempts=1)
    coordinator.admit(prepared)
    coordinator.tick(readiness(set(prepared.nodes)))
    [(name, attempt)] = all_attempts(ledger.state).items()
    store.finish(attempt["plan"], "parent@1.0.0/child", prepared)
    cloud.jobs[name] = "Failed"
    state = factory(max_attempts=1).tick(readiness(set(prepared.nodes)))
    assert view(state)["outcomes"]["parent@1.0.0"]["status"] == "Failed"
    assert target(state)["preparation"].bindings["parent@1.0.0/child"]


def test_distinct_parents_share_one_child_attempt(setup):
    factory, ledger, cloud, store, _, _ = setup
    first = preparation(gpu_child=True)
    first_root = first.root
    first.nodes[first_root + "/child"].scope = "shared"
    other, child = "other@1.0.0", "other@1.0.0/child"
    second = PreparedTraining(
        DAY,
        PREFIX,
        other,
        {
            other: replace(
                first.nodes[first_root],
                definition={"algorithm_name": "other", "algorithm_version": "1.0.0"},
                children={"child": child},
            ),
            child: copy.deepcopy(first.nodes[first_root + "/child"]),
        },
        {
            "other": Producer(other, [other], True),
            "c": Producer(child, [child], True),
        },
        {other: "other", child: "c"},
        {},
        "production",
    )
    coordinator = factory()
    coordinator.admit(first)
    coordinator.admit(second)
    assert len(coordinator.state["targets"]) == 2
    coordinator.tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    assert cloud.submissions == 1
    [(name, attempt)] = all_attempts(ledger.state).items()
    assert set(attempt["plan"]["produce"]) == {first_root + "/child"}
    store.finish(attempt["plan"], first_root + "/child", first)
    cloud.jobs[name] = "Completed"
    coordinator.tick(lambda prepared: InputReadiness(set(prepared.nodes)))
    assert cloud.submissions == 3  # One child, then two independent parents.
    first_target, second_target = target(ledger.state, first), target(ledger.state, second)
    assert first_target["preparation"].bindings[first_root + "/child"] == second_target["preparation"].bindings[child]
    assert len(first_target["attempts"]) == 2 and len(second_target["attempts"]) == 1


def test_repeat_admission_keeps_original_frozen_preparation(setup):
    factory, ledger, _, _, _, _ = setup
    coordinator = factory()
    coordinator.admit(preparation())
    assert ledger.writes == 0
    admitted = target(coordinator.state)["preparation"]
    assert admitted == preparation()
    assert coordinator.summary()[0]["status"] == "Active"
    coordinator.admit(preparation())
    assert ledger.writes == 0
    coordinator.admit(preparation(child_target=False))
    assert admitted == preparation()


@pytest.mark.parametrize(
    "status,reason,retry",
    [
        ("Failed", "CapacityError: unavailable", True),
        ("Failed", "InsufficientInstanceCapacity: unavailable", True),
        ("Failed", "InternalServerError: infrastructure interruption", True),
        ("Failed", "InternalError: infrastructure interruption", True),
        ("Failed", "AlgorithmError: invalid input", False),
        ("Failed", "", False),
        ("Stopped", "CapacityError: unavailable", False),
        ("Completed", "", False),  # No final output is not permission to retrain.
    ],
)
def test_each_tick_derives_retry_from_failure_facts_without_saved_decisions(setup, status, reason, retry):
    factory, ledger, jobs, _, _, _ = setup
    prepared = preparation()
    owner = factory()
    owner.admit(prepared)
    owner.tick(lambda _: InputReadiness(set(prepared.nodes)))
    [name] = jobs.jobs
    jobs.jobs[name] = status
    jobs.failure_reasons[name] = reason

    # Recovery can save a failure before the next tick considers a new attempt.
    factory().tick(lambda _: InputReadiness(set()), submit_new=False)
    failed = all_attempts(ledger.read())[name]
    assert "remote_status" not in failed
    assert "retryable" not in failed
    assert "retry_at" not in failed
    if status == "Failed" and reason:
        assert failed["failure_reason"] == reason

    factory().tick(lambda _: InputReadiness(set(prepared.nodes)))
    assert jobs.submissions == (2 if retry else 1)
    if retry:
        [new_name] = jobs.jobs.keys() - {name}
        jobs.jobs[new_name] = "Failed"
        jobs.failure_reasons[new_name] = reason
    for _ in range(2):
        factory().tick(lambda _: InputReadiness(set(prepared.nodes)))
    assert jobs.submissions == (2 if retry else 1)
    assert view(ledger.state, prepared)["status"] == "Failed"


@pytest.mark.parametrize("reason", ["Invalid execution resources", "CapacityError: invalid requested resource"])
def test_definitive_backend_rejection_is_terminal_without_retry(setup, monkeypatch, reason):
    factory, ledger, jobs, _, _, _ = setup
    prepared = preparation()
    coordinator = factory()
    coordinator.admit(prepared)

    def reject(name, config):
        assert all_attempts(coordinator.state)[name]["status"] is None
        assert name not in all_attempts(ledger.state)
        raise JobSubmissionRejected(reason)

    monkeypatch.setattr(jobs, "submit", reject)
    coordinator.tick(lambda _: InputReadiness(set(prepared.nodes)))
    [attempt] = all_attempts(ledger.state).values()
    assert attempt["status"] == "Failed"
    assert "retryable" not in attempt
    assert attempt["failure_reason"] == f"Job submission rejected: {reason}"
    factory().tick(lambda _: InputReadiness(set(prepared.nodes)))
    assert len(all_attempts(ledger.state)) == 1
    assert view(ledger.state, prepared)["status"] == "Failed"
