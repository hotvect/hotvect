import json
from types import SimpleNamespace

import pytest
from botocore.exceptions import ClientError

import hotvect.schedule.aws as schedule_aws
from hotvect.extra import config as hv_config
from hotvect.schedule import training as schedule
from hotvect.test.unit.test_training_cli import document


def test_explicit_python_config_does_not_change_process_wide_selection(tmp_path):
    selected = tmp_path / "selected.json"
    explicit = tmp_path / "explicit.json"
    selected.write_text(json.dumps(document(job_name_prefix="selected")))
    explicit.write_text(json.dumps(document(job_name_prefix="python")))
    with hv_config.use_config_path(selected):
        assert schedule.ScheduleConfig.read(explicit).job_name_prefix == "python"
        assert hv_config.get_config_path() == selected
        assert schedule.ScheduleConfig.read().job_name_prefix == "selected"


def test_python_config_accepts_shared_dictionary():
    config = schedule.ScheduleConfig.from_dict(document())
    assert config.job_name_prefix == "hv-test"
    assert config.raw_config == document()


def test_python_config_reads_optional_running_job_limit():
    assert schedule.ScheduleConfig.from_dict(document()).max_running_jobs is None
    assert schedule.ScheduleConfig.from_dict(document(max_running_jobs=3)).max_running_jobs == 3


@pytest.mark.parametrize(
    "overrides", [{"parent": {}}, {"parent@ ": {}}, {"parent@*": {}}, {"parent*@>=1": {}}, {"parent@==1.0.0": []}]
)
def test_job_overrides_require_algorithm_version_specifiers_and_objects(overrides):
    with pytest.raises(ValueError, match="[Jj]ob override"):
        schedule.ScheduleConfig.from_dict(document(sagemaker_training_job_overrides=overrides))


@pytest.mark.parametrize(
    "selector,name,version,matched",
    [
        ("parent@>=9.3.0,<10.0.0", "parent", "9.2.9", False),
        ("parent@>=9.3.0,<10.0.0", "parent", "9.3.0", True),
        ("parent@>=9.3.0,<10.0.0", "parent", "9.10.0", True),
        ("parent@>=9.3.0,<10.0.0", "parent", "10.0.0", False),
        ("parent@>=9.3.0,<10.0.0", "other", "9.3.4", False),
        ("parent@==9.3.4", "parent", "9.3.4", True),
        ("parent@==9.3.4", "parent", "9.3.5", False),
        ("parent@>=9.3.0,<10.0.0,!=9.4.0", "parent", "9.4.0", False),
        ("parent@==9.3.*", "parent", "9.3.7", True),
        ("parent@>=9.3.0,<10.0.0", "parent", "9.4.0rc1", False),
        ("parent@>=9.4.0rc1,<10.0.0", "parent", "9.4.0rc1", True),
    ],
)
def test_job_override_version_selection(selector, name, version, matched):
    override = {"ResourceConfig": {"InstanceType": "ml.g7.2xlarge"}}
    config = schedule.ScheduleConfig.from_dict(document(sagemaker_training_job_overrides={selector: override}))
    assert config.training_job_override(name, version) == (override if matched else {})


@pytest.mark.parametrize("reverse", [False, True])
def test_overlapping_job_overrides_fail_even_when_one_matches_exactly(reverse):
    selectors = ["parent@>=9.3.0,<10.0.0", "parent@==9.3.4"]
    config = schedule.ScheduleConfig.from_dict(
        document(sagemaker_training_job_overrides=dict.fromkeys(selectors[::-1] if reverse else selectors, {}))
    )
    with pytest.raises(ValueError, match="Multiple job overrides match parent@9.3.4") as error:
        config.training_job_override("parent", "9.3.4")
    assert all(selector in str(error.value) for selector in selectors)


