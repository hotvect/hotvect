import json
from datetime import timedelta
from types import SimpleNamespace

import pytest

import hotvect.schedule.aws as schedule_aws
from hotvect.cli.main import main
from hotvect.schedule import evaluation as evaluation_schedule
from hotvect.schedule import training as schedule
from hotvect.test.unit.test_slot_evaluation import (
    BOUNDARY,
    CONTROL,
    NOW,
    S3,
    SageMaker,
    commit_period,
    commit_window,
    evaluation_settings,
)
from hotvect.test.unit.test_training_cli import document


def config_document():
    raw = document(control_prefix=CONTROL, slot_evaluation=evaluation_settings())
    raw["schedule"]["slot_evaluation"]["slots"]["search"]["request_data_spec"][
        "debug_data_json_pointer"
    ] = "/metadata/debug"
    raw["schedule"]["sagemaker_training_job_definition"].update(
        AlgorithmSpecification=raw["schedule"]["slot_evaluation"]["slots"]["search"][
            "sagemaker_training_job_definition"
        ].pop("AlgorithmSpecification"),
        ResourceConfig={"InstanceType": "ml.m5.large", "InstanceCount": 1, "VolumeSizeInGB": 20},
        StoppingCondition={"MaxRuntimeInSeconds": 3600},
    )
    del raw["experiment_management"]
    del raw["parameter_store"]
    return raw


def forbid_training_and_ems(monkeypatch):
    def forbidden(*_, **__):
        pytest.fail("Evaluation must not run training or initialize EMS/auth")

    monkeypatch.setattr(schedule, "build_runtime", forbidden)
    monkeypatch.setattr(schedule, "create_client_from_hotvect_config", forbidden)
    monkeypatch.setattr("hotvect.experiment_management.commands._create_client_from_args", forbidden)
    monkeypatch.setattr("hotvect.experiment_management.commands.CommandTokenProvider", forbidden)


def cli(tmp_path, monkeypatch, s3, cloud):
    forbid_training_and_ems(monkeypatch)
    services = []

    def client(service, **_):
        services.append(service)
        return {"s3": s3, "sagemaker": cloud}[service]

    monkeypatch.setattr(schedule_aws.boto3, "Session", lambda **_: SimpleNamespace(client=client))
    original = evaluation_schedule.build_runtime
    monkeypatch.setattr(
        evaluation_schedule,
        "build_runtime",
        lambda config, **kwargs: original(config, **{**kwargs, "clock": lambda: NOW}),
    )
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config_document()))
    return main, ["--config-path", str(path)], services


def test_evaluation_api_reads_explicit_config_without_ems_and_preserves_training_state(tmp_path, monkeypatch):
    forbid_training_and_ems(monkeypatch)
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config_document()))
    config = schedule.ScheduleConfig.read(path)
    assert config.slot_evaluation.slots["search"].request_data_spec["uri"] == "s3://test/requests/search/"
    assert config.slot_evaluation.slots["search"].request_data_spec["debug_data_json_pointer"] == "/metadata/debug"
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    s3.objects["control/training/ticks/training.json"] = b"unreadable training record"

    result = evaluation_schedule.tick(config, s3=s3, sagemaker=cloud, clock=lambda: NOW)

    assert result["status"] == "reconciled"
    assert result["targets"][0]["status"] == "Running"
    assert cloud.submissions == 1
    [job] = cloud.jobs.values()
    target = json.loads(job["HyperParameters"]["slot_evaluation_target"])
    assert target["request_data_spec"]["debug_data_json_pointer"] == "/metadata/debug"
    assert "control/training/ticks/training.json" not in s3.reads
    assert s3.objects["control/training/ticks/training.json"] == b"unreadable training record"
    assert any(key.startswith("control/evaluation/ticks/") for key in s3.objects)


def test_training_tick_does_not_run_configured_slot_evaluation():
    config = schedule.ScheduleConfig.from_dict({**config_document(), "parameter_store": "s3://test/parameters"})
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    s3.objects["control/evaluation/ticks/evaluation.json"] = b"unreadable evaluation record"
    ems = SimpleNamespace(
        get_active_algorithms=lambda: [],
        get_algorithm=lambda *_: pytest.fail("There are no training algorithms to resolve"),
    )

    assert schedule.tick(config, s3=s3, sagemaker=cloud, ems=ems, clock=lambda: NOW) == {
        "status": "reconciled",
        "targets": [],
    }
    assert cloud.submissions == 0
    assert s3.objects["control/evaluation/ticks/evaluation.json"] == b"unreadable evaluation record"
    assert not any(key.startswith("control/evaluation/ticks/") for key in s3.reads)
    assert any(key.startswith("control/training/ticks/") for key in s3.objects)
    assert not any(key.startswith("states/") for key in s3.reads)


