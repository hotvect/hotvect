"""Manual commands submit once, independently of scheduler recovery."""

import copy
from datetime import timedelta

import pytest
from botocore.exceptions import ClientError

from hotvect.input_revisions import parse_time
from hotvect.parameter_store import ParameterRequirement
from hotvect.s3_utils import require_s3_uri
from hotvect.schedule import training
from hotvect.schedule.admission import discover_committed_targets
from hotvect.schedule.config import ScheduleConfig
from hotvect.schedule.inputs import InputReadiness
from hotvect.schedule.timing import scheduled_cutoffs
from hotvect.test.unit.test_training_aws import Ems as ParameterRegistry
from hotvect.test.unit.test_training_cli import document
from hotvect.test.unit.test_training_coordinator import NOW, all_attempts
from hotvect.test.unit.test_training_execution import archive
from hotvect.test.unit.test_training_input_generations import definition as state_definition
from hotvect.test.unit.test_training_requests import IMAGE, algorithm, definition, jar, registered_definitions, spec
from hotvect.test.unit.test_training_runtime import publish, publish_existing
from hotvect.test.unit.test_training_runtime import system as training_system
from hotvect.training.sources import CommittedInputs

system = training_system


def failed(system, reason="AlgorithmError: bad configuration"):
    name = next(reversed(system.cloud.jobs))
    system.cloud.jobs[name] = "Failed"
    system.cloud.failure_reasons[name] = reason
    return name


def submit(system, *, dry_run=False):
    return system.runtime.submit(
        worker_registration={"ems_uri": "https://ems.invalid", "ems_token_secret_id": "dev/ems/token"},
        dry_run=dry_run,
    )


def forbid_recovery(system):
    def forbidden(*_, **__):
        raise AssertionError("Manual submission must not read or write tick snapshots")

    system.runtime.state_store.read = forbidden
    system.runtime.state_store.write = forbidden


@pytest.mark.parametrize("operation", [training.retry, training.backfill])
def test_manual_training_requires_worker_credentials_before_aws_access(monkeypatch, operation):
    raw = document()
    del raw["experiment_management"]["worker_token_secret_id"]

    def forbidden(*_, **__):
        raise AssertionError("Check worker credentials before AWS access")

    monkeypatch.setattr(training, "aws_clients", forbidden)
    bounds = {"start": NOW} if operation is training.backfill else {}
    with pytest.raises(ValueError, match="worker_token_secret_id"):
        operation(ScheduleConfig.from_dict(raw), **bounds)


def test_manual_submission_uses_no_recovery_state_and_worker_registers(system):
    s = system
    jar(s.s3, definition("parent"))
    s.queue.append(spec("parent@1.0.0"))
    forbid_recovery(s)
    [result] = submit(s)
    [name] = result["jobs"]
    assert result["outcomes"]["parent@1.0.0"]["status"] == "Running"
    config = s.cloud.configs[name]["HyperParameters"]
    assert config["ems_uri"] == "https://ems.invalid"
    assert config["ems_token_secret_id"] == "dev/ems/token"
    assert config["initial_training"] == "false"
    assert s.records() == []


def test_manual_failures_do_not_consume_or_reset_scheduled_attempts(system):
    s = system
    jar(s.s3, definition("parent"))
    s.queue.append(spec("parent@1.0.0"))
    submit(s)
    failed(s)
    for _ in range(2):
        s.runtime.run()
        failed(s, "CapacityError: unavailable")
    before = copy.deepcopy(s.records())
    for _ in range(2):
        submit(s)
        failed(s)
    assert s.records() == before
    with pytest.raises(ExceptionGroup):
        s.runtime.run()
    assert s.cloud.submissions == 5
    [row] = s.runtime.state_store.read()["targets"]
    assert row["attempt_count"] == 2