@pytest.mark.parametrize("location", ["defaults", "overrides"])
def test_hotvect_job_name_override_is_rejected_when_reading_config(location):
    raw = document()
    if location == "defaults":
        raw["schedule"]["sagemaker_training_job_definition"]["TrainingJobName"] = "configured"
    else:
        raw["schedule"]["sagemaker_training_job_overrides"] = {"parent@>=1,<2": {"TrainingJobName": "configured"}}
    with pytest.raises(ValueError, match="Cannot override Hotvect-managed job fields: TrainingJobName"):
        schedule.ScheduleConfig.from_dict(raw)


@pytest.mark.parametrize("limit", [0, -1, 1.5, "3", True])
def test_python_config_rejects_invalid_running_job_limit(limit):
    with pytest.raises(ValueError, match="max_running_jobs"):
        schedule.ScheduleConfig.from_dict(document(max_running_jobs=limit))


@pytest.mark.parametrize("attempts", [0, -1, 1.5, True])
def test_python_config_rejects_invalid_attempt_limit(attempts):
    with pytest.raises(ValueError, match="max_attempts"):
        schedule.ScheduleConfig.from_dict(document(max_attempts=attempts))


@pytest.mark.parametrize("prefix", ["", "-", "bad_prefix", "x" * 25, 3])
def test_python_config_rejects_invalid_job_name_prefix(prefix):
    with pytest.raises(ValueError, match="job_name_prefix"):
        schedule.ScheduleConfig.from_dict(document(job_name_prefix=prefix))


@pytest.mark.parametrize(
    "control",
    ["s3://test/hotvect/parameters/control", "s3://test/hotvect/parameters", "s3://test/hotvect"],
)
def test_training_rejects_control_prefix_overlapping_parameter_store(control):
    with pytest.raises(ValueError, match="must not overlap"):
        schedule.ScheduleConfig.from_dict(document(control_prefix=control)).require_parameter_store()


def test_python_config_rejects_bucket_root_control_prefix():
    with pytest.raises(ValueError, match="non-root"):
        schedule.ScheduleConfig.from_dict(document(control_prefix="s3://test"))


def test_python_config_allows_control_prefix_sharing_only_a_name_prefix_with_the_parameter_store():
    config = schedule.ScheduleConfig.from_dict(document(control_prefix="s3://test/hotvect/param/"))
    assert config.control_prefix == "s3://test/hotvect/param"


@pytest.mark.parametrize("raw", [[], None, "config"])
def test_python_config_rejects_non_object(raw):
    with pytest.raises(ValueError, match="expected object"):
        schedule.ScheduleConfig.from_dict(raw)


@pytest.mark.parametrize("dry_run", [False, True])
def test_tick_uses_injected_clients_and_returns_report_without_printing(monkeypatch, capsys, dry_run):
    config = schedule.ScheduleConfig.from_dict(document())
    clients = {name: object() for name in ("s3", "sagemaker", "ems", "readiness")}
    clock = object()
    report = {"view": "live", "targets": [], "actions": [], "errors": ["preview failure"]} if dry_run else []

    def forbidden(*args, **kwargs):
        pytest.fail("Injected clients must not initialize AWS or EMS")

    def build(received_config, **kwargs):
        assert received_config is config
        assert kwargs == {**clients, "clock": clock}

        def run(**options):
            assert options == ({"dry_run": True} if dry_run else {})
            return report

        return SimpleNamespace(run=run)

    monkeypatch.setattr(schedule_aws.boto3, "Session", forbidden)
    monkeypatch.setattr(schedule, "create_client_from_hotvect_config", forbidden)
    monkeypatch.setattr(schedule, "build_runtime", build)
    result = schedule.tick(config, **clients, clock=clock, dry_run=dry_run)
    assert result == (report if dry_run else {"status": "reconciled", "targets": report})
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("injected", [None, "s3", "sagemaker", "ems"])
def test_tick_initializes_only_missing_clients_from_config(monkeypatch, injected):
    config = schedule.ScheduleConfig.from_dict(document())
    clients = {name: object() for name in ("s3", "sagemaker", "ems")}
    created = []

    class Session:
        def __init__(self, **kwargs):
            assert kwargs == {"profile_name": "training", "region_name": "eu-central-1"}

        def client(self, service, *, config):
            assert config.connect_timeout == 5
            assert config.read_timeout == 30
            assert config.retries == {"mode": "standard", "total_max_attempts": 3}
            created.append(service)
            return clients[service]

    def ems_client(*, config):
        assert config is config_object.raw_config
        created.append("ems")
        return clients["ems"]

    def build(received_config, **kwargs):
        assert received_config is config
        assert kwargs == {**clients, "clock": None, "readiness": None}
        return SimpleNamespace(run=lambda: [])

    config_object = config
    monkeypatch.setattr(schedule_aws.boto3, "Session", Session)
    monkeypatch.setattr(schedule, "create_client_from_hotvect_config", ems_client)
    monkeypatch.setattr(schedule, "build_runtime", build)
    kwargs = {} if injected is None else {injected: clients[injected]}
    assert schedule.tick(config, **kwargs) == {"status": "reconciled", "targets": []}
    assert created == [name for name in clients if name != injected]


