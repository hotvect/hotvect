import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import botocore.session
import pytest
from botocore.exceptions import ClientError
from botocore.validate import validate_parameters

from hotvect.s3_utils import require_s3_uri
from hotvect.schedule.evaluation import status as evaluation_status
from hotvect.schedule.evaluation_runtime import SlotEvaluationRuntime
from hotvect.schedule.slots import SlotEvaluationConfig, SlotEvaluationTarget, request_source
from hotvect.schedule.state import S3TickState
from hotvect.schedule.timing import scheduled_cutoffs
from hotvect.schedule.training import status as training_status
from hotvect.test.unit.test_training_requests import IMAGE, S3
from hotvect.training.sources import aligned_target, select_source_window

NOW = datetime(2000, 9, 27, 6, tzinfo=timezone.utc)
BOUNDARY = datetime(2000, 9, 27, tzinfo=timezone.utc)
CONTROL = "s3://test/control"
RESULTS = "s3://test/reports"
PARTITION = "evaluation_cutoff_time=20000927T000000Z"


class SageMaker:
    def __init__(self):
        self.jobs = {}
        self.submissions = 0

    def describe_training_job(self, *, TrainingJobName):
        from hotvect.test.unit.test_training_jobs import missing

        if TrainingJobName not in self.jobs:
            raise missing("DescribeTrainingJob")
        return self.jobs[TrainingJobName]

    def create_training_job(self, **config):
        name = config["TrainingJobName"]
        if name in self.jobs:
            raise AssertionError("A slot/target attempt must use one deterministic job name")
        self.jobs[name] = {**config, "TrainingJobStatus": "InProgress"}
        self.submissions += 1


def evaluation_settings(*, window="P1D", interval="P1D", lag="PT0S", partition_duration="P1D", partition=None):
    return {
        "report_prefix": RESULTS,
        "slots": {
            "search": {
                "request_data_spec": {
                    "uri": {"test": "s3://test/requests/search"},
                    "window": window,
                    "request_time_json_pointer": "/occurred_at",
                    "lag": lag,
                    "partition_duration": partition_duration,
                    **({"partition": partition} if partition is not None else {}),
                },
                "history_prefix": "s3://test/states/search",
                "evaluation_interval": interval,
                "evaluation": {},
                "sagemaker_training_job_definition": {
                    "AlgorithmSpecification": {"TrainingImage": IMAGE},
                },
            }
        },
    }


def evaluation_config(**kwargs):
    return SlotEvaluationConfig.parse(
        evaluation_settings(**kwargs),
        data_environment="test",
        control_prefix=CONTROL,
    )


def runtime(s3, cloud, *, config=None, max_running_jobs=None):
    return SlotEvaluationRuntime(
        evaluation_config=config or evaluation_config(),
        data_environment="test",
        control_prefix=CONTROL,
        job_prefix="hv-test",
        max_attempts=2,
        max_running_jobs=max_running_jobs,
        domain_model_jar_s3_uris=["s3://test/contracts/domain-1.jar"],
        base_job_definition={
            "RoleArn": "arn:aws:iam::123456789012:role/hotvect",
            "ResourceConfig": {"InstanceType": "ml.m5.large", "InstanceCount": 1, "VolumeSizeInGB": 20},
            "StoppingCondition": {"MaxRuntimeInSeconds": 3600},
        },
        s3=s3,
        sagemaker=cloud,
        clock=lambda: NOW,
    )


def commit_state(s3, slot, boundary):
    _, directory = require_s3_uri(slot.history_uri(boundary))
    s3.objects[directory] = b'{"root_slot":"search","periods":[]}'


def commit_period(s3, *, state=True):
    s3.objects["requests/search/dt=2000-09-26/part-00000.jsonl"] = b"rows must not be read by tick"
    s3.objects["requests/search/dt=2000-09-26/_SUCCESS"] = b""
    if state:
        commit_state(s3, evaluation_config().slots["search"], BOUNDARY)


def commit_window(s3, config, boundary, *, missing_index=None):
    slot = config.slots["search"]
    window = select_source_window(request_source(slot.request_data_spec), boundary)
    for index, partition in enumerate(window.partitions):
        _, key = require_s3_uri(partition.data_uri)
        s3.objects[f"{key}part-{index:05d}.jsonl"] = b"rows must not be read by tick"
        if index != missing_index:
            s3.objects[f"{key}_SUCCESS"] = b""
    commit_state(s3, slot, boundary)
    return window