def test_manual_input_wait_is_returned_and_not_resumed_by_the_timer(system):
    s = system
    jar(s.s3, definition("parent"))
    old = spec("parent@1.0.0")
    s.queue.append(old)
    s.runtime.observe_inputs = lambda _: InputReadiness()
    [waiting] = submit(s)
    assert waiting["jobs"] == []
    assert waiting["outcomes"][old["algorithm"]]["status"] == "Waiting"
    assert s.records() == []
    newer = {**old, "training_cutoff_time": (NOW + timedelta(hours=1)).isoformat()}
    s.queue[:] = [newer]
    s.runtime.observe_inputs = lambda prepared: InputReadiness(set(prepared.nodes))
    s.runtime.run()
    [row] = s.runtime.state_store.read()["targets"]
    assert row["training_cutoff_time"] == newer["training_cutoff_time"]
    assert s.cloud.submissions == 1


def test_manual_dependency_wait_requires_another_invocation(system, tmp_path):
    s = system
    jar(s.s3, definition("parent", {"child@1.0.0": {"scope": "shared"}}), definition("child"))
    s.queue.append(spec("parent@1.0.0"))
    submit(s)
    [(name, attempt)] = all_attempts(s.coordinator.state).items()
    assert attempt["plan"]["root"] == "child@1.0.0"
    publish(s, tmp_path, attempt["plan"], "child@1.0.0")
    s.cloud.jobs[name] = "Completed"
    submit(s)
    assert s.cloud.submissions == 2
    last = s.cloud.configs[next(reversed(s.cloud.jobs))]["HyperParameters"]
    assert last["training_root"] == "parent@1.0.0"
    assert last["ems_uri"] == "https://ems.invalid"
    assert s.records() == []


def test_manual_capacity_wait_is_returned_without_a_persistent_queue(system):
    s = system
    jar(s.s3, definition("parent"))
    first = spec("parent@1.0.0")
    s.queue.extend([first, {**first, "training_cutoff_time": (NOW + timedelta(hours=1)).isoformat()}])
    s.coordinator.max_running_jobs = 1
    submitted, waiting = submit(s)
    assert len(submitted["jobs"]) == 1
    assert waiting["jobs"] == []
    assert "capacity" in waiting["outcomes"]["parent@1.0.0"]["reason"]
    assert s.cloud.submissions == 1
    assert s.records() == []


def test_manual_reuses_published_outputs_without_another_job(system, tmp_path):
    s = system
    jar(s.s3, definition("parent"))
    s.queue.append(spec("parent@1.0.0"))
    submit(s)
    [(name, attempt)] = all_attempts(s.coordinator.state).items()
    publish(s, tmp_path, attempt["plan"], "parent@1.0.0")
    s.cloud.jobs[name] = "Completed"
    [result] = submit(s)
    assert result["status"] == "Succeeded"
    assert result["jobs"] == []
    assert s.cloud.submissions == 1
    assert s.registrations
    assert s.records() == []


def test_manual_submission_rejection_is_reported_without_persisting_it(system, monkeypatch):
    s = system
    jar(s.s3, definition("parent"))
    s.queue.append(spec("parent@1.0.0"))
    calls = []

    def reject(**config):
        calls.append(config["TrainingJobName"])
        raise ClientError(
            {"Error": {"Code": "ValidationException", "Message": "Invalid configuration"}}, "CreateTrainingJob"
        )

    monkeypatch.setattr(s.cloud, "create_training_job", reject)
    forbid_recovery(s)
    with pytest.raises(ExceptionGroup) as raised:
        submit(s)
    assert len(calls) == 1
    assert calls[0] in " ".join(raised.value.__notes__)
    assert s.records() == []


def test_manual_dry_run_does_not_write_inputs_or_recovery(system):
    s = system
    jar(s.s3, definition("parent"))
    s.queue.append(spec("parent@1.0.0"))
    before = copy.deepcopy((s.s3.objects, s.cloud.jobs, s.registrations))
    forbid_recovery(s)
    report = submit(s, dry_run=True)
    assert report["errors"] == []
    assert len(report["actions"]) == 1
    assert (s.s3.objects, s.cloud.jobs, s.registrations) == before


