import json
import runpy
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from hotvect.extra import config as hv_config
from hotvect.schedule.config import ScheduleConfig
from hotvect.schedule.training import build_runtime


def document(**schedule):
    return {
        "parameter_store": "s3://test/hotvect/parameters",
        "experiment_management": {
            "url": "https://ems.invalid",
            "token_provider_command": "print-token",
            "worker_token_secret_id": "dev/ems/token",
        },
        "aws": {"profile": "training", "region": "eu-central-1"},
        "schedule": {
            "data_environment": "test",
            "control_prefix": "s3://test/hotvect/schedule",
            "job_name_prefix": "hv-test",
            "sagemaker_training_job_definition": {
                "RoleArn": "arn:aws:iam::123456789012:role/hotvect",
                "VpcConfig": {"Subnets": ["subnet-one"], "SecurityGroupIds": ["sg-one"]},
            },
            **schedule,
        },
    }


def write(path, value):
    path.write_text(json.dumps(value))
    return path


def read_config(path):
    with hv_config.use_config_path(path):
        return ScheduleConfig.read()


def test_schedule_reads_one_shared_json_config_and_derives_job_storage(tmp_path):
    config = read_config(write(tmp_path / "config.json", document()))
    assert config.data_environment == "test"
    assert config.control_prefix == "s3://test/hotvect/schedule"
    assert config.jobs_prefix == "s3://test/hotvect/schedule/jobs"
    assert config.parameter_store == "s3://test/hotvect/parameters"
    assert config.aws_profile == "training"
    assert config.raw_config["experiment_management"]["url"] == "https://ems.invalid"


def test_explicit_config_replaces_the_home_config(tmp_path, monkeypatch):
    home = write(tmp_path / "home.json", document(job_name_prefix="home"))
    explicit = write(tmp_path / "explicit.json", document(job_name_prefix="explicit"))
    monkeypatch.setattr(hv_config, "DEFAULT_CONFIG_PATH", home)
    assert ScheduleConfig.read().job_name_prefix == "home"
    assert read_config(explicit).job_name_prefix == "explicit"


def test_domain_model_artifacts_are_explicit_schedule_host_inputs(tmp_path):
    config = read_config(
        write(tmp_path / "config.json", document(domain_model_jar_s3_uris=["s3://test/contracts/domain-v1.jar"]))
    )
    assert config.domain_model_jar_s3_uris == ["s3://test/contracts/domain-v1.jar"]


@pytest.mark.parametrize("uris", ["s3://test/domain.jar", ["/tmp/domain.jar"], ["s3://test/domain.jar"] * 2, [3]])
def test_invalid_domain_model_artifacts_are_rejected(tmp_path, uris):
    with pytest.raises(ValueError):
        read_config(write(tmp_path / "config.json", document(domain_model_jar_s3_uris=uris)))


def test_runtime_passes_domain_jar_uris_without_downloading_them(tmp_path):
    from hotvect.test.unit.test_training_coordinator import NOW
    from hotvect.test.unit.test_training_requests import (
        IMAGE,
        S3,
        algorithm,
        definition,
        jar,
        spec,
        with_registered_definitions,
    )

    s3 = S3()
    s3.objects["domain.jar"] = b"domain-contract"
    definitions = [definition(name) for name in ("parent", "other")]
    for item in definitions:
        item["train_data_spec"].update(window="P1D", lag="P1D", partition_duration="PT1H")
    jar(s3, *definitions)
    config = read_config(
        write(
            tmp_path / "config.json",
            document(data_environment="production", domain_model_jar_s3_uris=["s3://test/domain.jar"]),
        )
    )
    ems = with_registered_definitions(SimpleNamespace(get_algorithm=lambda name, version: algorithm(name)), s3)
    runtime = build_runtime(config, s3=s3, sagemaker=None, ems=ems, clock=lambda: NOW)
    for name in ("parent", "other"):
        registered = algorithm(name).model_copy(update={"algorithm_training_image_name": IMAGE})
        prepared = runtime.prepare_target(spec=spec(name + "@1.0.0"), algorithm=registered)
        assert prepared.nodes[name + "@1.0.0"].profile["domain_model_jar_s3_uris"] == ["s3://test/domain.jar"]
    assert "domain.jar" not in s3.reads


@pytest.mark.parametrize(
    "change,message",
    [
        ({"sources": {}}, "Unknown schedule settings"),
        ({"jobs_prefix": "s3://test/jobs"}, "Unknown schedule settings"),
        ({"job_prefix": "legacy"}, "Unknown schedule settings"),
        ({"environment": "test"}, "Unknown schedule settings"),
        ({"max_jobs": 8}, "Unknown schedule settings"),
    ],
)
def test_abandoned_scheduler_settings_are_rejected(tmp_path, change, message):
    with pytest.raises(ValueError, match=message):
        read_config(write(tmp_path / "config.json", document(**change)))