def test_tick_propagates_runtime_failure(monkeypatch, capsys):
    error = ExceptionGroup("Training reconciliation failed", [RuntimeError("EMS unavailable")])

    def run():
        raise error

    monkeypatch.setattr(schedule, "build_runtime", lambda *args, **kwargs: SimpleNamespace(run=run))
    with pytest.raises(ExceptionGroup) as raised:
        schedule.tick(
            schedule.ScheduleConfig.from_dict(document()),
            **{name: object() for name in ("s3", "sagemaker", "ems")},
        )
    assert raised.value is error
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("case", ["legacy-only", "recovery", "private-child", "shared-child"])
def test_live_tick_never_submits_or_registers_legacy_algorithms(case):
    from hotvect.schedule.state import S3TickState
    from hotvect.test.unit.test_training_coordinator import NOW, Ledger
    from hotvect.test.unit.test_training_jobs import SageMaker
    from hotvect.test.unit.test_training_requests import S3, algorithm, definition, jar, with_registered_definitions

    s3, cloud = S3(), SageMaker(Ledger())
    legacy = {**definition("legacy"), "hotvect_version": "11.7.0"}
    root = algorithm("legacy")
    jar(s3, legacy)
    all_registrations = {"legacy": root}
    config = schedule.ScheduleConfig.from_dict(document(data_environment="production"))
    state = S3TickState(s3, config.control_prefix, "training")
    if case == "recovery":
        state.write(
            {
                "targets": [
                    {
                        "algorithm": "legacy@1.0.0",
                        "training_cutoff_time": NOW.isoformat(),
                        "job_name": "historic-job",
                        "attempt_count": 1,
                        "root": "legacy@1.0.0",
                        "produce": {"legacy@1.0.0": True},
                        "completed_parameters": {"legacy@1.0.0": "existing"},
                    }
                ]
            },
            started_at=1,
        )
    elif case.endswith("-child"):
        root = algorithm("parent").model_copy(update={"absolute_s3_jar_path": "s3://test/parent.jar"})
        all_registrations["parent"] = root
        if case == "shared-child":
            parent = definition("parent", {"legacy@1.0.0": {"scope": "shared"}})
            bundled = definition("legacy")
        else:
            parent = definition("parent", {"legacy": {"hotvect_version": "12.2.0"}})
            bundled = legacy
        jar(s3, parent, bundled, key="parent.jar")
        s3.objects["data/parent-data/dt=2000-09-16/hour=05/_SUCCESS"] = b""

    ems = with_registered_definitions(
        SimpleNamespace(
            get_active_algorithms=lambda: [root], get_algorithm=lambda name, version: all_registrations[name]
        ),
        s3,
    )
    previous = state.read()
    if case == "legacy-only":
        assert schedule.tick(config, s3=s3, sagemaker=cloud, ems=ems, clock=lambda: NOW)["targets"] == []
    else:
        with pytest.raises(ExceptionGroup) as raised:
            schedule.tick(config, s3=s3, sagemaker=cloud, ems=ems, clock=lambda: NOW)
        assert any("legacy@1.0.0: declared Hotvect version 11.7.0" in str(e) for e in raised.value.exceptions)
    assert cloud.submissions == 0
    assert state.read() == previous
    assert all(key.endswith(".jar") or "/training/ticks/" in key or key.endswith("_SUCCESS") for key in s3.objects)


