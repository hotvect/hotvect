from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import zipfile
from urllib.parse import urlsplit

import pytest
import requests
from pydantic import ValidationError

from hotvect.experiment_management.algorithm_definitions import jar_definitions
from hotvect.experiment_management.client import ExperimentManagementClient
from hotvect.experiment_management.commands import ExperimentCommand
from hotvect.test.unit.test_training_requests import S3
from hotvect.utils import MalformedAlgorithmException

_APPROVAL_ID = "00000000-0000-4000-8000-000000000001"
_ALGORITHM = {
    "algorithm_name": "ranker",
    "algorithm_version": "1.0.0",
    "state": "ACTIVE",
    "absolute_s3_jar_path": "s3://artifacts/ranker-1.0.0.jar",
    "algorithm_training_image_name": "",
    "parameter_mode": "NONE",
    "created_at": "2000-10-07T10:00:00Z",
}
_EXPERIMENT = {
    "experiment_id": 42,
    "experiment_name": "treatment",
    "created_at": "2000-10-07T10:00:00Z",
    "terminated_at": None,
    "variants": [{"variant_id": 7, "algorithm": _ALGORITHM, "is_control": True, "shard_allocation_ratio": 1}],
    "ramp_up_percentage": 25,
}
_EXPERIMENT_SPEC = {
    "experiment_name": "treatment",
    "number_of_shards": 10,
    "ramp_up_percentage": 25,
    "variants": [
        {
            "algorithm_name": "ranker",
            "algorithm_version": "1.0.0",
            "is_control": True,
            "shard_allocation_ratio": 1,
        }
    ],
}
_ALGORITHM_SPEC = {
    "algorithm_name": "ranker",
    "algorithm_version": "1.0.0",
    "absolute_s3_jar_path": "s3://artifacts/ranker-1.0.0.jar",
    "parameter_mode": "NONE",
}
_DEFINITION = {"algorithm_name": "ranker", "algorithm_version": "1.0.0", "hotvect_version": "12.9.0"}
_PARAMETER_SPEC = {
    "algorithm_parameter_id": "ranker-params-1",
    "algorithm": {"algorithm_name": "ranker", "algorithm_version": "1.0.0"},
    "absolute_s3_path": "s3://artifacts/ranker-params-1.zip",
    "training_cutoff_time": "2000-10-22T00:00:00Z",
}


def _jar(*definitions) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("com/example/Ranker.class", b"\xca\xfe\xba\xbe")
        for definition in definitions:
            archive.writestr(definition["algorithm_name"] + "-algorithm-definition.json", json.dumps(definition))
    return buffer.getvalue()


def _response(status: int, body=None) -> requests.Response:
    response = requests.Response()
    response.status_code = status
    response._content = b"" if body is None else json.dumps(body).encode()
    return response


@pytest.fixture
def ems_transport(monkeypatch):
    calls = []
    client = ExperimentManagementClient(base_url="https://ems.example.test", auth=None)
    s3 = S3()
    s3.objects["ranker-1.0.0.jar"] = _jar(_DEFINITION)
    monkeypatch.setattr("boto3.client", lambda service, **_: s3)

    def request(**kwargs):
        calls.append(kwargs)
        target = urlsplit(kwargs["url"]).path
        if kwargs["method"] == "GET":
            if target == "/slots":
                return _response(200, [{"name": "test-slot", "created_at": "2000-10-07T10:00:00Z", "salts": ["salt"]}])
            if target == "/slots/test-slot/experiments":
                return _response(200, {"slot_name": "test-slot", "experiments": [_EXPERIMENT]})
            if target == "/slots/test-slot/variants":
                return _response(
                    200,
                    {
                        "variants": [
                            {
                                "variant_id": 7,
                                "algorithm": _ALGORITHM,
                                "experiment": _EXPERIMENT,
                                "created_at": "2000-10-07T10:00:00Z",
                                "terminated_at": None,
                                "is_default": False,
                                "is_control": True,
                                "shard_allocation_ratio": 1,
                            }
                        ]
                    },
                )
            raise AssertionError(f"Unexpected GET {target}")
        if target == "/approval-requests":
            operation = json.loads(kwargs["data"])
            body = base64.b64decode(operation["body_base64"])
            digest_input = f'{operation["method"]}\n{operation["target"]}\n{hashlib.sha256(body).hexdigest()}\n'
            return _response(
                201,
                {
                    **operation,
                    "approval_id": _APPROVAL_ID,
                    "request_sha256": hashlib.sha256(digest_input.encode()).hexdigest(),
                    "requester_id": "requester-a",
                    "approved_at": None,
                    "executed_at": None,
                    "rejected_at": None,
                    "emergency_reference": None,
                },
            )
        return _response(428, {"error_message": "Dual approval is required."})

    monkeypatch.setattr("hotvect.experiment_management.client.requests.request", request)
    monkeypatch.setattr("hotvect.experiment_management.commands._create_client_from_args", lambda args: client)
    return calls