def test_evaluation_cli_submits_only_evaluation_and_status_creates_only_s3(tmp_path, monkeypatch, capsys):
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    main, args, services = cli(tmp_path, monkeypatch, s3, cloud)

    assert main([*args, "schedule", "evaluation", "tick"]) == 0
    assert json.loads(capsys.readouterr().out)["targets"][0]["status"] == "Running"
    assert services == ["s3", "sagemaker"]
    assert cloud.submissions == 1
    services.clear()
    assert main([*args, "schedule", "evaluation", "status", "--slot", "search"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["tick_uri"] == "s3://test/" + max(
        key for key in s3.objects if key.startswith("control/evaluation/ticks/")
    )
    assert status["targets"][0]["slot"] == "search"
    assert services == ["s3"]


@pytest.mark.parametrize("scenario", ["missing", "ready"])
def test_evaluation_explain_is_read_only_and_reports_blockers(tmp_path, monkeypatch, capsys, scenario):
    s3, cloud = S3(), SageMaker()
    if scenario != "missing":
        commit_period(s3)
    main, args, _ = cli(tmp_path, monkeypatch, s3, cloud)

    def forbidden(*_, **__):
        pytest.fail("Explain must not write or submit")

    monkeypatch.setattr(s3, "put_object", forbidden)
    monkeypatch.setattr(cloud, "create_training_job", forbidden)

    assert main([*args, "schedule", "evaluation", "explain"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["view"] == "live"
    assert result["errors"] == []
    assert len(result["actions"]) == int(scenario == "ready")
    if scenario == "missing":
        assert result["targets"][0]["status"] == "Waiting"


@pytest.mark.parametrize(
    "selection",
    [
        ["--from", "2000-09-27", "--through", "2000-09-27"],
        ["--from", "2000-09-27T00:00:00+00:00", "--through", "2000-09-27T00:00:00+00:00"],
    ],
)
def test_explicit_evaluation_cli_dispatches_without_ems_auth(tmp_path, monkeypatch, capsys, selection):
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    main, args, _ = cli(tmp_path, monkeypatch, s3, cloud)

    assert main([*args, "schedule", "evaluation", "backfill", "--slot", "search", *selection]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["targets"][0]["status"] == "Running"
    assert result["targets"][0]["target"]["evaluation_cutoff_time"] == BOUNDARY.isoformat()
    assert cloud.submissions == 1


def test_explicit_evaluation_api_backfills_an_inclusive_range_without_affecting_training(monkeypatch):
    forbid_training_and_ems(monkeypatch)
    config = schedule.ScheduleConfig.from_dict(config_document())
    s3, cloud = S3(), SageMaker()
    older = BOUNDARY - timedelta(days=1)
    for boundary in (older, BOUNDARY):
        commit_window(s3, config.slot_evaluation, boundary)

    result = evaluation_schedule.backfill(
        config,
        slot="search",
        start=older,
        through=BOUNDARY,
        s3=s3,
        sagemaker=cloud,
        clock=lambda: NOW,
    )
    assert [row["target"]["evaluation_cutoff_time"] for row in result["targets"]] == [
        older.isoformat(),
        BOUNDARY.isoformat(),
    ]
    assert cloud.submissions == 2
    assert "control/training/ticks/training.json" not in s3.objects


def test_explicit_evaluation_cli_dry_run_does_not_submit_or_write(tmp_path, monkeypatch, capsys):
    s3, cloud = S3(), SageMaker()
    commit_period(s3)
    main, args, _ = cli(tmp_path, monkeypatch, s3, cloud)
    before = dict(s3.objects)

    assert (
        main([*args, "schedule", "evaluation", "backfill", "--slot", "search", "--from", "2000-09-27", "--dry-run"])
        == 0
    )
    assert json.loads(capsys.readouterr().out)["targets"][0]["status"] == "Planned"
    assert s3.objects == before
    assert cloud.submissions == 0


def test_period_selection_requires_a_configured_slot(monkeypatch):
    config = schedule.ScheduleConfig.from_dict(config_document())
    with pytest.raises(ValueError, match="not configured"):
        evaluation_schedule.tick(config, slot="other")
    with pytest.raises(ValueError, match="not configured"):
        evaluation_schedule.backfill(config, slot="other", start=BOUNDARY)


def test_missing_evaluation_config_fails_before_creating_clients(monkeypatch):
    def forbidden(**_):
        pytest.fail("An unconfigured evaluation must not create AWS clients")

    monkeypatch.setattr(schedule_aws.boto3, "Session", forbidden)
    config = schedule.ScheduleConfig.from_dict(document())
    with pytest.raises(ValueError, match="schedule.slot_evaluation"):
        evaluation_schedule.tick(config)


def test_training_requires_parameter_store_but_evaluation_config_does_not():
    settings = schedule.ScheduleConfig.from_dict(config_document())
    assert settings.parameter_store is None
    with pytest.raises(ValueError, match="Training requires parameter_store"):
        schedule.build_runtime(settings, s3=None, sagemaker=None, ems=None)