@pytest.mark.parametrize("image_kind", ["tag", "digest"])
@pytest.mark.parametrize("reject_primary", [False, True])
def test_direct_ticks_submit_and_recover_with_configured_images_without_ecr(
    monkeypatch, capsys, image_kind, reject_primary
):
    from hotvect.schedule.training import tick
    from hotvect.test.unit.test_training_coordinator import NOW, Ledger
    from hotvect.test.unit.test_training_jobs import SageMaker
    from hotvect.test.unit.test_training_requests import (
        IMAGE,
        S3,
        algorithm,
        definition,
        jar,
        with_registered_definitions,
    )

    s3 = S3()
    cloud = SageMaker(Ledger())
    parent = definition("parent")
    parent["hotvect_version"] = "12.0.0"
    parent["train_data_spec"].update(window="P1D", lag="PT0S", partition_duration="P1D")
    parent["parameter_updates"] = {"snapshot_interval": "P1D"}
    parent["sagemaker_training_job_definition"] = {
        "RoleArn": "arn:aws:iam::123456789012:role/algorithm-training",
        "HotvectSubmissionOptions": {"PreferredInstanceTypes": ["ml.g6.2xlarge", "ml.g7.2xlarge"]},
    }
    image = IMAGE if image_kind == "digest" else IMAGE.split("@", 1)[0] + ":1.0.0"
    parent["training_container"] = image
    jar(s3, parent)
    s3.objects["data/parent-data/dt=2000-09-15/_SUCCESS"] = b""
    registered = algorithm("parent").model_copy(update={"algorithm_training_image_name": image})
    ems = with_registered_definitions(
        SimpleNamespace(get_active_algorithms=lambda: [registered], get_algorithm=lambda *_: registered), s3
    )
    raw = document(data_environment="production", max_attempts=1)
    del raw["schedule"]["sagemaker_training_job_definition"]["RoleArn"]
    config = schedule.ScheduleConfig.from_dict(raw)
    requests = []
    create = cloud.create_training_job

    def submit(**request):
        assert "HotvectSubmissionOptions" not in request
        assert request["RoleArn"] == "arn:aws:iam::123456789012:role/algorithm-training"
        requests.append((request["TrainingJobName"], request["ResourceConfig"]["InstanceType"]))
        if reject_primary and len(requests) == 1:
            raise ClientError({"Error": {"Code": "ResourceLimitExceeded"}}, "CreateTrainingJob")
        return create(**request)

    monkeypatch.setattr(cloud, "create_training_job", submit)

    def forbidden(*args, **kwargs):
        pytest.fail("Scheduling with injected clients must not initialize an ECR client")

    monkeypatch.setattr(schedule_aws.boto3, "Session", forbidden)
    for _ in range(2):
        result = tick(config, s3=s3, sagemaker=cloud, ems=ems, clock=lambda: NOW)
        assert result["status"] == "reconciled"
        assert len(result["targets"]) == 1
    assert cloud.submissions == 1
    [name] = cloud.jobs
    assert requests == [(name, "ml.g6.2xlarge")] + ([(name, "ml.g7.2xlarge")] if reject_primary else [])
    [record] = schedule.status(config, s3=s3)["targets"]
    assert record["job_name"] == name
    assert record["attempt_count"] == 1
    assert all(job["AlgorithmSpecification"]["TrainingImage"] == image for job in cloud.configs.values())
    assert any(key.startswith("hotvect/schedule/training/ticks/") for key in s3.objects)
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize("selector", ["parent@==1.0.0", "parent@>=1.0.0,<2.0.0"])
def test_config_job_overrides_apply_to_new_attempts_and_can_be_removed(tmp_path, selector):
    from hotvect.test.unit.test_training_coordinator import NOW, Ledger
    from hotvect.test.unit.test_training_jobs import SageMaker
    from hotvect.test.unit.test_training_requests import (
        IMAGE,
        S3,
        algorithm,
        definition,
        jar,
        with_registered_definitions,
    )

    s3, cloud = S3(), SageMaker(Ledger())
    parent = definition("parent")
    parent["hotvect_version"] = "12.0.0"
    parent["train_data_spec"].update(window="P1D", lag="PT0S", partition_duration="P1D")
    parent["parameter_updates"] = {"snapshot_interval": "P1D"}
    parent["sagemaker_training_job_definition"] = {
        "ResourceConfig": {"InstanceType": "ml.g6.2xlarge"},
        "EnableManagedSpotTraining": False,
    }
    jar(s3, parent)
    s3.objects["data/parent-data/dt=2000-09-15/_SUCCESS"] = b""
    registered = algorithm("parent").model_copy(update={"algorithm_training_image_name": IMAGE})
    ems = with_registered_definitions(
        SimpleNamespace(get_active_algorithms=lambda: [registered], get_algorithm=lambda *_: registered), s3
    )
    override = {
        "ResourceConfig": {"InstanceType": "ml.g7.2xlarge", "VolumeSizeInGB": 200},
        "EnableManagedSpotTraining": False,
        "StoppingCondition": {"MaxRuntimeInSeconds": 86400, "MaxWaitTimeInSeconds": 90000},
    }
    raw = document(
        data_environment="production",
        max_attempts=3,
        sagemaker_training_job_overrides={"parent@>=2.0.0,<3.0.0": override},
    )
    raw["schedule"]["sagemaker_training_job_definition"].update(
        ResourceConfig={"InstanceType": "ml.m5.4xlarge", "VolumeSizeInGB": 100},
        EnableManagedSpotTraining=True,
    )
    path = tmp_path / "hotvect.json"

    def tick():
        path.write_text(json.dumps(raw))
        return schedule.tick(schedule.ScheduleConfig.read(path), s3=s3, sagemaker=cloud, ems=ems, clock=lambda: NOW)

    tick()
    [first] = cloud.jobs
    assert cloud.configs[first]["ResourceConfig"]["InstanceType"] == "ml.m5.4xlarge"
    assert cloud.configs[first]["EnableManagedSpotTraining"] is True

    raw["schedule"]["sagemaker_training_job_overrides"][selector] = override
    tick()
    assert cloud.submissions == 1
    assert cloud.configs[first]["ResourceConfig"]["InstanceType"] == "ml.m5.4xlarge"

    cloud.jobs[first] = "Failed"
    cloud.failure_reasons[first] = "CapacityError: instance unavailable"
    tick()
    second = next(name for name in cloud.jobs if name != first)
    assert cloud.configs[second]["ResourceConfig"] == {
        "InstanceType": "ml.g7.2xlarge",
        "InstanceCount": 1,
        "VolumeSizeInGB": 200,
    }
    assert cloud.configs[second]["EnableManagedSpotTraining"] is False
    assert cloud.configs[second]["StoppingCondition"] == override["StoppingCondition"]

    del raw["schedule"]["sagemaker_training_job_overrides"][selector]
    cloud.jobs[second] = "Failed"
    cloud.failure_reasons[second] = "CapacityError: instance unavailable"
    tick()
    third = next(name for name in cloud.jobs if name not in {first, second})
    assert cloud.configs[third]["ResourceConfig"]["InstanceType"] == "ml.m5.4xlarge"
    assert cloud.configs[third]["ResourceConfig"]["VolumeSizeInGB"] == 100
    assert cloud.configs[third]["EnableManagedSpotTraining"] is True


