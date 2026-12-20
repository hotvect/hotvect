import copy
import json
import runpy
from pathlib import Path
from time import time_ns
from types import SimpleNamespace

import pytest

from hotvect.schedule.state import S3TickState
from hotvect.schedule.training import status as schedule_status
from hotvect.test.unit.test_training_cli import document
from hotvect.test.unit.test_training_requests import S3

CONTROL = "s3://test/hotvect/schedule"


def report(record, *, algorithm=None):
    client = S3()
    S3TickState(client, CONTROL, "training").write(record, started_at=time_ns())
    before = copy.deepcopy(client.objects)
    client.reads.clear()

    def forbidden(**_):
        pytest.fail("Status must only read retained tick records")

    client.put_object = client.delete_object = forbidden
    result = schedule_status(SimpleNamespace(control_prefix=CONTROL), s3=client, algorithm=algorithm)
    assert client.objects == before
    assert client.reads == list(before)
    return result


def test_status_reports_only_recorded_facts_not_guessed_remote_status():
    target = {
        "algorithm": "parent@1.0.0",
        "training_cutoff_time": "2000-09-16T06:00:00+00:00",
        "job_name": "hv-test-one",
        "attempt_count": 1,
    }
    rejected = {
        **target,
        "job_name": "hv-test-two",
        "submission_error": "Job submission rejected: Invalid configuration",
    }
    record = {"targets": [target, rejected]}
    result = report(record)
    assert result["view"] == "recorded"
    assert result["targets"] == [target, rejected]
    assert set(result) == {"view", "control_prefix", "tick_uri", "targets"}
    assert "status" not in json.dumps(result)


@pytest.mark.parametrize("algorithm", ["parent", "parent@1.0.0"])
def test_algorithm_filter_matches_exact_targets(algorithm):
    parent = {
        "algorithm": "parent@1.0.0",
        "training_cutoff_time": "2000-09-16T06:00:00Z",
        "job_name": "parent-job",
        "attempt_count": 1,
    }
    other = {
        "algorithm": "other@2.0.0",
        "training_cutoff_time": "2000-09-16T06:00:00Z",
        "job_name": "other-job",
        "attempt_count": 1,
    }
    record = {"targets": [parent, other]}
    assert report(record, algorithm=algorithm)["targets"] == [parent]
    for unmatched in ("parent@2.0.0", "par", "unknown"):
        assert report(record, algorithm=unmatched)["targets"] == []


def test_status_preserves_exact_subdaily_patch_boundaries():
    target = {
        "algorithm": "state@1.0.0",
        "training_cutoff_time": "2000-09-16T06:00:00Z",
        "base_training_cutoff_time": "2000-09-16T05:55:00Z",
        "job_name": "patch-job",
        "attempt_count": 1,
    }
    assert report({"targets": [target]})["targets"] == [target]


def test_status_reads_current_record_without_changing_it():
    client = S3()
    control = S3TickState(client, CONTROL, "training")
    target = {"algorithm": "child@1.0.0", "training_cutoff_time": "2000-09-16T06:00:00Z", "attempt_count": 1}
    for index, job_name in enumerate(("job-one", "job-two")):
        control.write({"targets": [{**target, "job_name": job_name}]}, started_at=time_ns())
    control.write({"targets": []}, started_at=time_ns())
    before = dict(client.objects)
    result = schedule_status(SimpleNamespace(control_prefix=CONTROL), s3=client)
    assert result["targets"] == []
    assert client.reads == [max(client.objects)]
    assert result["tick_uri"] == "s3://test/" + max(client.objects)
    assert client.objects == before


def test_cli_status_uses_shared_config_and_only_creates_an_s3_client(tmp_path, monkeypatch, capsys):
    client = S3()
    configuration = document()
    del configuration["experiment_management"]
    path = tmp_path / "config.json"
    path.write_text(json.dumps(configuration))
    calls = []

    class Session:
        def __init__(self, **kwargs):
            assert kwargs == {"profile_name": "training", "region_name": "eu-central-1"}

        def client(self, service, **kwargs):
            calls.append(service)
            assert service == "s3"
            return client

    def forbidden(*_, **__):
        pytest.fail("Status must not initialize a runtime or change storage")

    client.put_object = client.delete_object = forbidden
    monkeypatch.setattr("hotvect.schedule.aws.boto3.Session", Session)
    monkeypatch.setattr("hotvect.schedule.training.build_runtime", forbidden)
    monkeypatch.setattr("hotvect.schedule.training.create_client_from_hotvect_config", forbidden)
    executable = Path(__file__).resolve().parents[3] / "bin" / "hv"
    main = runpy.run_path(str(executable))["main"]
    assert main(["--config-path", str(path), "schedule", "training", "status", "--algorithm", "child"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["control_prefix"] == CONTROL
    assert result["tick_uri"] is None
    assert result["targets"] == []
    assert calls == ["s3"]


def test_status_does_not_initialize_missing_control_state():
    client = S3()
    assert schedule_status(SimpleNamespace(control_prefix=CONTROL), s3=client)["tick_uri"] is None
    assert client.objects == {}