def _parse(argv):
    parser = argparse.ArgumentParser()
    ExperimentCommand.register_parser(parser)
    return parser.parse_args(argv)


# The 10 business write routes supported by the operator CLI.
@pytest.mark.parametrize(
    "argv,spec,method,target,body",
    [
        (
            ["experiment", "create", "--slot-name", "test-slot"],
            _EXPERIMENT_SPEC,
            "POST",
            "/slots/test-slot/experiments",
            _EXPERIMENT_SPEC,
        ),
        (
            ["experiment", "ramp-up", "--experiment-id", "42", "--percentage", "50"],
            None,
            "PATCH",
            "/slots/test-slot/experiments/42/changeRampUpPercentage",
            {"new_ramp_up_percentage": 50},
        ),
        (
            ["experiment", "terminate", "--experiment-id", "42"],
            None,
            "PUT",
            "/slots/test-slot/experiments/42/terminate",
            None,
        ),
        (
            ["algorithm", "create"],
            _ALGORITHM_SPEC,
            "POST",
            "/algorithms",
            {**_ALGORITHM_SPEC, "algorithm_training_image_name": "", "definitions": {"ranker": _DEFINITION}},
        ),
        (
            [
                "algorithm",
                "state",
                "--algorithm-name",
                "ranker",
                "--algorithm-version",
                "1.0.0",
                "--state",
                "ACTIVE",
            ],
            None,
            "PATCH",
            "/algorithms/ranker/1.0.0",
            {"state": "ACTIVE"},
        ),
        (
            [
                "algorithm",
                "promote",
                "--slot-name",
                "test-slot",
                "--algorithm-name",
                "ranker",
                "--algorithm-version",
                "1.0.0",
            ],
            None,
            "PUT",
            "/algorithms/ranker/1.0.0/promote",
            {"slot_name": "test-slot"},
        ),
        (
            ["algorithm", "parameter", "create"],
            _PARAMETER_SPEC,
            "POST",
            "/algorithm-parameters",
            _PARAMETER_SPEC,
        ),
        (
            [
                "variant",
                "algorithm",
                "--variant-id",
                "7",
                "--algorithm-name",
                "ranker",
                "--algorithm-version",
                "1.0.0",
            ],
            None,
            "PATCH",
            "/slots/test-slot/variants/7/updateAlgorithm",
            {"algorithm_name": "ranker", "algorithm_version": "1.0.0"},
        ),
        (
            ["forced-assignment", "set", "--slot-name", "test-slot", "--user-id", "user 1?", "--variant-id", "7"],
            None,
            "PUT",
            "/slots/test-slot/userForcedAssignments/user%201%3F",
            {"variant_id": 7},
        ),
        (
            ["forced-assignment", "delete", "--slot-name", "test-slot", "--user-id", "user 1?"],
            None,
            "DELETE",
            "/slots/test-slot/userForcedAssignments/user%201%3F",
            None,
        ),
    ],
)
def test_supported_business_mutations_register_the_exact_protected_operation(
    argv, spec, method, target, body, tmp_path, ems_transport, capsys
):
    if spec is not None:
        path = tmp_path / "spec.json"
        path.write_text(json.dumps(spec))
        argv = [*argv, "--spec-file", str(path)]
    ExperimentCommand().execute(_parse([*argv, "--reason", "Reviewed change"]))

    writes = [call for call in ems_transport if call["method"] != "GET"]
    assert len(writes) == 2
    operation, registration = writes
    assert operation["method"] == method
    assert operation["url"] == "https://ems.example.test" + target
    assert operation["headers"] == {"Content-Type": "application/json"}
    assert operation["allow_redirects"] is False
    expected_bytes = b"" if body is None else json.dumps(body, sort_keys=True, separators=(",", ":")).encode()
    assert operation["data"] == expected_bytes
    assert registration["url"] == "https://ems.example.test/approval-requests"
    assert registration["allow_redirects"] is False
    assert json.loads(registration["data"]) == {
        "method": method,
        "target": target,
        "content_type": "application/json",
        "body_base64": base64.b64encode(expected_bytes).decode(),
        "reason": "Reviewed change",
    }
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "approval_requested"
    assert output["approval"]["approval_id"] == _APPROVAL_ID
    assert output["approval"]["body"] == body


