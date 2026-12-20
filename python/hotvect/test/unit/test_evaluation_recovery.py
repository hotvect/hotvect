import json
from copy import deepcopy
from datetime import timedelta

import pytest
from botocore.exceptions import ClientError

from hotvect.s3_utils import require_s3_uri
from hotvect.schedule import evaluation
from hotvect.schedule.config import ScheduleConfig
from hotvect.schedule.slots import SlotEvaluationConfig, SlotEvaluationTarget
from hotvect.schedule.state import S3TickState
from hotvect.test.unit.test_evaluation_schedule import config_document
from hotvect.test.unit.test_slot_evaluation import (
    BOUNDARY,
    CONTROL,
    NOW,
    S3,
    SageMaker,
    commit_period,
    commit_state,
    commit_window,
    completed_report,
    current_attempt,
    evaluation_config,
    evaluation_settings,
    runtime,
)


def finish(s3, cloud, name):
    job = cloud.jobs[name]
    target = SlotEvaluationTarget.from_dict(json.loads(job["HyperParameters"]["slot_evaluation_target"]))
    _, key = require_s3_uri(target.report_uri)
    s3.objects[key] = json.dumps(completed_report(target, name)).encode()
    job["TrainingJobStatus"] = "Completed"


def test_backfill_never_reads_or_writes_tick_snapshots(monkeypatch):
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    scheduler = runtime(s3, cloud)

    def forbidden(*_, **__):
        raise AssertionError("Manual backfill must not read or write recovery snapshots")

    monkeypatch.setattr(scheduler.state_store, "read", forbidden)
    monkeypatch.setattr(scheduler.state_store, "write", forbidden)
    [result] = scheduler.backfill(start=BOUNDARY, through=BOUNDARY)
    assert result["status"] == "Running"
    assert result["job_name"] in cloud.jobs
    assert S3TickState(s3, CONTROL, "evaluation").read()["targets"] == []


@pytest.mark.parametrize("failure", ["CapacityError: unavailable", "AlgorithmError: invalid data", None])
def test_manual_failure_requires_another_invocation(failure):
    s3, cloud = S3(), SageMaker()
    older = BOUNDARY - timedelta(days=1)
    commit_window(s3, evaluation_config(), older)
    [first] = runtime(s3, cloud).backfill(start=older, through=older)
    cloud.jobs[first["job_name"]].update(
        TrainingJobStatus="Completed" if failure is None else "Failed", FailureReason=failure
    )
    for _ in range(2):
        [current] = runtime(s3, cloud).run()
        assert current["target"]["evaluation_cutoff_time"] == BOUNDARY.isoformat()
        assert current["status"] == "Waiting"
    assert cloud.submissions == 1

    [second] = runtime(s3, cloud).backfill(start=older, through=older)
    assert second["job_name"] != first["job_name"]
    assert second["attempt_count"] == 1
    assert cloud.submissions == 2


def test_manual_work_does_not_consume_or_reset_automatic_attempts():
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    [first] = runtime(s3, cloud).run()
    before = deepcopy(S3TickState(s3, CONTROL, "evaluation").read())
    [manual] = runtime(s3, cloud).backfill(start=BOUNDARY, through=BOUNDARY)
    assert manual["job_name"] != first["job_name"]
    assert S3TickState(s3, CONTROL, "evaluation").read() == before
    cloud.jobs[first["job_name"]].update(TrainingJobStatus="Failed", FailureReason="CapacityError: unavailable")
    [second] = runtime(s3, cloud).run()
    assert second["attempt_count"] == 2
    cloud.jobs[second["job_name"]].update(TrainingJobStatus="Failed", FailureReason="CapacityError: unavailable")
    [another] = runtime(s3, cloud).backfill(start=BOUNDARY, through=BOUNDARY)
    assert another["job_name"] != manual["job_name"]
    with pytest.raises(ExceptionGroup):
        runtime(s3, cloud).run()
    assert cloud.submissions == 4
    assert current_attempt(s3)["attempt_count"] == 2


@pytest.mark.parametrize("manual_first", [False, True])
def test_publication_satisfies_both_manual_and_scheduled_work(manual_first):
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    scheduler = runtime(s3, cloud)
    [first] = scheduler.backfill(start=BOUNDARY, through=BOUNDARY) if manual_first else scheduler.run()
    finish(s3, cloud, first["job_name"])
    [second] = scheduler.run() if manual_first else scheduler.backfill(start=BOUNDARY, through=BOUNDARY)
    assert second["status"] == "Succeeded"
    scheduler.run()
    assert cloud.submissions == 1
    assert S3TickState(s3, CONTROL, "evaluation").read()["targets"] == []