def current_attempt(s3):
    return S3TickState(s3, CONTROL, "evaluation").read()["targets"][0]


def tick(s3, cloud, *, dry_run=False, config=None):
    return runtime(s3, cloud, config=config).run(dry_run=dry_run)


def completed_report(target, job_name):
    return {
        "schema_version": 1,
        "target": target.to_dict(),
        "sagemaker_job_name": job_name,
        "coverage": {
            "input_record_count": 1,
            "selected_record_count": 0,
            "skipped_record_count": 1,
            "skip_reasons": {"missing_selection": 1},
            "decoder_filtered_record_count": 0,
            "retained_example_count": 0,
            "compositions": [],
        },
        "selections": [],
    }


def test_slot_job_settings_override_schedule_defaults():
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    settings = evaluation_settings()
    settings["slots"]["search"]["sagemaker_training_job_definition"].update(
        RoleArn="arn:aws:iam::123456789012:role/evaluation",
        EnableManagedSpotTraining=False,
        ResourceConfig={"InstanceType": "ml.g7.2xlarge"},
        HyperParameters={"custom": "value"},
    )
    config = SlotEvaluationConfig.parse(settings, data_environment="test", control_prefix=CONTROL)
    scheduler = runtime(s3, cloud, config=config)
    scheduler.base_job_definition["EnableManagedSpotTraining"] = True
    scheduler.base_job_definition["HotvectSubmissionOptions"] = {
        "PreferredInstanceTypes": ["ml.m5.large", "ml.m5.xlarge"]
    }

    scheduler.run()

    [submitted] = cloud.jobs.values()
    assert submitted["RoleArn"] == "arn:aws:iam::123456789012:role/evaluation"
    assert submitted["EnableManagedSpotTraining"] is False
    assert submitted["ResourceConfig"] == {"InstanceType": "ml.g7.2xlarge", "InstanceCount": 1, "VolumeSizeInGB": 20}
    assert submitted["HyperParameters"]["custom"] == "value"
    target = SlotEvaluationTarget.from_dict(json.loads(submitted["HyperParameters"]["slot_evaluation_target"]))
    assert target.slot == "search" and target.evaluation_cutoff_time == BOUNDARY


def test_slot_instance_fallback_is_one_attempt_and_recovers_on_next_tick(monkeypatch):
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    settings = evaluation_settings()
    settings["slots"]["search"]["sagemaker_training_job_definition"]["HotvectSubmissionOptions"] = {
        "PreferredInstanceTypes": ["ml.g6.2xlarge", "ml.g7.2xlarge"]
    }
    config = SlotEvaluationConfig.parse(settings, data_environment="test", control_prefix=CONTROL)
    create = cloud.create_training_job
    requests = []
    shape = (
        botocore.session.get_session().get_service_model("sagemaker").operation_model("CreateTrainingJob").input_shape
    )

    def submit(**request):
        validate_parameters(request, shape)
        requests.append((request["TrainingJobName"], request["ResourceConfig"]["InstanceType"]))
        if len(requests) == 1:
            raise ClientError({"Error": {"Code": "ResourceLimitExceeded"}}, "CreateTrainingJob")
        return create(**request)

    monkeypatch.setattr(cloud, "create_training_job", submit)
    for _ in range(2):
        scheduler = runtime(s3, cloud, config=config)
        scheduler.max_attempts = 1
        [result] = scheduler.run()
        assert result["status"] == "Running"
    [name] = cloud.jobs
    assert requests == [(name, "ml.g6.2xlarge"), (name, "ml.g7.2xlarge")]
    assert cloud.submissions == 1
    assert current_attempt(s3)["attempt_count"] == 1
    assert current_attempt(s3)["job_name"] == name


@pytest.mark.parametrize(
    "override,field",
    [
        ({"TrainingJobName": "configured"}, "TrainingJobName"),
        ({"HyperParameters": {"slot_evaluation_target": "configured"}}, "HyperParameters.slot_evaluation_target"),
    ],
)
def test_slot_config_rejects_hotvect_invocation_overrides(override, field):
    settings = evaluation_settings()
    settings["slots"]["search"]["sagemaker_training_job_definition"].update(override)
    with pytest.raises(ValueError, match=field):
        SlotEvaluationConfig.parse(settings, data_environment="test", control_prefix=CONTROL)