@pytest.mark.parametrize(
    "command,spec",
    [
        (["algorithm", "create"], {**_ALGORITHM_SPEC, "parameter_mode": None}),
        (["algorithm", "create"], {**_ALGORITHM_SPEC, "algorithm_name": ""}),
        (["algorithm", "create"], {**_ALGORITHM_SPEC, "unexpected_field": True}),
        (["algorithm", "create"], {**_ALGORITHM_SPEC, "definitions": {"ranker": _DEFINITION}}),
        (["algorithm", "parameter", "create"], {**_PARAMETER_SPEC, "created_at": "2000-10-07T10:00:00"}),
        (["experiment", "create", "--slot-name", "test-slot"], {**_EXPERIMENT_SPEC, "ramp_up_percentage": 101}),
        (["experiment", "create", "--slot-name", "test-slot"], {**_EXPERIMENT_SPEC, "variants": []}),
        (
            ["experiment", "create", "--slot-name", "test-slot"],
            {**_EXPERIMENT_SPEC, "variants": [{**_EXPERIMENT_SPEC["variants"][0], "algoritm_name": "typo"}]},
        ),
    ],
)
def test_invalid_specs_fail_before_any_ems_request(command, spec, tmp_path, ems_transport):
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    with pytest.raises(ValidationError):
        ExperimentCommand().execute(_parse([*command, "--spec-file", str(path), "--reason", "Reviewed change"]))
    assert ems_transport == []


@pytest.mark.parametrize(
    "command",
    [
        ["experiment", "terminate", "--experiment-id", "42"],
        ["algorithm", "parameter", "create", "--spec-file", "params.json"],
    ],
)
def test_new_mutations_require_an_audit_reason(command):
    with pytest.raises(SystemExit):
        _parse(command)


def test_default_parameter_mode_matches_the_ems_required_default(tmp_path, ems_transport, capsys):
    spec = {key: value for key, value in _ALGORITHM_SPEC.items() if key != "parameter_mode"}
    path = tmp_path / "algorithm.json"
    path.write_text(json.dumps(spec))
    ExperimentCommand().execute(
        _parse(["algorithm", "create", "--spec-file", str(path), "--reason", "Register artifact"])
    )
    assert json.loads(ems_transport[0]["data"])["parameter_mode"] == "REQUIRED"
    assert json.loads(capsys.readouterr().out)["status"] == "approval_requested"