def test_ordinary_tick_does_not_retry_a_superseded_failure(system):
    s = system
    jar(s.s3, definition("parent"))
    s.queue.append(spec("parent@1.0.0"))
    s.runtime.run()
    old = failed(s, "InternalServerError: transient infrastructure failure")
    s.queue[:] = [{**s.queue[0], "training_cutoff_time": (NOW + timedelta(hours=1)).isoformat()}]
    s.runtime.run()
    assert s.cloud.submissions == 2
    assert old not in all_attempts(s.coordinator.state)


def test_superseded_running_target_is_recovered_without_planning_more_work(system):
    s = system
    jar(s.s3, definition("parent"))
    s.queue.append(spec("parent@1.0.0"))
    s.runtime.run()
    [old_job] = s.cloud.jobs
    newer = NOW + timedelta(hours=1)
    s.queue[:] = [{**s.queue[0], "training_cutoff_time": newer.isoformat()}]
    observed = []

    def observe(prepared):
        observed.append(prepared.boundary())
        return InputReadiness(set(prepared.nodes))

    s.runtime.observe_inputs = observe
    s.runtime.run()
    assert observed == [newer]
    assert s.cloud.submissions == 2
    assert old_job in all_attempts(s.coordinator.state)


def test_adhoc_omitted_cutoff_chooses_latest_ready_without_scheduler_state(system):
    s = system
    jar(s.s3, definition("parent"))
    s.ems.get_algorithm = lambda name, version: algorithm(name).model_copy(update={"state": "NEW"})
    old = spec("parent@1.0.0")
    newer = {**old, "training_cutoff_time": (NOW + timedelta(hours=1)).isoformat()}

    def stream(_):
        yield newer
        yield old
        raise AssertionError("Ad-hoc training must stop lazily after finding a ready cutoff")

    s.runtime.discover_initial_targets = stream
    s.runtime.observe_inputs = lambda prepared: InputReadiness(
        set(prepared.nodes) if prepared.boundary() == NOW else set()
    )

    def forbidden(*_, **__):
        raise AssertionError("Ad-hoc training does not use scheduler state")

    s.runtime.state_store.read = forbidden
    s.runtime.state_store.write = forbidden
    result = s.runtime.train({"algorithm": old["algorithm"]}, ems_uri="https://ems.invalid", token_secret_id="token")
    assert result["training_cutoff_time"] == NOW.isoformat()
    assert s.cloud.submissions == 1
    assert s.records() == []


def test_adhoc_latest_selection_does_not_hide_a_corrupt_publication(system, tmp_path):
    s = system
    jar(s.s3, definition("parent"))
    old = spec("parent@1.0.0")
    newer = {**old, "training_cutoff_time": (NOW + timedelta(hours=1)).isoformat()}
    s.runtime.discover_initial_targets = lambda _: [newer, old]
    prepared = s.runtime._prepare(newer, initial_training=True)
    binding = publish_existing(s, tmp_path, prepared, prepared.root)
    key = require_s3_uri(s.store.uri_for(prepared.requirement(prepared.root), binding.parameter_id))[1]
    s.s3.objects[key] = b"broken ZIP"
    with pytest.raises(ValueError, match="Cannot train the package"):
        s.runtime.train({"algorithm": old["algorithm"]}, ems_uri="https://ems.invalid", token_secret_id="token")
    assert s.cloud.submissions == 0


def test_cutoff_bounds_accept_dates_offsets_and_unaligned_intraday_ranges():
    assert parse_time("2000-09-16") == NOW.replace(hour=0)
    assert parse_time("2000-09-16T08:00:00+02:00") == NOW
    assert list(scheduled_cutoffs(NOW + timedelta(minutes=2), NOW + timedelta(minutes=17), timedelta(minutes=5))) == [
        NOW + timedelta(minutes=5),
        NOW + timedelta(minutes=10),
        NOW + timedelta(minutes=15),
    ]
    assert list(scheduled_cutoffs(NOW, NOW, timedelta(minutes=5))) == [NOW]