def test_slot_request_channel_override_fails_before_submission():
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    settings = evaluation_settings()
    settings["slots"]["search"]["sagemaker_training_job_definition"]["InputDataConfig"] = [
        {"ChannelName": "requests", "DataSource": {"S3DataSource": {"S3Uri": "s3://wrong/"}}}
    ]
    config = SlotEvaluationConfig.parse(settings, data_environment="test", control_prefix=CONTROL)
    with pytest.raises(ExceptionGroup) as error:
        runtime(s3, cloud, config=config).run()
    assert "Cannot override Hotvect-managed input channels: requests" in str(error.value.exceptions[0])
    assert cloud.submissions == 0


def test_tick_submits_one_job_for_the_slot_period_and_recovers_it():
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    first = tick(s3, cloud)
    assert first[0]["status"] == "Running"
    assert cloud.submissions == 1
    [name] = cloud.jobs
    config = cloud.jobs[name]
    target = SlotEvaluationTarget.from_dict(json.loads(config["HyperParameters"]["slot_evaluation_target"]))
    assert target.slot == "search" and target.evaluation_cutoff_time == BOUNDARY
    assert config["InputDataConfig"][0]["DataSource"]["S3DataSource"]["S3Uri"] == (
        "s3://test/requests/search/dt=2000-09-26/"
    )
    assert config["AlgorithmSpecification"]["TrainingImage"] == IMAGE
    assert config["OutputDataConfig"]["S3OutputPath"] == f"{CONTROL}/jobs/{name}/sagemaker"
    assert not any(key.endswith("part-00000.jsonl") or key.startswith("states/") for key in s3.reads)
    assert S3TickState(s3, CONTROL, "evaluation").read() == {
        "targets": [
            {
                "slot": "search",
                "evaluation_cutoff_time": BOUNDARY.isoformat(),
                "job_name": name,
                "attempt_count": 1,
                "target": target.to_dict(),
            }
        ]
    }
    assert S3TickState(s3, CONTROL, "training").read() == {"targets": []}

    second = tick(s3, cloud)
    assert second[0]["job_name"] == name
    assert cloud.submissions == 1

    s3.objects[f"reports/slot=search/{PARTITION}/report.json"] = json.dumps(completed_report(target, name)).encode()
    cloud.jobs[name]["TrainingJobStatus"] = "Completed"
    assert tick(s3, cloud)[0]["status"] == "Succeeded"
    assert S3TickState(s3, CONTROL, "evaluation").read() == {"targets": []}
    assert tick(s3, cloud)[0]["status"] == "Succeeded"
    assert cloud.submissions == 1


def test_tick_waits_for_a_committed_state_and_does_not_evaluate_a_future_period():
    s3, cloud = S3(), SageMaker()
    commit_period(s3, state=False)
    s3.objects["requests/search/dt=2000-09-28/_SUCCESS"] = b""
    [result] = tick(s3, cloud)
    assert result["status"] == "Waiting"
    assert f"states/search/{PARTITION}/history.json" in result["reason"]
    assert cloud.submissions == 0


def test_tick_does_not_schedule_retained_older_periods():
    s3, cloud = S3(), SageMaker()
    config = evaluation_config()
    commit_window(s3, config, BOUNDARY - timedelta(days=1))
    commit_window(s3, config, BOUNDARY)

    [result] = tick(s3, cloud, config=config)

    assert result["target"] == {"slot": "search", "evaluation_cutoff_time": BOUNDARY.isoformat()}
    assert cloud.submissions == 1


def test_tick_does_not_recover_manual_historical_work():
    s3, cloud = S3(), SageMaker()
    config = evaluation_config()
    older = BOUNDARY - timedelta(days=1)
    commit_window(s3, config, older)
    runtime(s3, cloud, config=config).backfill(slot="search", start=older, through=older)

    summaries = tick(s3, cloud, config=config)

    assert [(item["target"]["evaluation_cutoff_time"], item["status"]) for item in summaries] == [
        (BOUNDARY.isoformat(), "Waiting"),
    ]
    assert cloud.submissions == 1
    assert "job_name" not in current_attempt(s3)