@pytest.mark.parametrize("cutoff", [None, "2000-10-22T00:00:00"])
def test_parameter_registration_requires_an_aware_cutoff(tmp_path, ems_transport, cutoff):
    spec = dict(_PARAMETER_SPEC)
    if cutoff is None:
        del spec["training_cutoff_time"]
    else:
        spec["training_cutoff_time"] = cutoff
    path = tmp_path / "parameter.json"
    path.write_text(json.dumps(spec))
    with pytest.raises(ValueError, match="training_cutoff_time"):
        ExperimentCommand().execute(
            _parse(["algorithm", "parameter", "create", "--spec-file", str(path), "--reason", "Register artifact"])
        )
    assert ems_transport == []


@pytest.mark.parametrize("percentage", [-1, 101])
def test_ramp_up_bounds_fail_before_reading_ems(percentage, ems_transport):
    with pytest.raises(ValueError, match="between 0 and 100"):
        ExperimentCommand().execute(
            _parse(
                [
                    "experiment",
                    "ramp-up",
                    "--experiment-id",
                    "42",
                    "--percentage",
                    str(percentage),
                    "--reason",
                    "Change traffic",
                ]
            )
        )
    assert ems_transport == []


def test_registration_requires_the_jar_to_define_the_registered_version(tmp_path, ems_transport):
    path = tmp_path / "algorithm.json"
    path.write_text(json.dumps({**_ALGORITHM_SPEC, "algorithm_version": "2.0.0"}))
    with pytest.raises(ValueError, match="does not define ranker@2.0.0"):
        ExperimentCommand().execute(
            _parse(["algorithm", "create", "--spec-file", str(path), "--reason", "Register artifact"])
        )
    assert ems_transport == []


def test_registration_rejects_versioned_private_dependency_before_writing_to_ems(tmp_path, ems_transport, monkeypatch):
    root = {**_DEFINITION, "dependencies": ["encoder@2"]}
    encoder = {"algorithm_name": "encoder", "algorithm_version": "2"}
    s3 = S3()
    s3.objects["ranker-1.0.0.jar"] = _jar(root, encoder)
    monkeypatch.setattr("boto3.client", lambda service, **_: s3)
    path = tmp_path / "algorithm.json"
    path.write_text(json.dumps(_ALGORITHM_SPEC))

    with pytest.raises(
        MalformedAlgorithmException, match="Private dependency encoder must not declare an algorithm version"
    ):
        ExperimentCommand().execute(
            _parse(["algorithm", "create", "--spec-file", str(path), "--reason", "Register artifact"])
        )
    assert ems_transport == []


def test_registration_rejects_duplicate_definitions_in_the_jar(tmp_path):
    path = tmp_path / "ranker.jar"
    with pytest.warns(UserWarning, match="Duplicate name"):
        path.write_bytes(_jar(_DEFINITION, _DEFINITION))
    with pytest.raises(MalformedAlgorithmException, match="appears more than once"):
        jar_definitions(str(path), algorithm_name="ranker", algorithm_version="1.0.0")


def test_registration_records_only_the_algorithm_and_its_private_dependencies(tmp_path):
    root = {
        **_DEFINITION,
        "dependencies": {
            "encoder": {"algorithm_parameters": {"dim": 8}},
            "state@1.0.0": {"scope": "shared"},
            "search": {"scope": "slot"},
        },
    }
    encoder = {"algorithm_name": "encoder", "algorithm_version": "1.0.0", "dependencies": ["vocabulary"]}
    vocabulary = {"algorithm_name": "vocabulary", "algorithm_version": "1.0.0"}
    unrelated = [{"algorithm_name": name, "dependencies": ["invalid@2"]} for name in ("state", "sibling")]
    path = tmp_path / "ranker.jar"
    path.write_bytes(_jar(root, encoder, vocabulary, *unrelated))
    assert jar_definitions(str(path), algorithm_name="ranker", algorithm_version="1.0.0") == {
        "ranker": root,
        "encoder": encoder,
        "vocabulary": vocabulary,
    }
    path.write_bytes(_jar(root, encoder))
    with pytest.raises(ValueError, match="does not define vocabulary"):
        jar_definitions(str(path), algorithm_name="ranker", algorithm_version="1.0.0")


