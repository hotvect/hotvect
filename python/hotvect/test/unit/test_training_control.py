"""Recover outstanding jobs from the current record of a serialized timer."""

import copy
import json
from datetime import timedelta
from time import time_ns
from types import SimpleNamespace

import pytest

from hotvect.input_revisions import Generation, InputWindow, SourcePartition
from hotvect.parameter_store import ArtifactBinding, ParameterRequirement
from hotvect.schedule.coordinator import TrainingCoordinator
from hotvect.schedule.inputs import InputReadiness
from hotvect.schedule.runtime import TrainingRuntime
from hotvect.schedule.state import S3TickState, new_tick_record
from hotvect.test.unit.test_training_coordinator import NOW, Jobs, Store, all_attempts, preparation
from hotvect.test.unit.test_training_requests import S3

CONTROL = "s3://test/control"


def test_older_completion_and_crash_recovery_register_history_without_local_promotion_state():
    registrations = []

    def coordinator():
        return TrainingCoordinator(
            parameter_store=Store(),
            jobs=Jobs(None, []),
            register_output=lambda requirement, binding, uri, dry_run=False: None
            if dry_run
            else registrations.append((requirement.generation.training_cutoff_time, binding.parameter_id)),
            job_prefix="test",
            max_attempts=2,
        )

    def requirement(cutoff):
        window = InputWindow(
            cutoff - timedelta(minutes=5),
            cutoff,
            (SourcePartition("train", cutoff - timedelta(minutes=5), "s3://test/data/batch/"),),
            "train",
            "s3://test/data/",
        )
        return ParameterRequirement(
            {"algorithm_name": "child", "algorithm_version": "1.0.0"},
            cutoff,
            generation=Generation(cutoff, "snapshot", {"train": window}),
        )

    recent, old = requirement(NOW), requirement(NOW - timedelta(minutes=5))
    first = coordinator()
    assert first._try_register(recent, ArtifactBinding("newer", {})) is None
    assert first._try_register(old, ArtifactBinding("older", {})) is None
    # No saved receipt survives this simulated crash. EMS, not a local guard,
    # owns immutable registration and selection by logical time.
    recovered = coordinator()
    assert recovered._try_register(old, ArtifactBinding("older", {})) is None
    assert registrations == [
        (NOW, "newer"),
        (old.generation.training_cutoff_time, "older"),
        (old.generation.training_cutoff_time, "older"),
    ]
    assert "promotions" not in first.state


def record_attempt(state, algorithm="child"):
    entry = {
        "algorithm": f"{algorithm}@1.0.0",
        "training_cutoff_time": NOW.isoformat(),
        "job_name": algorithm + "-job",
        "attempt_count": 1,
    }
    state["targets"].append(entry)
    return entry


def test_every_write_is_immutable_and_latest_record_is_complete(monkeypatch):
    client = S3()
    control = S3TickState(client, CONTROL, "training")
    outstanding = new_tick_record()
    entry = record_attempt(outstanding)
    control.write(outstanding, started_at=100)
    before = dict(client.objects)
    control.write(outstanding, started_at=200)
    assert control.read() == {"targets": [entry]}
    assert all(client.objects[key] == body for key, body in before.items())
    control.write(new_tick_record(), started_at=300)
    assert control.read() == new_tick_record()
    assert len(client.objects) == 3


def test_recovery_lists_pages_but_downloads_only_the_latest_tick(monkeypatch):
    client = S3()
    control = S3TickState(client, CONTROL, "training")
    state = new_tick_record()
    for started_at in range(1100):
        control.write(state, started_at=started_at)
    client.reads.clear()
    calls = []

    def pages(**kwargs):
        calls.append(kwargs)
        keys = sorted(client.objects)
        yield {"Contents": [{"Key": key} for key in keys[:1000]]}
        yield {"Contents": [{"Key": key} for key in keys[1000:]]}

    monkeypatch.setattr(client, "paginate", pages)
    assert control.read() == state
    assert len(calls) == 1
    assert client.reads == [max(client.objects)]


def test_old_tick_finishing_last_does_not_replace_newer_tick():
    client = S3()
    one, two = S3TickState(client, CONTROL, "training"), S3TickState(client, CONTROL, "training")
    first, second = one.read(), two.read()
    record_attempt(first, "one")
    record_attempt(second, "two")
    two.write(second, started_at=200)
    one.write(first, started_at=100)
    assert len(client.objects) == 2
    # Concurrent ticks may lose a job reference and later duplicate that work.
    assert one.read() == second
    assert two.read() == second


def test_identical_start_times_still_get_independent_immutable_files(monkeypatch):
    client = S3()
    ids = iter(["abc", "def"])
    monkeypatch.setattr("hotvect.schedule.state.generate_runid", lambda: next(ids))
    for _ in range(2):
        S3TickState(client, CONTROL, "training").write(new_tick_record(), started_at=100)
    assert len(client.objects) == 2
    assert S3TickState(client, CONTROL, "training").read() == new_tick_record()