def test_backfill_defaults_through_once_and_reports_capacity_waits(system):
    s = system
    parent = definition("parent")
    parent["parameter_updates"] = {"snapshot_interval": "PT5M"}
    parent["train_data_spec"].update(window="PT5M", lag="PT0S", partition_duration="PT5M")
    jar(s.s3, parent)
    s.ems.get_active_algorithms = lambda: [algorithm("parent")]
    for step in range(3):
        label = NOW + timedelta(minutes=5 * step)
        s.s3.objects["data/parent-data/" + label.strftime("dt=%Y-%m-%d/hour=%H/minute=%M/_SUCCESS")] = b""
    config = training.ScheduleConfig.from_dict(document(data_environment="production", max_running_jobs=1))
    result = training.backfill(
        config,
        start=NOW + timedelta(minutes=2),
        algorithm="parent@1.0.0",
        s3=s.s3,
        sagemaker=s.cloud,
        ems=s.ems,
        clock=lambda: NOW + timedelta(minutes=17),
    )
    assert [item["target"]["training_cutoff_time"] for item in result["targets"]] == [
        (NOW + timedelta(minutes=5 * step)).isoformat() for step in (1, 2, 3)
    ]
    assert s.cloud.submissions == 1
    assert training.status(config, s3=s.s3)["targets"] == []


def incremental_targets(system, *, until, start=None):
    configured = state_definition(window="PT15M", lag="PT0S", partition_duration="PT15M", environment="production")
    configured.update(hotvect_version="12.0.0", training_container=IMAGE)
    configured["parameter_updates"]["snapshot_interval"] = "PT1H"
    jar(system.s3, configured)
    inputs = CommittedInputs(system.s3, data_environment="production")
    selected = list(
        discover_committed_targets(
            algorithms=[algorithm("state")],
            algorithm_definitions=registered_definitions(system.s3),
            source_inputs=inputs,
            parameter_store=system.store,
            until=until,
            start=start,
        )
    )
    return configured, inputs, selected


def test_incremental_tick_keeps_the_latest_snapshot_and_its_patch_chain(system):
    s = system
    for minute in range(0, 150, 15):
        label = NOW + timedelta(minutes=minute)
        s.s3.objects["inputs/events/" + label.strftime("dt=%Y-%m-%d/hour=%H/minute=%M/_SUCCESS")] = b""
    _, _, targets = incremental_targets(s, until=NOW + timedelta(minutes=150))
    assert [(item["training_cutoff_time"], "base_training_cutoff_time" in item) for item in targets] == [
        ((NOW + timedelta(minutes=120)).isoformat(), False),
        ((NOW + timedelta(minutes=135)).isoformat(), True),
        ((NOW + timedelta(minutes=150)).isoformat(), True),
    ]


def test_incremental_tick_keeps_a_published_base_after_its_raw_inputs_expire(system, tmp_path):
    s = system
    configured, inputs, _ = incremental_targets(s, until=NOW)
    generation = inputs.selection(configured, NOW)
    s.store.publish(
        archive(
            tmp_path,
            configured,
            parameter_id=NOW.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-base"),
            generation=generation,
        ),
        ParameterRequirement(configured, NOW, generation=generation),
    )
    for minute in (0, 15, 30):
        label = NOW + timedelta(minutes=minute)
        s.s3.objects["inputs/events/" + label.strftime("dt=%Y-%m-%d/hour=%H/minute=%M/_SUCCESS")] = b""
    _, _, targets = incremental_targets(s, until=NOW + timedelta(minutes=90))
    assert [item["training_cutoff_time"] for item in targets] == [
        (NOW + timedelta(minutes=minute)).isoformat() for minute in (0, 15, 30, 45)
    ]


def test_incremental_backfill_pins_configured_patches_even_before_inputs_arrive(system):
    _, _, targets = incremental_targets(
        system,
        start=NOW + timedelta(minutes=2),
        until=NOW + timedelta(minutes=47),
    )
    assert [item["training_cutoff_time"] for item in targets] == [
        (NOW + timedelta(minutes=minute)).isoformat() for minute in (15, 30, 45)
    ]
    assert all("base_training_cutoff_time" in item for item in targets)