@pytest.mark.parametrize("dry_run", [True, False])
@pytest.mark.parametrize("stored", ["missing", "unpruned"])
def test_backfill_records_v12_definitions_that_are_missing_or_differ(
    stored, dry_run, monkeypatch, ems_transport, capsys
):
    v12 = {**_DEFINITION, "algorithm_version": "2.0.0"}
    sibling = {"algorithm_name": "sibling", "algorithm_version": "1.0.0", "hotvect_version": "12.9.0"}
    invalid = {**_DEFINITION, "algorithm_name": "invalid", "dependencies": ["encoder"]}
    encoder = {"algorithm_name": "encoder", "algorithm_version": "1", "hyperparameter_version": "offline"}
    legacy = {"algorithm_name": "legacy", "algorithm_version": "1.0.0", "hotvect_version": "11.7.0"}
    s3 = S3()
    s3.objects.update(
        {
            "ranker-1.0.0.jar": _jar(_DEFINITION, sibling),
            "ranker-2.0.0.jar": _jar(v12, sibling),
            "invalid-1.0.0.jar": _jar(invalid, encoder),
            "legacy-1.0.0.jar": _jar(legacy),
        }
    )
    monkeypatch.setattr("boto3.client", lambda service, **_: s3)
    recorded = {
        ("ranker", "1.0.0"): {"ranker": _DEFINITION},
        ("ranker", "2.0.0"): {"ranker": v12, "sibling": sibling} if stored == "unpruned" else None,
    }
    records = [("invalid", "1.0.0"), ("ranker", "1.0.0"), ("ranker", "2.0.0"), ("legacy", "1.0.0"), ("gone", "1.0.0")]
    transport = requests.request

    def request(**kwargs):
        target = urlsplit(kwargs["url"]).path
        if kwargs["method"] == "GET" and target == "/algorithms":
            algorithms = [
                {
                    **_ALGORITHM,
                    "algorithm_name": name,
                    "algorithm_version": version,
                    "absolute_s3_jar_path": f"s3://artifacts/{name}-{version}.jar",
                    "latest_algorithm_parameter": None,
                }
                for name, version in records
            ]
            return _response(200, {"algorithms": algorithms})
        if kwargs["method"] == "GET" and target.endswith("/definitions"):
            name, version = target.split("/")[2:4]
            return _response(200, {"definitions": recorded.get((name, version))})
        return transport(**kwargs)

    monkeypatch.setattr("hotvect.experiment_management.client.requests.request", request)
    argv = ["algorithm", "backfill-definitions", "--reason", "Record v12 definitions"]
    assert ExperimentCommand().execute(_parse(argv + ["--dry-run"] * dry_run)) == 1

    output = json.loads(capsys.readouterr().out)
    assert [entry["algorithm"] for entry in output["v12"]] == ["ranker@2.0.0"]
    assert output["legacy"] == ["legacy@1.0.0"]
    assert [entry["algorithm"] for entry in output["unreadable"]] == ["invalid@1.0.0", "gone@1.0.0"]
    assert "encoder-algorithm-definition.json" in output["unreadable"][0]["error"]
    assert "offline-only hyperparameter_version" in output["unreadable"][0]["error"]
    writes = [call for call in ems_transport if call["method"] != "GET"]
    if dry_run:
        assert writes == []
        return
    operation, approval = writes
    assert operation["method"] == "PUT"
    assert operation["url"] == "https://ems.example.test/algorithms/ranker/2.0.0/definitions"
    assert json.loads(operation["data"]) == {"definitions": {"ranker": v12}}
    assert approval["url"] == "https://ems.example.test/approval-requests"
    assert output["v12"][0]["status"] == "approval_requested"