def test_public_cli_exposes_schedule_training_tick_status_and_explain():
    executable = Path(__file__).resolve().parents[3] / "bin" / "hv"
    result = subprocess.run(
        [sys.executable, str(executable), "schedule", "--help"], text=True, capture_output=True, check=True
    )
    assert "training" in result.stdout
    assert "evaluation" in result.stdout
    training = subprocess.run(
        [sys.executable, str(executable), "schedule", "training", "--help"],
        text=True,
        capture_output=True,
        check=True,
    )
    assert "tick" in training.stdout
    assert "status" in training.stdout
    assert "explain" in training.stdout
    tick = subprocess.run(
        [sys.executable, str(executable), "schedule", "training", "tick", "--help"],
        text=True,
        capture_output=True,
        check=True,
    )
    assert "--config" not in tick.stdout
    assert "without waiting for training jobs" in tick.stdout
    status = subprocess.run(
        [sys.executable, str(executable), "schedule", "training", "status", "--help"],
        text=True,
        capture_output=True,
        check=True,
    )
    assert "--algorithm NAME[@VERSION]" in status.stdout
    assert "Read-only JSON" in status.stdout
    assert "--config" not in status.stdout
    explain = subprocess.run(
        [sys.executable, str(executable), "schedule", "training", "explain", "--help"],
        text=True,
        capture_output=True,
        check=True,
    )
    assert "without submitting jobs" in " ".join(explain.stdout.split())
    rejected = subprocess.run([sys.executable, str(executable), "schedule"], text=True, capture_output=True)
    assert rejected.returncode == 2
    assert "required: <schedule-workstream>" in rejected.stderr


@pytest.mark.parametrize(
    "arguments",
    [
        ["schedule", "training"],
        ["schedule", "tick"],
        ["schedule", "status"],
        ["schedule", "explain"],
        ["schedule", "evaluation"],
        ["schedule", "unknown", "tick"],
    ],
)
def test_schedule_requires_an_explicit_supported_workstream_and_operation(arguments, monkeypatch):
    executable = Path(__file__).resolve().parents[3] / "bin" / "hv"
    main = runpy.run_path(str(executable))["main"]

    def forbidden():
        pytest.fail("Invalid command must fail before reading config")

    monkeypatch.setattr(ScheduleConfig, "read", forbidden)
    with pytest.raises(SystemExit) as error:
        main(arguments)
    assert error.value.code == 2


def test_schedule_tick_dispatches_with_selected_config(tmp_path, monkeypatch):
    executable = Path(__file__).resolve().parents[3] / "bin" / "hv"
    main = runpy.run_path(str(executable))["main"]
    received = []
    monkeypatch.setattr("hotvect.schedule.cli.execute", lambda args: received.append(hv_config.get_config_path()) or 0)
    config = tmp_path / "config.json"
    assert main(["--config-path", str(config), "schedule", "training", "tick"]) == 0
    assert received == [config]


@pytest.mark.parametrize("scenario", ["missing", "ready", "invalid"])
def test_explain_cli_uses_live_tick_discovery_and_never_writes(tmp_path, monkeypatch, capsys, scenario):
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
    if scenario == "invalid":
        parent["train_data_spec"]["window"] = "PT0S"
    jar(s3, parent)
    if scenario == "ready":
        s3.objects["data/parent-data/dt=2000-09-15/_SUCCESS"] = b""
    registered = algorithm("parent").model_copy(update={"algorithm_training_image_name": IMAGE})
    ems = with_registered_definitions(
        SimpleNamespace(get_active_algorithms=lambda: [registered], get_algorithm=lambda *_: registered), s3
    )
    config = write(tmp_path / "config.json", document(data_environment="production"))

    def forbidden(*_, **__):
        pytest.fail("Explain must not write or submit")

    monkeypatch.setattr(s3, "put_object", forbidden)
    monkeypatch.setattr(s3, "delete_object", forbidden)
    monkeypatch.setattr(cloud, "create_training_job", forbidden)
    monkeypatch.setattr("hotvect.schedule.training.create_client_from_hotvect_config", lambda **_: ems)
    monkeypatch.setattr(
        "hotvect.schedule.aws.boto3.Session",
        lambda **_: SimpleNamespace(client=lambda service, **_: {"s3": s3, "sagemaker": cloud}[service]),
    )
    original = build_runtime
    monkeypatch.setattr(
        "hotvect.schedule.training.build_runtime",
        lambda config, **kwargs: original(config, **{**kwargs, "clock": lambda: NOW}),
    )
    executable = Path(__file__).resolve().parents[3] / "bin" / "hv"
    main = runpy.run_path(str(executable))["main"]
    assert main(["--config-path", str(config), "schedule", "training", "explain"]) == int(scenario == "invalid")
    result = json.loads(capsys.readouterr().out)
    assert result["view"] == "live"
    assert bool(result["errors"]) == (scenario == "invalid")
    assert len(result["actions"]) == int(scenario == "ready")
    if scenario == "missing":
        assert "Missing completed partition" in str(result["targets"])
