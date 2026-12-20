from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace

import pytest
import requests
from pydantic import ValidationError

from hotvect.experiment_management import (
    AlgorithmCreate,
    AlgorithmParameter,
    AlgorithmParameterCreate,
    AlgorithmReference,
    ExperimentManagementClient,
)


@pytest.mark.parametrize("post_status", [201, 409, 500])
def test_create_algorithm_uses_empty_created_response_then_reads_record(monkeypatch, post_status):
    algorithm = AlgorithmCreate(
        algorithm_name="ranker",
        algorithm_version="2.3.0",
        absolute_s3_jar_path="s3://test/ranker-2.3.0.jar",
        algorithm_training_image_name="ranker:2.3.0",
        parameter_mode="REQUIRED",
    )
    payload = algorithm.model_dump(mode="json", by_alias=True, exclude_none=True)
    calls = []

    def request(**kwargs):
        calls.append(kwargs)
        response = requests.Response()
        if kwargs["method"] == "POST":
            assert kwargs["url"] == "http://localhost:8080/algorithms"
            assert kwargs["json"] == payload
            response.status_code = post_status
            response._content = b""
            response.headers["Location"] = "http://localhost:8080/algorithms/ranker/2.3.0"
        else:
            assert kwargs["url"] == "http://localhost:8080/algorithms/ranker/2.3.0"
            response.status_code = 200
            response._content = json.dumps({**payload, "state": "NEW", "latest_algorithm_parameter": None}).encode()
        return response

    monkeypatch.setattr("hotvect.experiment_management.client.requests.request", request)
    client = ExperimentManagementClient(base_url="http://localhost:8080", auth=SimpleNamespace())
    if post_status != 201:
        with pytest.raises(requests.HTTPError):
            client.create_algorithm(algorithm)
        assert [call["method"] for call in calls] == ["POST"]
    else:
        saved = client.create_algorithm(algorithm)
        assert saved.state == "NEW"
        assert saved.model_dump(include=set(AlgorithmCreate.model_fields)) == algorithm.model_dump(
            exclude={"definitions"}
        )
        assert [call["method"] for call in calls] == ["POST", "GET"]


@pytest.mark.parametrize("definitions", [None, {"ranker": {"algorithm_name": "ranker", "hotvect_version": "12.9.0"}}])
def test_client_reads_recorded_algorithm_definitions(monkeypatch, definitions):
    def request(**kwargs):
        assert (kwargs["method"], kwargs["url"]) == ("GET", "http://localhost:8080/algorithms/ranker/2.3.0/definitions")
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({"definitions": definitions}).encode()
        return response

    monkeypatch.setattr("hotvect.experiment_management.client.requests.request", request)
    client = ExperimentManagementClient(base_url="http://localhost:8080", auth=SimpleNamespace())
    assert client.get_algorithm_definitions("ranker", "2.3.0") == definitions