def test_lifecycle_expiry_removes_facts_instead_of_carrying_them_in_new_ticks():
    client = S3()
    control = S3TickState(client, CONTROL, "training")
    old, current = new_tick_record(), new_tick_record()
    record_attempt(old, "old")
    record_attempt(current)
    control.write(old, started_at=100)
    control.write(current, started_at=200)
    assert control.read() == current
    del client.objects[min(client.objects)]
    assert control.read() == current
    control.write(new_tick_record(), started_at=300)
    del client.objects[min(client.objects)]
    assert control.read() == new_tick_record()


def test_corrupt_old_tick_is_not_read():
    client = S3()
    control = S3TickState(client, CONTROL, "training")
    for timestamp in (100, 200):
        control.write(new_tick_record(), started_at=timestamp)
    client.objects[min(client.objects)] = b"broken"
    assert control.read() == new_tick_record()


def test_overlapping_ticks_submit_independently_without_output_collisions(monkeypatch):
    client, jobs, store = S3(), Jobs(None, []), Store()
    one, two = runtime(client, jobs, store), runtime(client, jobs, store)
    starts = iter([100, 200, 300])
    monkeypatch.setattr("hotvect.schedule.runtime.time_ns", lambda: next(starts))
    prepare = jobs.prepare

    def overlap(plan, prepared, name, *, dry_run=False):
        monkeypatch.setattr(jobs, "prepare", prepare)
        two.run()
        return prepare(plan, prepared, name, dry_run=dry_run)

    monkeypatch.setattr(jobs, "prepare", overlap)
    one.run()
    assert jobs.submissions == 2
    assert len(client.objects) == 2
    plans = [plan for plan, _ in jobs.invocations]
    output_ids = [output.parameter_id for plan in plans for output in plan.produce.values()]
    assert len(set(output_ids)) == len(output_ids) == 4
    targets = S3TickState(client, CONTROL, "training").read()["targets"]
    assert len(targets) == 1
    assert targets[0]["job_name"] in jobs.jobs
    runtime(client, jobs, store).run()
    assert jobs.submissions == 2
    assert len(S3TickState(client, CONTROL, "training").read()["targets"]) == 1


@pytest.mark.parametrize("accepted", [False, True])
def test_lost_tick_response_leaves_no_lock_or_partial_record(monkeypatch, accepted):
    client = S3()
    control = S3TickState(client, CONTROL, "training")
    original = control.read()
    control.write(original, started_at=time_ns())
    updated = copy.deepcopy(original)
    record_attempt(updated)
    put = client.put_object

    def lose_response(**kwargs):
        if accepted:
            put(**kwargs)
        raise TimeoutError("Tick record response lost")

    monkeypatch.setattr(client, "put_object", lose_response)
    with pytest.raises(TimeoutError):
        control.write(updated, started_at=time_ns())
    monkeypatch.setattr(client, "put_object", put)
    assert S3TickState(client, CONTROL, "training").read() == (updated if accepted else original)
    control.write(updated, started_at=time_ns())
    assert control.read() == updated


def test_corrupt_latest_tick_fails_without_falling_back_or_writing():
    client = S3()
    control = S3TickState(client, CONTROL, "training")
    control.write(new_tick_record(), started_at=time_ns())
    client.objects[max(client.objects)] = b"broken"
    before = dict(client.objects)
    with pytest.raises(ValueError):
        control.read()
    assert client.objects == before


def test_missing_ticks_are_empty_state_even_with_old_job_files():
    client = S3()
    client.objects["control/jobs/unrecorded/inputs/pipeline.json"] = b"{}"
    before = dict(client.objects)
    assert S3TickState(client, CONTROL, "training").read() == new_tick_record()
    assert client.objects == before


def runtime(client, jobs, store, *, prepared=None):
    prepared = prepared or preparation()
    coordinator = TrainingCoordinator(
        parameter_store=store,
        jobs=jobs,
        register_output=lambda *_, **__: None,
        job_prefix="test",
        max_attempts=2,
    )
    return TrainingRuntime(
        coordinator=coordinator,
        state_store=S3TickState(client, CONTROL, "training"),
        ems=SimpleNamespace(get_algorithm=lambda *_: None),
        prepare_target=lambda **_: copy.deepcopy(prepared),
        observe_inputs=lambda item: InputReadiness(set(item.nodes)),
        discover_initial_targets=lambda _: [],
        discover_targets=lambda: [
            {
                "algorithm": prepared.root,
                "training_cutoff_time": NOW.isoformat(),
            }
        ],
    )