def test_explicit_evaluation_dry_run_does_not_submit_or_write_state():
    s3, cloud = S3(), SageMaker()
    config = evaluation_config()
    older = BOUNDARY - timedelta(days=1)
    commit_window(s3, config, older)
    before = dict(s3.objects)

    result = runtime(s3, cloud, config=config).backfill(slot="search", start=older, through=older, dry_run=True)

    assert result["targets"][0]["status"] == "Planned"
    assert result["actions"] == [
        {
            "action": "submit",
            "target": {"slot": "search", "evaluation_cutoff_time": older.isoformat()},
            "attempt_count": 1,
        }
    ]
    assert cloud.submissions == 0
    assert s3.objects == before


def test_explicit_evaluation_leaves_automatic_state_untouched_and_reuses_reports():
    s3, cloud = S3(), SageMaker()
    config = evaluation_config()
    older = BOUNDARY - timedelta(days=1)
    commit_window(s3, config, older)
    commit_window(s3, config, BOUNDARY)
    tick(s3, cloud, config=config)
    current = current_attempt(s3)
    cloud.jobs[current["job_name"]]["TrainingJobStatus"] = "Completed"

    [result] = runtime(s3, cloud, config=config).backfill(slot="search", start=older, through=older)

    assert result["status"] == "Running"
    assert result["target"]["evaluation_cutoff_time"] == older.isoformat()
    assert cloud.submissions == 2
    assert S3TickState(s3, CONTROL, "evaluation").read()["targets"] == [current]

    older_job = cloud.jobs[result["job_name"]]
    target = SlotEvaluationTarget.from_dict(json.loads(older_job["HyperParameters"]["slot_evaluation_target"]))
    _, report_key = require_s3_uri(target.report_uri)
    s3.objects[report_key] = json.dumps(completed_report(target, result["job_name"])).encode()
    older_job["TrainingJobStatus"] = "Completed"
    assert (
        runtime(s3, cloud, config=config).backfill(slot="search", start=older, through=older)[0]["status"]
        == "Succeeded"
    )
    assert S3TickState(s3, CONTROL, "evaluation").read()["targets"] == [current]
    assert (
        runtime(s3, cloud, config=config).backfill(slot="search", start=older, through=older)[0]["status"]
        == "Succeeded"
    )
    assert cloud.submissions == 2


def test_explicit_range_schedules_one_job_per_non_daily_slot_period():
    s3, cloud = S3(), SageMaker()
    config = evaluation_config(window="PT12H", interval="PT12H", partition_duration="PT6H")
    times = tuple(scheduled_cutoffs(BOUNDARY - timedelta(days=1), BOUNDARY, config.slots["search"].evaluation_interval))
    assert times == (
        datetime(2000, 9, 26, tzinfo=timezone.utc),
        datetime(2000, 9, 26, 12, tzinfo=timezone.utc),
        BOUNDARY,
    )
    for boundary in times:
        commit_window(s3, config, boundary)

    result = runtime(s3, cloud, config=config).backfill(slot="search", start=times[0], through=times[-1])

    assert [item["target"]["evaluation_cutoff_time"] for item in result] == [boundary.isoformat() for boundary in times]
    assert all(item["status"] == "Running" for item in result)
    assert cloud.submissions == len(times)
    assert S3TickState(s3, CONTROL, "evaluation").read()["targets"] == []


def test_two_day_evaluation_uses_one_job_for_four_half_day_partitions():
    s3, cloud = S3(), SageMaker()
    config = evaluation_config(window="P2D", interval="P2D", partition_duration="PT12H")
    boundary = aligned_target(NOW, timedelta(days=2))
    window = commit_window(s3, config, boundary)

    [result] = tick(s3, cloud, config=config)

    assert result["status"] == "Running"
    assert cloud.submissions == 1
    assert len(window.partitions) == 4
    [job] = cloud.jobs.values()
    target_json = job["HyperParameters"]["slot_evaluation_target"]
    target = SlotEvaluationTarget.from_dict(json.loads(target_json))
    assert target.evaluation_cutoff_time == boundary
    assert [item.label for item in target.request_window().partitions] == [item.label for item in window.partitions]
    assert "partitions" not in target_json
    assert job["InputDataConfig"][0]["DataSource"]["S3DataSource"]["S3Uri"] == "s3://test/requests/search/"
    assert all("part-" not in key for key in s3.reads)


def test_missing_middle_partition_blocks_the_whole_evaluation_period():
    s3, cloud = S3(), SageMaker()
    config = evaluation_config(window="P2D", interval="P2D", partition_duration="PT12H")
    boundary = aligned_target(NOW, timedelta(days=2))
    window = commit_window(s3, config, boundary, missing_index=1)

    [result] = tick(s3, cloud, config=config)

    assert result["status"] == "Waiting"
    assert window.partitions[1].label.isoformat() in result["reason"]
    assert cloud.submissions == 0