@pytest.mark.parametrize("training_cutoff_time", [None, "2000-09-24T10:00:00Z"])
def test_client_posts_parameter_and_accepts_additive_ems_response_fields(monkeypatch, training_cutoff_time):
    recorded = {}

    def fake_request(*, method, url, params=None, json=None, auth=None, timeout=None):
        recorded.update(method=method, url=url, params=params, json=json, auth=auth, timeout=timeout)
        return SimpleNamespace(
            status_code=200,
            text="payload",
            json=lambda: json
            | {
                "evaluation_results": "{}",
                "created_at": "2000-09-24T10:05:00Z",
                "training_cutoff_time": training_cutoff_time,
                "artifact_type": "snapshot",
                "future_parameter_field": {"value": 1},
                "algorithm": json["algorithm"]
                | {
                    "future_algorithm_field": True,
                    "absolute_s3_jar_path": "s3://bucket/algo.jar",
                    "algorithm_training_image_name": "algo:1.2.3",
                    "parameter_mode": "REQUIRED",
                },
            },
            raise_for_status=lambda: None,
        )

    monkeypatch.setattr("hotvect.experiment_management.client.requests.request", fake_request)

    auth = SimpleNamespace()
    client = ExperimentManagementClient(base_url="http://localhost:8080/", auth=auth)
    parameter = AlgorithmParameterCreate(
        algorithm_parameter_id="p1",
        algorithm=AlgorithmReference(algorithm_name="algo", algorithm_version="1.2.3"),
        training_cutoff_time="2000-09-24T10:00:00Z",
        absolute_s3_path="s3://bucket/key",
    )

    created = client.create_algorithm_parameter(parameter)
    assert created.algorithm_parameter_id == parameter.algorithm_parameter_id
    assert created.algorithm.algorithm_name == parameter.algorithm.algorithm_name
    assert created.algorithm.algorithm_version == parameter.algorithm.algorithm_version
    assert created.absolute_s3_path == parameter.absolute_s3_path
    assert created.training_cutoff_time == (
        datetime.fromisoformat(training_cutoff_time) if training_cutoff_time is not None else None
    )
    assert "future_parameter_field" not in created.model_dump()
    assert recorded == {
        "method": "POST",
        "url": "http://localhost:8080/algorithm-parameters",
        "params": None,
        "json": parameter.model_dump(mode="json", by_alias=True, exclude_none=True),
        "auth": auth,
        "timeout": (5.0, 15.0),
    }


@pytest.mark.parametrize("training_cutoff_time", [None, "2000-09-24T10:00:00Z"])
def test_client_reads_parameters_with_additive_ems_response_fields(monkeypatch, training_cutoff_time):
    payload = {
        "algorithm_parameter_id": "p1",
        "algorithm": {
            "algorithm_name": "algo",
            "algorithm_version": "1.2.3",
            "absolute_s3_jar_path": "s3://bucket/algo.jar",
            "algorithm_training_image_name": "algo:1.2.3",
            "parameter_mode": "REQUIRED",
            "future_algorithm_field": True,
        },
        "absolute_s3_path": "s3://bucket/p1.zip",
        "training_cutoff_time": training_cutoff_time,
        "artifact_type": "snapshot",
        "future_parameter_field": {"value": 1},
    }

    def fake_request(**kwargs):
        assert kwargs["method"] == "GET"
        return SimpleNamespace(
            status_code=200,
            text="payload",
            json=lambda: (
                {"algorithm_parameters": [payload]}
                if kwargs["url"].endswith("/algorithm-parameters")
                else payload | {"parameter_revisions": []}
            ),
            raise_for_status=lambda: None,
        )

    monkeypatch.setattr("hotvect.experiment_management.client.requests.request", fake_request)
    client = ExperimentManagementClient(base_url="http://localhost:8080", auth=SimpleNamespace())

    if training_cutoff_time is None:
        with pytest.raises(ValidationError, match="training_cutoff_time"):
            client.get_latest_algorithm_parameter("algo", "1.2.3")
        with pytest.raises(ValidationError, match="training_cutoff_time"):
            client.get_algorithm_parameters()
        return
    parameter = client.get_latest_algorithm_parameter("algo", "1.2.3")

    assert isinstance(parameter, AlgorithmParameter)
    assert parameter.algorithm_parameter_id == "p1"
    assert parameter.algorithm.algorithm_name == "algo"
    [listed] = client.get_algorithm_parameters()
    assert listed.model_dump() == parameter.model_dump(exclude={"parameter_revisions"})
    assert parameter.parameter_revisions == []
    assert parameter.training_cutoff_time == datetime.fromisoformat(training_cutoff_time)
    assert "future_parameter_field" not in parameter.model_dump()
    assert "future_algorithm_field" not in parameter.algorithm.model_dump()

    payload["absolute_s3_path"] = {"invalid": "type"}
    with pytest.raises(ValidationError, match="absolute_s3_path"):
        client.get_latest_algorithm_parameter("algo", "1.2.3")
    del payload["absolute_s3_path"]
    with pytest.raises(ValidationError, match="absolute_s3_path"):
        client.get_latest_algorithm_parameter("algo", "1.2.3")