def test_tick_saves_jobs_after_submission_and_recovers_them(monkeypatch):
    client, jobs, store = S3(), Jobs(None, []), Store()
    submit = jobs.submit

    def unreserved(name, config):
        assert not client.objects
        submit(name, config)

    monkeypatch.setattr(jobs, "submit", unreserved)
    runtime(client, jobs, store).run()
    assert jobs.submissions == 1
    state = S3TickState(client, CONTROL, "training").read()
    [item] = state["targets"]
    assert item["job_name"] == next(iter(jobs.jobs))
    assert len(client.objects) == 1
    runtime(client, jobs, store).run()
    assert jobs.submissions == 1
    assert len(client.objects) == 2


def test_lost_submission_response_is_saved_and_same_job_is_recovered():
    client, jobs, store = S3(), Jobs(None, []), Store()
    jobs.lose_response = True
    with pytest.raises(ExceptionGroup) as failure:
        runtime(client, jobs, store).run()
    assert failure.value.subgroup(TimeoutError) is not None
    assert len(client.objects) == 1
    saved = S3TickState(client, CONTROL, "training").read()
    runtime(client, jobs, store).run()
    assert jobs.submissions == 1
    assert S3TickState(client, CONTROL, "training").read() == saved


def test_death_before_saving_can_duplicate_a_job_but_not_its_output_ids(monkeypatch):
    client, jobs, store = S3(), Jobs(None, []), Store()
    tick = runtime(client, jobs, store)

    def failed_save(*_, **__):
        raise ConnectionError("No tick record survived")

    monkeypatch.setattr(tick.state_store, "write", failed_save)
    with pytest.raises(ConnectionError):
        tick.run()
    assert jobs.submissions == 1
    assert not client.objects
    runtime(client, jobs, store).run()
    assert jobs.submissions == 2
    ids = [output.parameter_id for plan, _ in jobs.invocations for output in plan.produce.values()]
    assert len(ids) == len(set(ids)) == 4


def test_published_parameters_survive_an_unrecorded_attempt(monkeypatch):
    client, jobs, store = S3(), Jobs(None, []), Store()
    prepared = preparation(child_target=False)
    tick = runtime(client, jobs, store, prepared=prepared)

    def failed_save(*_, **__):
        raise ConnectionError("No tick record survived")

    monkeypatch.setattr(tick.state_store, "write", failed_save)
    with pytest.raises(ConnectionError):
        tick.run()
    [attempt] = all_attempts(tick.coordinator.state).values()
    root = prepared.root
    store.finish(attempt["plan"], root, prepared)
    result = runtime(client, jobs, store, prepared=prepared).run()
    assert jobs.submissions == 1
    assert result[0]["status"] == "Succeeded"


def test_late_unrecorded_success_can_recover_a_recorded_failed_request(monkeypatch):
    client, jobs, store = S3(), Jobs(None, []), Store()
    prepared = preparation(child_target=False)
    first = runtime(client, jobs, store, prepared=prepared)

    def failed_save(*_, **__):
        raise ConnectionError("Tick record lost")

    monkeypatch.setattr(first.state_store, "write", failed_save)
    with pytest.raises(ConnectionError):
        first.run()
    [unrecorded] = all_attempts(first.coordinator.state).values()
    runtime(client, jobs, store, prepared=prepared).run()
    [attempt] = S3TickState(client, CONTROL, "training").read()["targets"]
    recorded_name = attempt["job_name"]
    jobs.jobs[recorded_name] = "Failed"
    with pytest.raises(ExceptionGroup, match="reconciliation failed"):
        runtime(client, jobs, store, prepared=prepared).run()
    assert S3TickState(client, CONTROL, "training").read()["targets"][0]["job_name"] == recorded_name

    store.finish(unrecorded["plan"], prepared.root, prepared)
    result = runtime(client, jobs, store, prepared=prepared).run()
    assert result[0]["status"] == "Succeeded"
    assert jobs.submissions == 2


def test_failed_target_is_reported_every_tick():
    client, jobs, store = S3(), Jobs(None, []), Store()
    runtime(client, jobs, store).run()
    [name] = jobs.jobs
    jobs.jobs[name] = "Failed"
    for _ in range(3):
        with pytest.raises(ExceptionGroup, match="reconciliation failed"):
            runtime(client, jobs, store).run()
        assert len(json.loads(client.objects[max(client.objects)])["targets"]) == 1
    assert jobs.submissions == 1
    [entry] = S3TickState(client, CONTROL, "training").read()["targets"]
    assert entry["job_name"] == name


@pytest.mark.parametrize("failure", [PermissionError("Access denied"), ValueError("Invalid tick record")])
def test_state_read_failure_does_not_submit_or_save(monkeypatch, failure):
    client, jobs, store = S3(), Jobs(None, []), Store()
    tick = runtime(client, jobs, store)

    def failed_read():
        raise failure

    monkeypatch.setattr(tick.state_store, "read", failed_read)
    with pytest.raises(type(failure)):
        tick.run()
    assert jobs.submissions == 0
    assert not client.objects