def test_lag_and_custom_partition_format_select_the_expected_window():
    s3, cloud = S3(), SageMaker()
    config = evaluation_config(
        window="PT12H",
        interval="P1D",
        lag="PT6H",
        partition_duration="PT6H",
        partition="batches/%Y%m%d/hour=%H",
    )
    window = commit_window(s3, config, BOUNDARY)

    [result] = tick(s3, cloud, config=config)

    assert result["status"] == "Running"
    assert [item.label.hour for item in window.partitions] == [6, 12]
    assert (window.start, window.end) == (BOUNDARY - timedelta(hours=18), BOUNDARY - timedelta(hours=6))
    [job] = cloud.jobs.values()
    assert job["InputDataConfig"][0]["DataSource"]["S3DataSource"]["S3Uri"] == (
        "s3://test/requests/search/batches/20000926/"
    )
    target = SlotEvaluationTarget.from_dict(json.loads(job["HyperParameters"]["slot_evaluation_target"]))
    assert target.evaluation_cutoff_time == BOUNDARY
    assert target.request_data_spec["partition"] == "batches/%Y%m%d/hour=%H"
    assert target.request_window() == window


def test_status_reads_the_evaluation_record_without_reading_training_state():
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    tick(s3, cloud)
    s3.objects["control/training/ticks/training.json"] = b"unreadable training state"
    status = evaluation_status(
        SimpleNamespace(control_prefix=CONTROL, slot_evaluation=evaluation_config()), s3=s3, slot="search"
    )

    assert status["tick_uri"] == "s3://test/" + max(
        key for key in s3.objects if key.startswith("control/evaluation/ticks/")
    )
    assert status["targets"] == [current_attempt(s3)]
    assert status["latest_slot_reports"] == {"search": None}
    assert "control/training/ticks/training.json" not in s3.reads


def test_status_keeps_train_and_evaluation_tick_uris_separate():
    s3, cloud = S3(), SageMaker()
    training = {
        "algorithm": "ranker@1.0.0",
        "training_cutoff_time": "2000-09-26T00:00:00+00:00",
        "job_name": "training-job",
        "attempt_count": 1,
    }
    S3TickState(s3, CONTROL, "training").write({"targets": [training]}, started_at=100)
    commit_period(s3)
    tick(s3, cloud)

    config = SimpleNamespace(control_prefix=CONTROL, slot_evaluation=evaluation_config())
    assert training_status(config, s3=s3)["tick_uri"] == "s3://test/" + max(
        key for key in s3.objects if key.startswith("control/training/ticks/")
    )
    assert training_status(config, s3=s3)["targets"] == [training]
    assert evaluation_status(config, s3=s3)["tick_uri"] == "s3://test/" + max(
        key for key in s3.objects if key.startswith("control/evaluation/ticks/")
    )
    assert evaluation_status(config, s3=s3)["targets"] == [current_attempt(s3)]


def test_explain_is_read_only_and_names_one_proposed_job():
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    before = dict(s3.objects)
    result = tick(s3, cloud, dry_run=True)
    assert result["actions"] == [
        {
            "action": "submit",
            "target": {"slot": "search", "evaluation_cutoff_time": BOUNDARY.isoformat()},
            "attempt_count": 1,
        }
    ]
    assert result["targets"][0]["status"] == "Planned"
    assert cloud.submissions == 0
    assert s3.objects == before


def test_retry_uses_one_new_attempt_only_after_retryable_failure():
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    tick(s3, cloud)
    [first] = cloud.jobs
    cloud.jobs[first].update(TrainingJobStatus="Failed", FailureReason="CapacityError: unavailable")
    [result] = tick(s3, cloud)
    assert result["attempt_count"] == 2
    assert result["job_name"] != first
    assert cloud.submissions == 2
    assert tick(s3, cloud)[0]["job_name"] == result["job_name"]
    assert cloud.submissions == 2