def test_adhoc_latest_training_selects_a_snapshot_instead_of_a_patch(system):
    s = system
    incremental_targets(s, until=NOW)
    snapshot = {"algorithm": "state@1.0.0", "training_cutoff_time": NOW.isoformat()}
    patch = {
        **snapshot,
        "training_cutoff_time": (NOW + timedelta(minutes=15)).isoformat(),
        "base_training_cutoff_time": NOW.isoformat(),
    }
    s.runtime.discover_initial_targets = lambda _: [snapshot, patch]
    result = s.runtime.train({"algorithm": "state@1.0.0"}, ems_uri="https://ems.invalid", token_secret_id="token")
    assert result["training_cutoff_time"] == snapshot["training_cutoff_time"]
    submitted = s.cloud.configs[result["job_name"]]["HyperParameters"]
    assert "base_training_cutoff_time" not in submitted["schedule_target"]
    assert s.records() == []


def test_state_history_backfill_unblocks_latest_parent_training(system, tmp_path):
    s = system
    child = state_definition(window="PT5M", lag="PT0S", partition_duration="PT5M", environment="production")
    child.update(hotvect_version="12.0.0", training_container=IMAGE)
    child["parameter_updates"] = {"snapshot_interval": "PT5M", "patch_interval": "PT5M", "assumed_delay": "PT0S"}
    parent = definition("parent", {"state@1.0.0": {"scope": "shared"}})
    parent["train_data_spec"].update(window="PT10M", partition_duration="PT5M")
    parent["parameter_updates"] = {"snapshot_interval": "PT5M"}
    jar(s.s3, parent, child)
    s.inventory.extend([algorithm("parent"), algorithm("state")])
    registry = ParameterRegistry()
    s.ems.get_algorithm_parameter = registry.get_algorithm_parameter
    s.ems.create_algorithm_parameter = registry.create_algorithm_parameter
    inputs = CommittedInputs(s.s3, data_environment="production")
    for minutes in (-10, 0):
        boundary = NOW + timedelta(minutes=minutes)
        generation = inputs.selection(child, boundary)
        s.store.publish(
            archive(
                tmp_path,
                child,
                generation=generation,
                parameter_id=boundary.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-existing"),
            ),
            ParameterRequirement(child, boundary, generation=generation),
        )
    for minutes in (-15, -10, -5):
        label = NOW + timedelta(minutes=minutes)
        for prefix in ("inputs/events/", "data/parent-data/"):
            s.s3.objects[prefix + label.strftime("dt=%Y-%m-%d/hour=%H/minute=%M/_SUCCESS")] = b""
    raw = document(data_environment="production")
    raw["parameter_store"] = s.store.prefix
    config = training.ScheduleConfig.from_dict(raw)

    def runtime(**selection):
        return training.build_runtime(config, s3=s.s3, sagemaker=s.cloud, ems=s.ems, clock=lambda: NOW, **selection)

    first = runtime().run(dry_run=True)
    assert "Incomplete replay history" in str(first["targets"])
    assert not any(action["action"] == "submit" for action in first["actions"])

    missing = NOW - timedelta(minutes=5)
    backfill = runtime(algorithm="state@1.0.0", start=missing, through=missing)
    registration = {"ems_uri": "https://ems.invalid", "ems_token_secret_id": "dev/ems/token"}
    backfill.submit(worker_registration=registration)
    s.coordinator, s.integration = backfill.coordinator, backfill.coordinator.jobs
    attempts = all_attempts(s.coordinator.state)
    assert len(attempts) == 2  # The selected cadence includes a snapshot and a patch.
    assert {prepared.boundary() for prepared in s.coordinator.preparations().values()} == {missing}
    for name, attempt in attempts.items():
        publish(s, tmp_path, attempt["plan"], "state@1.0.0")
        s.cloud.jobs[name] = "Completed"

    [result] = runtime(algorithm="parent@1.0.0").submit(worker_registration=registration)
    assert result["outcomes"]["parent@1.0.0"]["status"] == "Running"
    assert s.cloud.submissions == 3
    assert s.cloud.configs[next(reversed(s.cloud.jobs))]["HyperParameters"]["training_root"] == "parent@1.0.0"
    assert training.status(config, s3=s.s3)["targets"] == []