@pytest.mark.parametrize("command", ["tick", "explain", "status"])
def test_cli_delegates_to_public_python_api(monkeypatch, capsys, command):
    from hotvect.schedule.cli import execute

    config = schedule.ScheduleConfig.from_dict(document())
    result = {"errors": ["preview failure"]} if command == "explain" else {"targets": []}
    calls = []
    monkeypatch.setattr(schedule.ScheduleConfig, "read", lambda: config)

    def invoke(received_config, **kwargs):
        assert received_config is config
        calls.append(kwargs)
        return result

    monkeypatch.setattr(schedule, "tick" if command != "status" else "status", invoke)
    assert execute(
        SimpleNamespace(schedule_workstream="training", schedule_command=command, algorithm="parent", dry_run=False)
    ) == int(command == "explain")
    assert calls == ([{"algorithm": "parent"}] if command == "status" else [{"dry_run": command == "explain"}])
    assert json.loads(capsys.readouterr().out) == result


@pytest.mark.parametrize("error_code", ["ValidationException", "AccessDeniedException"])
def test_rejected_creation_recovers_after_correction_and_explicit_retry(tmp_path, monkeypatch, error_code):
    from hotvect.test.unit.test_training_coordinator import NOW, Ledger
    from hotvect.test.unit.test_training_jobs import SageMaker
    from hotvect.test.unit.test_training_requests import S3, algorithm, definition, jar, with_registered_definitions

    s3, cloud = S3(), SageMaker(Ledger())
    parent = definition("parent")
    parent["train_data_spec"].update(window="P1D", lag="PT0S", partition_duration="P1D")
    parent["parameter_updates"] = {"snapshot_interval": "P1D"}
    jar(s3, parent)
    s3.objects["data/parent-data/dt=2000-09-15/_SUCCESS"] = b""
    registered = algorithm("parent")
    ems = with_registered_definitions(
        SimpleNamespace(get_active_algorithms=lambda: [registered], get_algorithm=lambda *_: registered), s3
    )
    raw = document(data_environment="production", max_attempts=1)
    path = tmp_path / "hotvect.json"
    permission_restored = False
    calls = []
    create = cloud.create_training_job

    def submit(**request):
        calls.append(request)
        if not permission_restored or request["RoleArn"].endswith("/invalid"):
            raise ClientError({"Error": {"Code": error_code, "Message": "Role rejected"}}, "CreateTrainingJob")
        return create(**request)

    monkeypatch.setattr(cloud, "create_training_job", submit)

    def tick(retry=False):
        path.write_text(json.dumps(raw))
        action = schedule.retry if retry else schedule.tick
        return action(schedule.ScheduleConfig.read(path), s3=s3, sagemaker=cloud, ems=ems, clock=lambda: NOW)

    if error_code == "ValidationException":
        permission_restored = True
        raw["schedule"]["sagemaker_training_job_definition"]["RoleArn"] = "arn:aws:iam::123456789012:role/invalid"
    for _ in range(2):
        with pytest.raises(ExceptionGroup, match="reconciliation failed"):
            tick()
        [record] = schedule.status(schedule.ScheduleConfig.read(path), s3=s3)["targets"]
        assert "Role rejected" in record["submission_error"]
        assert record["attempt_count"] == 1
    assert len(calls) == 1
    assert not cloud.jobs

    permission_restored = True
    raw["schedule"]["sagemaker_training_job_definition"]["RoleArn"] = "arn:aws:iam::123456789012:role/corrected"
    tick(retry=True)
    with pytest.raises(ExceptionGroup):
        tick()
    assert len(calls) == 2
    assert cloud.submissions == 1
    [scheduled] = schedule.status(schedule.ScheduleConfig.read(path), s3=s3)["targets"]
    assert scheduled["attempt_count"] == 1
    assert "submission_error" in scheduled