def test_completed_job_without_report_is_a_failed_target():
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    tick(s3, cloud)
    [name] = cloud.jobs
    cloud.jobs[name]["TrainingJobStatus"] = "Completed"
    [result] = tick(s3, cloud, dry_run=True)["targets"]
    assert result["status"] == "Failed"
    assert "did not publish" in result["reason"]
    with pytest.raises(ExceptionGroup, match="Slot evaluation reconciliation failed"):
        tick(s3, cloud)
    assert current_attempt(s3)["job_name"] == name
    assert cloud.submissions == 1


def test_failed_period_stops_failing_ticks_once_a_later_period_supersedes_it():
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    tick(s3, cloud)
    [name] = cloud.jobs
    cloud.jobs[name].update(TrainingJobStatus="Failed", FailureReason="AlgorithmError: request data expired")
    with pytest.raises(ExceptionGroup, match="reconciliation failed"):
        tick(s3, cloud)
    assert current_attempt(s3)["job_name"] == name

    def next_period_tick():
        scheduler = runtime(s3, cloud)
        scheduler.clock = lambda: NOW + timedelta(days=1)
        return scheduler.run()

    with pytest.raises(ExceptionGroup, match="reconciliation failed") as raised:
        next_period_tick()
    assert "request data expired" in str(raised.value.exceptions[0])
    [pending] = S3TickState(s3, CONTROL, "evaluation").read()["targets"]
    assert pending["evaluation_cutoff_time"] == (BOUNDARY + timedelta(days=1)).isoformat()
    assert next_period_tick()[0]["status"] == "Waiting"
    assert cloud.submissions == 1


def test_uncertain_submission_reuses_the_same_job_name_on_the_next_tick():
    class ThrottledSageMaker(SageMaker):
        def __init__(self):
            super().__init__()
            self.throttle_once = True

        def create_training_job(self, **config):
            if self.throttle_once:
                self.throttle_once = False
                raise ClientError({"Error": {"Code": "ThrottlingException", "Message": "retry"}}, "CreateTrainingJob")
            return super().create_training_job(**config)

    s3, cloud = S3(), ThrottledSageMaker()
    commit_period(s3)
    with pytest.raises(ExceptionGroup, match="Slot evaluation reconciliation failed"):
        tick(s3, cloud)
    recorded = current_attempt(s3)
    assert cloud.submissions == 0
    [result] = tick(s3, cloud)
    assert result["job_name"] == recorded["job_name"]
    assert cloud.submissions == 1
    assert tick(s3, cloud)[0]["job_name"] == recorded["job_name"]
    assert cloud.submissions == 1


def test_job_reported_as_existing_is_adopted_on_the_next_tick():
    class ExistingAfterCreate(SageMaker):
        def create_training_job(self, **config):
            super().create_training_job(**config)
            raise ClientError(
                {"Error": {"Code": "ValidationException", "Message": "Job already exists"}}, "CreateTrainingJob"
            )

    s3, cloud = S3(), ExistingAfterCreate()
    commit_period(s3)
    with pytest.raises(ExceptionGroup, match="Slot evaluation reconciliation failed"):
        tick(s3, cloud)
    recorded = current_attempt(s3)
    [result] = tick(s3, cloud)
    assert result["status"] == "Running" and result["job_name"] == recorded["job_name"]
    assert cloud.submissions == 1


def test_status_keeps_the_latest_completed_report():
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    tick(s3, cloud)
    [name] = cloud.jobs
    target = SlotEvaluationTarget.from_dict(json.loads(cloud.jobs[name]["HyperParameters"]["slot_evaluation_target"]))
    s3.objects[f"reports/slot=search/{PARTITION}/report.json"] = json.dumps(completed_report(target, name)).encode()
    cloud.jobs[name]["TrainingJobStatus"] = "Completed"
    tick(s3, cloud)

    config = SimpleNamespace(control_prefix=CONTROL, slot_evaluation=evaluation_config())
    status = evaluation_status(config, s3=s3, slot="search")
    assert status["targets"] == []
    assert status["latest_slot_reports"]["search"] == {
        "evaluation_cutoff_time": BOUNDARY.isoformat(),
        "report_uri": target.report_uri,
        "sagemaker_job_name": name,
        "coverage": {
            "input_record_count": 1,
            "selected_record_count": 0,
            "skipped_record_count": 1,
            "retained_example_count": 0,
        },
    }