@pytest.mark.parametrize("missing", ["requests", "state"])
def test_manual_input_wait_is_returned_without_a_persistent_queue(missing):
    s3, cloud = S3(), SageMaker()
    config = evaluation_config()
    older = BOUNDARY - timedelta(days=1)
    if missing == "state":
        commit_window(s3, config, older)
        _, marker = require_s3_uri(config.slots["search"].history_uri(older))
        del s3.objects[marker]
    [waiting] = runtime(s3, cloud).backfill(start=older, through=older)
    assert waiting["status"] == "Waiting"
    assert S3TickState(s3, CONTROL, "evaluation").read()["targets"] == []
    commit_window(s3, config, older)
    [current] = runtime(s3, cloud).run()
    assert current["target"]["evaluation_cutoff_time"] == BOUNDARY.isoformat()
    assert cloud.submissions == 0
    [submitted] = runtime(s3, cloud).backfill(start=older, through=older)
    assert submitted["status"] == "Running"
    assert cloud.submissions == 1


def test_manual_capacity_wait_requires_another_invocation():
    s3, cloud = S3(), SageMaker()
    config = evaluation_config()
    boundaries = [BOUNDARY - timedelta(days=offset) for offset in (3, 2, 1)]
    for boundary in boundaries:
        commit_window(s3, config, boundary)
    result = runtime(s3, cloud, max_running_jobs=1).backfill(start=boundaries[0], through=boundaries[-1])
    assert [row["status"] for row in result] == ["Running", "Waiting", "Waiting"]
    assert cloud.submissions == 1
    assert S3TickState(s3, CONTROL, "evaluation").read()["targets"] == []
    finish(s3, cloud, result[0]["job_name"])
    runtime(s3, cloud).run()
    assert cloud.submissions == 1
    result = runtime(s3, cloud, max_running_jobs=1).backfill(start=boundaries[0], through=boundaries[-1])
    assert [row["status"] for row in result] == ["Succeeded", "Running", "Waiting"]
    assert cloud.submissions == 2


@pytest.mark.parametrize("missing", ["requests", "state"])
def test_ordinary_waiting_period_survives_cadence_change_and_keeps_automatic_retries(missing):
    s3, cloud = S3(), SageMaker()
    if missing == "state":
        commit_period(s3, state=False)
    [waiting] = runtime(s3, cloud).run()
    assert waiting["status"] == "Waiting"
    assert current_attempt(s3) == {
        "slot": "search",
        "evaluation_cutoff_time": BOUNDARY.isoformat(),
        "attempt_count": 0,
    }

    commit_period(s3)
    scheduler = runtime(s3, cloud)
    scheduler.clock = lambda: NOW + timedelta(days=1)
    first, current = scheduler.run()
    assert first["target"]["evaluation_cutoff_time"] == BOUNDARY.isoformat()
    assert first["status"] == "Running"
    assert current["status"] == "Waiting"
    cloud.jobs[first["job_name"]].update(TrainingJobStatus="Failed", FailureReason="CapacityError: unavailable")
    second, _ = scheduler.run()
    assert second["attempt_count"] == 2
    assert cloud.submissions == 2
    assert "manual" not in current_attempt(s3)


def test_ordinary_capacity_wait_survives_cadence_change():
    s3, cloud = S3(), SageMaker()
    config = evaluation_config()
    older = BOUNDARY - timedelta(days=1)
    commit_window(s3, config, older)
    scheduler = runtime(s3, cloud, max_running_jobs=1)
    scheduler.clock = lambda: NOW - timedelta(days=1)
    [first] = scheduler.run()
    commit_period(s3)
    _, waiting = runtime(s3, cloud, max_running_jobs=1).run()
    assert waiting["status"] == "Waiting"
    assert "capacity" in waiting["reason"]

    finish(s3, cloud, first["job_name"])
    scheduler = runtime(s3, cloud, max_running_jobs=1)
    scheduler.clock = lambda: NOW + timedelta(days=1)
    _, recovered, current = scheduler.run()
    assert recovered["target"]["evaluation_cutoff_time"] == BOUNDARY.isoformat()
    assert recovered["status"] == "Running"
    assert current["status"] == "Waiting"
    assert cloud.submissions == 2