def test_client_propagates_http_errors(monkeypatch):
    def fake_request(*, method, url, params=None, json=None, auth=None, timeout=None):
        error = requests.HTTPError("404 Client Error")
        return SimpleNamespace(
            status_code=404,
            text="",
            json=lambda: None,
            raise_for_status=lambda: (_ for _ in ()).throw(error),
        )

    monkeypatch.setattr("hotvect.experiment_management.client.requests.request", fake_request)

    client = ExperimentManagementClient(base_url="http://localhost:8080", auth=SimpleNamespace())

    try:
        client.get_algorithm("a", "b")
    except requests.HTTPError as error:
        assert "404" in str(error)
    else:
        raise AssertionError("expected HTTPError")


def test_client_accepts_no_content_for_parameterless_latest_parameter(monkeypatch):
    def fake_request(**kwargs):
        assert kwargs["method"] == "GET"
        assert kwargs["url"] == "https://ems.example/algorithms/policy/v1/latest-algorithm-parameter"
        response = requests.Response()
        response.status_code = 204
        response._content = b""
        return response

    monkeypatch.setattr("hotvect.experiment_management.client.requests.request", fake_request)
    client = ExperimentManagementClient(base_url="https://ems.example", auth=SimpleNamespace())

    assert client.get_latest_algorithm_parameter("policy", "v1") is None


def test_client_unwraps_algorithms_with_active_variants(monkeypatch):
    def fake_request(*, method, url, params=None, json=None, auth=None, timeout=None):
        assert method == "GET"
        assert url == "http://localhost:8080/algorithms/with-active-variants"
        return SimpleNamespace(
            status_code=200,
            text="payload",
            json=lambda: {
                "algorithms": [
                    {
                        "algorithmName": "ranking",
                        "algorithmVersion": "4.2.0",
                        "variants": [{"variantId": 17, "slotName": "example-slot"}],
                    }
                ]
            },
            raise_for_status=lambda: None,
        )

    monkeypatch.setattr("hotvect.experiment_management.client.requests.request", fake_request)
    client = ExperimentManagementClient(base_url="http://localhost:8080", auth=SimpleNamespace())

    algorithms = client.get_algorithms_with_active_variants()

    assert [(algorithm.algorithm_name, algorithm.algorithm_version) for algorithm in algorithms] == [
        ("ranking", "4.2.0")
    ]


@pytest.mark.parametrize(
    "method,args,key",
    [
        ("get_algorithms", (), "algorithms"),
        ("get_active_algorithms", (), "algorithms"),
        ("get_algorithm_parameters", (), "algorithm_parameters"),
        ("get_algorithm_parameters_by_algorithm", ("ranker", "1"), "algorithm_parameters"),
        ("get_algorithm_state_logs", (), "algorithm_state_logs"),
        ("get_shards", ("search",), "shards"),
        ("get_shard_logs", ("search",), "shard_logs"),
        ("get_slot_salts", ("search",), "slot_salts"),
        ("get_variants", ("search",), "variants"),
        ("get_active_variants", ("search",), "variants"),
        ("get_variant_algorithm_logs", ("search",), "variant_algorithm_logs"),
        ("get_experiment_ramp_up_logs", ("search",), "experiment_ramp_up_log"),
    ],
)
def test_collection_methods_unwrap_server_response_objects(monkeypatch, method, args, key):
    def request(**kwargs):
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps({key: []}).encode()
        return response

    monkeypatch.setattr("hotvect.experiment_management.client.requests.request", request)
    client = ExperimentManagementClient(base_url="https://ems.invalid", auth=SimpleNamespace())
    assert getattr(client, method)(*args) == []