@pytest.mark.parametrize("error_code", ["ValidationException", "AccessDeniedException"])
def test_rejected_evaluation_requires_correction_and_explicit_backfill(monkeypatch, error_code):
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    settings = evaluation_settings()
    job_settings = settings["slots"]["search"]["sagemaker_training_job_definition"]
    job_settings["RoleArn"] = "arn:aws:iam::123456789012:role/invalid"
    permission_restored = False
    requests = []
    create = cloud.create_training_job

    def submit(**request):
        requests.append(request)
        if not permission_restored or request["RoleArn"].endswith("/invalid"):
            raise ClientError({"Error": {"Code": error_code, "Message": "Role rejected"}}, "CreateTrainingJob")
        return create(**request)

    monkeypatch.setattr(cloud, "create_training_job", submit)

    def run(*, manual=False):
        config = SlotEvaluationConfig.parse(settings, data_environment="test", control_prefix=CONTROL)
        scheduler = runtime(s3, cloud, config=config)
        scheduler.max_attempts = 1
        return scheduler.backfill(start=BOUNDARY, through=BOUNDARY) if manual else scheduler.run()

    if error_code == "ValidationException":
        permission_restored = True
    else:
        job_settings["RoleArn"] = "arn:aws:iam::123456789012:role/corrected"
    for _ in range(2):
        with pytest.raises(ExceptionGroup, match="reconciliation failed"):
            run()
        assert "Role rejected" in current_attempt(s3)["submission_error"]
    assert len(requests) == 1
    assert not cloud.jobs

    permission_restored = True
    job_settings["RoleArn"] = "arn:aws:iam::123456789012:role/corrected"
    with pytest.raises(ExceptionGroup, match="reconciliation failed"):
        run()
    [result] = run(manual=True)
    assert result["status"] == "Running"
    with pytest.raises(ExceptionGroup, match="reconciliation failed"):
        run()
    assert len(requests) == 2
    assert len({request["TrainingJobName"] for request in requests}) == 2
    assert cloud.submissions == 1
    [scheduled] = S3TickState(s3, CONTROL, "evaluation").read()["targets"]
    assert scheduled["attempt_count"] == 1
    assert "submission_error" in scheduled
    assert "manual" not in scheduled


def test_uncertain_submission_keeps_its_evaluator_policy_and_project_snapshot(tmp_path):
    from pathlib import Path

    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    project = tmp_path / "metrics"
    project.mkdir()
    script = project / "metrics.py"
    script.write_text("def score(path): return {'quality': {'value': 1}}\n")
    settings = evaluation_settings()
    settings["slots"]["search"]["evaluation"] = {
        "include_defaults": False,
        "projects": {"metrics": str(project)},
        "functions": [{"project": "metrics", "function": "metrics.py:score"}],
    }
    s3.upload_file = lambda *, Filename, Bucket, Key: s3.objects.update({Key: Path(Filename).read_bytes()})
    config = SlotEvaluationConfig.parse(settings, data_environment="test", control_prefix=CONTROL)
    submit = cloud.create_training_job
    cloud.create_training_job = lambda **_: (_ for _ in ()).throw(TimeoutError("uncertain submission"))
    with pytest.raises(ExceptionGroup):
        runtime(s3, cloud, config=config).run()
    [attempt] = S3TickState(s3, CONTROL, "evaluation").read()["targets"]
    frozen = attempt["target"]
    assert frozen["python_project_sources"][str(project)].startswith("s3://")
    script.write_text("def score(path): return {'value': 2}\n")
    settings["slots"]["search"]["evaluation"] = {"include_defaults": False}
    changed = SlotEvaluationConfig.parse(settings, data_environment="test", control_prefix=CONTROL)
    cloud.create_training_job = submit
    runtime(s3, cloud, config=changed).run()
    [job] = cloud.jobs.values()
    assert json.loads(job["HyperParameters"]["slot_evaluation_target"]) == frozen


def test_stopped_evaluation_is_terminal_even_with_a_capacity_failure_reason():
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    tick(s3, cloud)
    [job] = cloud.jobs.values()
    job.update(TrainingJobStatus="Stopped", FailureReason="CapacityError")
    with pytest.raises(ExceptionGroup):
        tick(s3, cloud)
    assert cloud.submissions == 1


def test_slot_metrics_require_an_independent_project():
    settings = evaluation_settings()
    settings["slots"]["search"]["evaluation"] = {"functions": ["metrics.py:score"]}
    with pytest.raises(ValueError, match="policy belongs to the slot"):
        SlotEvaluationConfig.parse(settings, data_environment="test", control_prefix=CONTROL)