@pytest.mark.parametrize("other_status", ["pending", "running", "failed"])
def test_slot_filter_preserves_other_work_and_counts_its_running_job(other_status):
    settings = evaluation_settings()
    settings["slots"]["browse"] = deepcopy(settings["slots"]["search"])
    settings["slots"]["browse"]["history_prefix"] = "s3://test/states/browse"
    config = SlotEvaluationConfig.parse(settings, data_environment="test", control_prefix=CONTROL)
    s3, cloud = S3(), SageMaker()
    if other_status != "pending":
        commit_period(s3)
        commit_state(s3, config.slots["browse"], BOUNDARY)
    [other] = runtime(s3, cloud, config=config).run(slot="browse")
    if other_status == "failed":
        cloud.jobs[other["job_name"]].update(TrainingJobStatus="Failed", FailureReason="CapacityError: unavailable")
    before = deepcopy(current_attempt(s3))
    submissions = cloud.submissions
    commit_period(s3)
    commit_state(s3, config.slots["browse"], BOUNDARY)

    [selected] = runtime(s3, cloud, config=config, max_running_jobs=1).run(slot="search")
    assert selected["target"]["slot"] == "search"
    assert selected["status"] == ("Waiting" if other_status == "running" else "Running")
    assert current_attempt(s3) == before
    assert cloud.submissions == submissions + (other_status != "running")

    if selected["status"] == "Running":
        finish(s3, cloud, selected["job_name"])
    result = runtime(s3, cloud, config=config, max_running_jobs=1).run()
    assert next(row for row in result if row["target"]["slot"] == "browse")["status"] == "Running"
    assert cloud.submissions == submissions + (0 if other_status == "running" else 2)


def test_manual_uncertain_submission_exposes_its_name_without_recovery(monkeypatch):
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    create = cloud.create_training_job
    attempted = []

    def submit(**config):
        attempted.append(config["TrainingJobName"])
        raise ClientError({"Error": {"Code": "ThrottlingException"}}, "CreateTrainingJob")

    monkeypatch.setattr(cloud, "create_training_job", submit)
    with pytest.raises(ExceptionGroup, match="reconciliation failed") as raised:
        runtime(s3, cloud).backfill(start=BOUNDARY, through=BOUNDARY)
    assert len(attempted) == 1
    assert attempted[0] in " ".join(raised.value.__notes__)
    assert S3TickState(s3, CONTROL, "evaluation").read()["targets"] == []
    monkeypatch.setattr(cloud, "create_training_job", create)
    [result] = runtime(s3, cloud).run()
    assert result["job_name"] != attempted[0]
    assert result["attempt_count"] == 1
    assert cloud.submissions == 1


def test_backfill_omitted_end_is_frozen_and_capacity_applies_per_invocation():
    raw = config_document()
    raw["schedule"]["max_running_jobs"] = 1
    config = ScheduleConfig.from_dict(raw)
    s3, cloud = S3(), SageMaker()
    older = BOUNDARY - timedelta(days=1)
    for boundary in (older, BOUNDARY):
        commit_window(s3, config.slot_evaluation, boundary)
    result = evaluation.backfill(config, start=older, s3=s3, sagemaker=cloud, clock=lambda: NOW)
    assert [row["target"]["evaluation_cutoff_time"] for row in result["targets"]] == [
        older.isoformat(),
        BOUNDARY.isoformat(),
    ]
    assert [row["status"] for row in result["targets"]] == ["Running", "Waiting"]
    assert cloud.submissions == 1
    assert S3TickState(s3, CONTROL, "evaluation").read()["targets"] == []


def test_backfill_without_slot_selects_each_slots_own_cadence():
    settings = evaluation_settings(interval="PT12H", window="PT12H", partition_duration="PT12H")
    settings["slots"]["browse"] = deepcopy(settings["slots"]["search"])
    settings["slots"]["browse"].update(history_prefix="s3://test/states/browse", evaluation_interval="P1D")
    config = SlotEvaluationConfig.parse(settings, data_environment="test", control_prefix=CONTROL)
    s3, cloud = S3(), SageMaker()
    older = BOUNDARY - timedelta(hours=12)
    for boundary in (older, BOUNDARY):
        commit_window(s3, config, boundary)
    commit_state(s3, config.slots["browse"], BOUNDARY)

    result = runtime(s3, cloud, config=config).backfill(
        start=older - timedelta(hours=1), through=BOUNDARY + timedelta(hours=1)
    )
    assert [(row["target"]["slot"], row["target"]["evaluation_cutoff_time"]) for row in result] == [
        ("search", older.isoformat()),
        ("browse", BOUNDARY.isoformat()),
        ("search", BOUNDARY.isoformat()),
    ]
    assert cloud.submissions == 3
