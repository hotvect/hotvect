import copy
import io
import json
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import botocore.session
import pytest
from botocore.exceptions import ClientError
from botocore.validate import validate_parameters
from requests import HTTPError, Response

from hotvect.experiment_management import Algorithm, AlgorithmParameterCreate, ExperimentManagementClient
from hotvect.input_revisions import Generation, InputWindow, SourcePartition
from hotvect.offline.source_manifest import OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER
from hotvect.parameter_store import ArtifactBinding, ParameterRequirement
from hotvect.schedule.aws import EmsOutputRegistrar, SageMakerJobIntegration
from hotvect.schedule.requests import training_execution_profile
from hotvect.test.unit.test_training_coordinator import NOW, preparation

PARENT = "parent@1.0.0"
CHILD = PARENT + "/child"
IMAGE = "123456789012.dkr.ecr.eu-central-1.amazonaws.com/hotvect@sha256:" + "a" * 64


def generation(tables, training_cutoff_time=NOW):
    """Frozen daily windows by input name; each input is its own committed source under s3://test/tables/."""
    windows = {}
    for name, days in tables.items():
        root = f"s3://test/tables/{name}/"
        labels = [datetime(2000, 9, day, tzinfo=timezone.utc) for day in days]
        partitions = tuple(SourcePartition(name, label, f"{root}dt={label:%Y-%m-%d}/") for label in labels)
        windows[name] = InputWindow(labels[0], labels[-1] + timedelta(days=1), partitions, name, root)
    return Generation(training_cutoff_time, "snapshot", windows)


class S3:
    def __init__(self):
        self.objects = {}
        self.denied = False

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch, ContentType):
        assert IfNoneMatch == "*"
        assert ContentType == "application/json"
        if self.denied:
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "PutObject")
        if (Bucket, Key) in self.objects:
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Bucket, Key] = Body

    def get_object(self, *, Bucket, Key):
        if (Bucket, Key) not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": io.BytesIO(self.objects[Bucket, Key])}

    def list_objects_v2(self, *, Bucket, Prefix, MaxKeys):
        return {
            "Contents": [{"Key": key} for bucket, key in self.objects if bucket == Bucket and key.startswith(Prefix)][
                :MaxKeys
            ]
        }


@pytest.fixture
def integration():
    prepared = preparation(child_target=False)
    profile = {
        "job_definition": {
            "RoleArn": "arn:aws:iam::123456789012:role/training",
            "AlgorithmSpecification": {"TrainingImage": IMAGE, "TrainingInputMode": "FastFile"},
            "ResourceConfig": {
                "InstanceType": "ml.m5.4xlarge",
                "InstanceCount": 1,
                "VolumeSizeInGB": 100,
            },
            "StoppingCondition": {"MaxRuntimeInSeconds": 3600},
        },
    }
    for node in prepared.nodes.values():
        node.provider = "s3://test/jars/algorithm.jar"
        node.profile = copy.deepcopy(profile)
    prepared.nodes[PARENT].generation = generation({"parent-data": [15]})
    prepared.nodes[CHILD].generation = generation({"child-data": [13, 14], "child-test": [15]})
    s3 = S3()
    adapter = SageMakerJobIntegration(
        "s3://test/training-jobs",
        s3,
        None,
    )
    return adapter, prepared, s3


def job(prepared):
    [(plan, _)] = prepared.ready_jobs(ready_inputs=set(prepared.nodes), running=set(), attempt_id="one")
    return plan


def channels(config):
    return [(item["ChannelName"], item["DataSource"]["S3DataSource"]["S3Uri"]) for item in config["InputDataConfig"]]


@pytest.mark.parametrize("outcome", ["primary", "fallback", "exhausted", "timeout", "throttled"])
def test_scheduled_submission_uses_preferences_only_after_quota_rejection(integration, outcome):
    adapter, prepared, _ = integration
    base = copy.deepcopy(prepared.nodes[PARENT].profile["job_definition"])
    del base["ResourceConfig"]["InstanceType"]
    for node in prepared.nodes.values():
        node.profile = training_execution_profile(
            SimpleNamespace(algorithm_name="parent", algorithm_version="1.0.0", algorithm_training_image_name=IMAGE),
            {
                "sagemaker_training_job_definition": {
                    "HotvectSubmissionOptions": {"PreferredInstanceTypes": ["ml.g6.2xlarge", "ml.g7.2xlarge"]},
                }
            },
            schedule_job_definition=base,
            job_override={},
        )
    config = adapter.prepare(job(prepared), prepared, "hotvect-attempt")
    original = copy.deepcopy(config)
    requests, errors = [], []
    shape = (
        botocore.session.get_session().get_service_model("sagemaker").operation_model("CreateTrainingJob").input_shape
    )

    def create(**request):
        validate_parameters(request, shape)
        assert "HotvectSubmissionOptions" not in request
        requests.append(copy.deepcopy(request))
        if outcome == "timeout":
            raise TimeoutError("Response lost")
        if outcome == "throttled":
            raise ClientError({"Error": {"Code": "ThrottlingException"}}, "CreateTrainingJob")
        if outcome == "exhausted" or (outcome == "fallback" and len(requests) == 1):
            error = ClientError({"Error": {"Code": "ResourceLimitExceeded"}}, "CreateTrainingJob")
            errors.append(error)
            raise error
        return {"TrainingJobArn": "arn:job/hotvect-attempt"}

    adapter.client = SimpleNamespace(create_training_job=create)
    if outcome in {"primary", "fallback"}:
        adapter.submit("hotvect-attempt", config)
    else:
        with pytest.raises(TimeoutError if outcome == "timeout" else ClientError) as caught:
            adapter.submit("hotvect-attempt", config)
        if outcome == "exhausted":
            assert caught.value is errors[-1]
    expected = ["ml.g6.2xlarge", "ml.g7.2xlarge"] if outcome in {"fallback", "exhausted"} else ["ml.g6.2xlarge"]
    assert [request["ResourceConfig"]["InstanceType"] for request in requests] == expected
    assert {request["TrainingJobName"] for request in requests} == {"hotvect-attempt"}
    assert config == original


def test_sagemaker_dry_run_is_read_only_and_has_child_test_channel(integration):
    adapter, prepared, s3 = integration
    plan = job(prepared)
    before = copy.deepcopy(prepared)
    config = adapter.prepare(plan, prepared, "hotvect-attempt", dry_run=True)
    assert config == adapter.prepare(plan, prepared, "hotvect-attempt", dry_run=True)
    assert prepared == before
    assert s3.objects == {}
    assert config["AlgorithmSpecification"]["TrainingImage"] == IMAGE
    assert "EnableManagedSpotTraining" not in config
    assert config["StoppingCondition"] == {"MaxRuntimeInSeconds": 3600}
    assert channels(config) == [
        ("hv-input-0", "s3://test/tables/child-data/"),
        ("hv-input-1", "s3://test/tables/child-test/dt=2000-09-15/"),
        ("hv-input-2", "s3://test/tables/parent-data/dt=2000-09-15/"),
    ]
    assert set(config["HyperParameters"]) == {
        OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER,
        "schedule_target",
        "produce",
        "parameter_store",
        "data_environment",
        "initial_training",
        "training_root",
        "s3_uri_result_file",
        "s3_uri_metadata",
        "s3_uri_python_log_file",
    }
    model = botocore.session.get_session().get_service_model("sagemaker")
    validate_parameters(config, model.operation_model("CreateTrainingJob").input_shape)


def test_consumed_child_adds_no_training_or_test_channel(integration):
    adapter, prepared, _ = integration
    prepared.completed("c", binding("child"))
    plan = job(prepared)
    config = adapter.prepare(plan, prepared, "hotvect-attempt")
    assert set(plan.produce) == {PARENT}
    assert channels(config) == [("hv-input-0", "s3://test/tables/parent-data/dt=2000-09-15/")]


@pytest.mark.parametrize("data_channels, extra_channels", [(19, 0), (18, 1)])
def test_parameter_store_channel_follows_data_and_custom_channels(integration, data_channels, extra_channels):
    adapter, prepared, s3 = integration
    if extra_channels:
        for node in prepared.nodes.values():
            node.profile["job_definition"]["InputDataConfig"] = adapter.input_channels({"lookup": "s3://test/lookup/"})
    prepared.nodes[PARENT].generation = generation({f"data-{number}": [15] for number in range(data_channels)})
    prepared.nodes[CHILD].generation = generation({})
    plan = job(prepared)
    prefix = plan.parameter_store.rstrip("/") + "/"
    bucket, key = prefix.removeprefix("s3://").split("/", 1)
    s3.objects[bucket, key + "unrelated/1.0.0/parameter/parameter-snapshot.zip"] = b"parameter"
    config = adapter.prepare(plan, prepared, "hotvect-attempt")
    assert len(config["InputDataConfig"]) == 20
    channel = config["InputDataConfig"][-1]
    assert channel["ChannelName"] == "hotvect-parameters"
    assert channel["DataSource"]["S3DataSource"]["S3Uri"] == prefix
    assert config["HyperParameters"]["parameter_store"] == plan.parameter_store
    assert not any("inputs/" in key for _, key in s3.objects)


def test_no_direct_inputs_omits_optional_sagemaker_channels(integration):
    adapter, prepared, _ = integration
    for node in prepared.nodes.values():
        node.generation = generation({})
    config = adapter.prepare(job(prepared), prepared, "hotvect-attempt")
    assert "InputDataConfig" not in config
    model = botocore.session.get_session().get_service_model("sagemaker")
    validate_parameters(config, model.operation_model("CreateTrainingJob").input_shape)


@pytest.mark.parametrize("instance_type", ["ml.m5.4xlarge", "ml.g7.2xlarge"])
@pytest.mark.parametrize("spot", [None, False, True])
def test_spot_selection_comes_from_configuration(integration, instance_type, spot):
    adapter, prepared, _ = integration
    for node in prepared.nodes.values():
        definition = node.profile["job_definition"]
        definition["ResourceConfig"]["InstanceType"] = instance_type
        if spot is not None:
            definition["EnableManagedSpotTraining"] = spot
    config = adapter.prepare(job(prepared), prepared, "hotvect-attempt")
    if spot is None:
        assert "EnableManagedSpotTraining" not in config
    else:
        assert config["EnableManagedSpotTraining"] is spot
    assert config["StoppingCondition"] == {
        "MaxRuntimeInSeconds": 3600,
        **({"MaxWaitTimeInSeconds": 7200} if spot else {}),
    }


def test_supported_nested_sagemaker_settings_survive_assembly(integration):
    adapter, prepared, _ = integration
    for node in prepared.nodes.values():
        job_definition = node.profile["job_definition"]
        job_definition["Environment"] = {"FEATURE_FLAG": "enabled"}
        job_definition["ResourceConfig"]["VolumeKmsKeyId"] = "volume-key"
        job_definition["OutputDataConfig"] = {"KmsKeyId": "output-key"}
        job_definition["AlgorithmSpecification"]["MetricDefinitions"] = [{"Name": "loss", "Regex": "loss=(.*)"}]
        job_definition["StoppingCondition"]["MaxWaitTimeInSeconds"] = 10800
    config = adapter.prepare(job(prepared), prepared, "hotvect-attempt")
    assert config["Environment"]["FEATURE_FLAG"] == "enabled"
    assert config["ResourceConfig"]["VolumeKmsKeyId"] == "volume-key"
    assert config["OutputDataConfig"]["KmsKeyId"] == "output-key"
    assert config["AlgorithmSpecification"]["MetricDefinitions"] == [{"Name": "loss", "Regex": "loss=(.*)"}]
    assert config["StoppingCondition"]["MaxWaitTimeInSeconds"] == 10800


@pytest.mark.parametrize("spot", [False, True])
def test_shared_config_overrides_algorithm_settings_with_hotvect_attempt_values(integration, spot):
    adapter, prepared, _ = integration
    base = copy.deepcopy(prepared.nodes[PARENT].profile["job_definition"])
    base.update(
        EnableManagedSpotTraining=spot,
        HyperParameters={"custom": "schedule", "inherited": "value"},
        Environment={"INHERITED": "value"},
        InputDataConfig=adapter.input_channels({"schedule-lookup": "s3://test/old-lookup/"}),
    )
    override = {
        "RoleArn": "arn:aws:iam::123456789012:role/algorithm-training",
        "EnableManagedSpotTraining": not spot,
        "ResourceConfig": {"InstanceType": "ml.g7.2xlarge"},
        "StoppingCondition": {"MaxWaitTimeInSeconds": 10800},
        "HyperParameters": {"custom": "algorithm"},
        "Environment": {"CUSTOM": "value"},
        "OutputDataConfig": {"S3OutputPath": "s3://test/archives/", "KmsKeyId": "archive-key"},
        "InputDataConfig": adapter.input_channels({"lookup": "s3://test/lookup/"}),
    }
    original = copy.deepcopy((base, override))
    for node in prepared.nodes.values():
        node.profile = training_execution_profile(
            SimpleNamespace(algorithm_name="parent", algorithm_version="1.0.0", algorithm_training_image_name=IMAGE),
            {"sagemaker_training_job_definition": override},
            schedule_job_definition=base,
            job_override={},
        )
    config = adapter.prepare(job(prepared), prepared, "hotvect-attempt")
    assert config["TrainingJobName"] == "hotvect-attempt"
    assert config["RoleArn"] == base["RoleArn"]
    assert config["EnableManagedSpotTraining"] is spot
    assert config["ResourceConfig"] == base["ResourceConfig"]
    assert config["StoppingCondition"] == {"MaxRuntimeInSeconds": 3600, "MaxWaitTimeInSeconds": 10800}
    assert config["HyperParameters"]["custom"] == "schedule"
    assert config["HyperParameters"]["inherited"] == "value"
    assert config["HyperParameters"]["training_root"] == PARENT
    assert config["HyperParameters"]["s3_uri_result_file"] == "s3://test/training-jobs/hotvect-attempt/result.json"
    assert config["AlgorithmSpecification"]["TrainingInputMode"] == "FastFile"
    assert config["Environment"] == {
        "INHERITED": "value",
        "CUSTOM": "value",
        "SAGEMAKER_TAR_INCLUDE_METADATA": "False",
        "SAGEMAKER_TAR_INCLUDE_OUTPUT": "False",
    }
    assert config["OutputDataConfig"] == override["OutputDataConfig"]
    assert dict(channels(config)) == {
        "schedule-lookup": "s3://test/old-lookup/",
        "hv-input-0": "s3://test/tables/child-data/",
        "hv-input-1": "s3://test/tables/child-test/dt=2000-09-15/",
        "hv-input-2": "s3://test/tables/parent-data/dt=2000-09-15/",
    }
    assert (base, override) == original
    model = botocore.session.get_session().get_service_model("sagemaker")
    validate_parameters(config, model.operation_model("CreateTrainingJob").input_shape)


@pytest.mark.parametrize(
    "override,field",
    [
        ({"TrainingJobName": "configured"}, "TrainingJobName"),
        ({"HyperParameters": {"training_root": "wrong"}}, "HyperParameters.training_root"),
        ({"HyperParameters": {"ems_uri": "wrong"}}, "HyperParameters.ems_uri"),
        ({"AlgorithmSpecification": {"TrainingInputMode": "Pipe"}}, "AlgorithmSpecification.TrainingInputMode"),
        ({"Environment": {"SAGEMAKER_TAR_INCLUDE_OUTPUT": "True"}}, "Environment.SAGEMAKER_TAR_INCLUDE_OUTPUT"),
        ({"Tags": [{"Key": "application", "Value": "configured"}]}, "Tags.application"),
    ],
)
def test_algorithm_cannot_replace_hotvect_invocation_fields(override, field):
    with pytest.raises(ValueError, match=field):
        training_execution_profile(
            SimpleNamespace(algorithm_name="parent", algorithm_version="1.0.0", algorithm_training_image_name=IMAGE),
            {"sagemaker_training_job_definition": override},
            schedule_job_definition={"RoleArn": "role"},
            job_override={},
        )


def test_generated_channel_collision_is_rejected_before_staging_source(integration):
    adapter, prepared, s3 = integration
    for node in prepared.nodes.values():
        node.profile["job_definition"]["InputDataConfig"] = adapter.input_channels({"hv-input-0": "s3://wrong/"})
    with pytest.raises(ValueError, match="Cannot override Hotvect-managed input channels: hv-input-0"):
        adapter.prepare(job(prepared), prepared, "hotvect-attempt")
    assert s3.objects == {}


@pytest.mark.parametrize("target", ["parameters", "evaluate"])
def test_native_invocation_contains_choices_not_a_serialized_plan(integration, target):
    adapter, prepared, s3 = integration
    if target == "evaluate":
        prepared.nodes[PARENT].definition["test_data_prefix"] = "parent-test"
    plan = job(prepared)
    parameters = adapter.prepare(plan, prepared, "hotvect-attempt", dry_run=True)["HyperParameters"]
    assert json.loads(parameters["schedule_target"]) == prepared.target_spec()
    assert json.loads(parameters["produce"]) == {path: output.publish for path, output in plan.produce.items()}
    assert parameters["parameter_store"] == plan.parameter_store
    assert parameters["data_environment"] == "production"
    assert json.loads(parameters["initial_training"]) == plan.initial_training
    assert parameters["training_root"] == plan.root
    assert target == plan.target(plan.root)
    for omitted in (
        "_pipeline_s3_uri",
        "execution_plan",
        "definitions",
        "generations",
        "parameter_id",
        "sha256",
        "with_parameter",
    ):
        assert omitted not in json.dumps(parameters)
    assert s3.objects == {}


def test_schedule_explain_requires_no_s3_write_permissions(integration):
    adapter, prepared, s3 = integration
    s3.denied = True
    adapter.prepare(job(prepared), prepared, "hotvect-attempt", dry_run=True)
    assert s3.objects == {}


def test_completed_result_reports_actual_parameter_ids(integration):
    adapter, _, s3 = integration
    outputs = {PARENT: {"parameter_id": "existing-parent", "child_parameter_ids": {"child": "existing-child"}}}
    s3.objects["test", "training-jobs/hotvect-attempt/result.json"] = json.dumps(
        {"published_parameters": outputs}
    ).encode()
    assert adapter.outputs("hotvect-attempt") == outputs


@pytest.mark.parametrize("code,expected", [("NoSuchKey", FileNotFoundError), ("AccessDenied", ClientError)])
def test_completed_result_distinguishes_absence_from_access_failure(integration, monkeypatch, code, expected):
    adapter, _, s3 = integration

    def fail(**_):
        raise ClientError({"Error": {"Code": code}}, "GetObject")

    monkeypatch.setattr(s3, "get_object", fail)
    with pytest.raises(expected):
        adapter.outputs("hotvect-attempt")


def binding(name="parent"):
    return ArtifactBinding(f"parameter-{name}", {})


def parameter_uri(name="parent"):
    return f"s3://test/final/{name}/1.0.0/parameter-{name}/parameter-{name}-snapshot.zip"


def requirement(name, cutoff=datetime(2000, 9, 24, tzinfo=timezone.utc)):
    return ParameterRequirement(
        {"algorithm_name": name, "algorithm_version": "1.0.0"}, date(2000, 9, 24), generation=generation({}, cutoff)
    )


class Ems:
    def __init__(self):
        self.parameters = {}
        self.calls = 0
        self.lose_response = False
        self.status = 200
        self.lookup_status = None

    def get_algorithm(self, name, version):
        if self.status != 200:
            response = Response()
            response.status_code = self.status
            raise HTTPError(response=response)
        return Algorithm(
            algorithm_name=name,
            algorithm_version=version,
            absolute_s3_jar_path="s3://test/jars/algorithm.jar",
            algorithm_training_image_name=IMAGE,
            parameter_mode="REQUIRED",
        )

    def get_algorithm_parameter(self, parameter_id):
        if self.lookup_status is not None or parameter_id not in self.parameters:
            response = Response()
            response.status_code = self.lookup_status or 404
            raise HTTPError(response=response)
        return self.parameters[parameter_id]

    def create_algorithm_parameter(self, parameter):
        self.calls += 1
        existing = self.parameters.get(parameter.algorithm_parameter_id)
        if existing is not None and existing != parameter:
            response = Response()
            response.status_code = 409
            raise HTTPError(response=response)
        self.parameters[parameter.algorithm_parameter_id] = parameter
        if self.lose_response:
            self.lose_response = False
            raise ConnectionError("EMS response lost")


def test_ems_registers_child_without_parent_or_sagemaker_status():
    client = Ems()
    register = EmsOutputRegistrar(client)
    definition = requirement("child")
    register(definition, binding("child"), parameter_uri("child"))
    register(definition, binding("child"), parameter_uri("child"))
    assert client.calls == 1
    parameter = client.parameters["parameter-child"]
    assert isinstance(parameter, AlgorithmParameterCreate)
    assert parameter.algorithm.algorithm_name == "child"
    assert parameter.training_cutoff_time == datetime(2000, 9, 24, tzinfo=timezone.utc)


def test_registration_dry_run_validates_live_ems_record_without_writing(monkeypatch):
    client = Ems()
    register = EmsOutputRegistrar(client)
    register(requirement("child"), binding("child"), parameter_uri("child"), dry_run=True)
    assert client.calls == 0
    assert client.parameters == {}
    client.status = 403
    with pytest.raises(HTTPError):
        register(requirement("child"), binding("child"), parameter_uri("child"), dry_run=True)
    client.status = 200
    algorithm = client.get_algorithm("child", "1.0.0").model_copy(update={"parameter_mode": "NONE"})
    monkeypatch.setattr(client, "get_algorithm", lambda *_: algorithm)
    for dry_run in (True, False):
        with pytest.raises(ValueError, match="parameterless"):
            register(requirement("child"), binding("child"), parameter_uri("child"), dry_run=dry_run)
    assert client.calls == 0


def test_ems_lost_response_recovers_exact_registration():
    client = Ems()
    client.lose_response = True
    register = EmsOutputRegistrar(client)
    definition = requirement("parent")
    with pytest.raises(ConnectionError, match="response lost"):
        register(definition, binding(), parameter_uri())
    register(definition, binding(), parameter_uri())
    assert client.calls == 1
    client.parameters["parameter-parent"].absolute_s3_path = "s3://test/wrong.zip"
    with pytest.raises(ValueError, match="already identifies a different artifact"):
        register(definition, binding(), parameter_uri())
    assert client.calls == 1


@pytest.mark.parametrize(
    "field,value",
    [
        ("algorithm_parameter_id", "another-id"),
        ("algorithm", {"algorithm_name": "parent", "algorithm_version": "2.0.0"}),
        ("algorithm", {"algorithm_name": "child", "algorithm_version": "1.0.0"}),
        ("training_cutoff_time", datetime(2000, 9, 23, tzinfo=timezone.utc)),
        ("artifact_type", "patch"),
        ("base_training_cutoff_time", datetime(2000, 9, 23, tzinfo=timezone.utc)),
    ],
)
def test_existing_registration_must_match_immutable_fields(field, value):
    client = Ems()
    register = EmsOutputRegistrar(client)
    register(requirement("parent"), binding(), parameter_uri())
    saved = client.parameters["parameter-parent"]
    client.parameters["parameter-parent"] = AlgorithmParameterCreate.model_validate(saved.model_dump() | {field: value})
    with pytest.raises(ValueError, match="already identifies a different artifact"):
        register(requirement("parent"), binding(), parameter_uri())
    assert client.calls == 1


@pytest.mark.parametrize("status", [403, 500])
def test_parameter_lookup_failure_does_not_become_registration(status):
    client = Ems()
    client.lookup_status = status
    with pytest.raises(HTTPError) as error:
        EmsOutputRegistrar(client)(requirement("parent"), binding(), parameter_uri())
    assert error.value.response.status_code == status
    assert client.calls == 0


def test_ems_access_failure_does_not_become_registration():
    client = Ems()
    client.status = 403
    with pytest.raises(HTTPError):
        EmsOutputRegistrar(client)(requirement("parent"), binding(), parameter_uri())
    assert client.calls == 0


@pytest.mark.parametrize("lost_response", [False, True])
def test_registration_through_real_ems_client_wire_contract(monkeypatch, lost_response):
    """Exercise generated endpoint/JSON models without contacting an EMS service."""
    algorithm = Ems().get_algorithm("child", "1.0.0")
    saved, calls = {}, []
    serialize = json.dumps

    def request(*, method, url, params, json, auth, timeout):
        calls.append((method, url))
        assert url.startswith("https://ems.invalid/")
        assert timeout == (5.0, 15.0)
        response = Response()
        response.status_code = 200
        if (method, url) == ("GET", "https://ems.invalid/algorithms/child/1.0.0"):
            payload = algorithm.model_dump(by_alias=True, exclude_none=True)
            payload["latest_algorithm_parameter"] = (
                {
                    "algorithm_parameter_id": "parameter-child",
                    "absolute_s3_algorithm_parameter_path": parameter_uri("child"),
                }
                if saved
                else None
            )
        elif (method, url) == ("GET", "https://ems.invalid/algorithm-parameters/parameter-child"):
            if saved:
                payload = {**saved["parameter-child"], "algorithm": algorithm.model_dump(mode="json")}
            else:
                response.status_code = 404
                payload = {}
        elif (method, url) == ("POST", "https://ems.invalid/algorithm-parameters"):
            parameter = AlgorithmParameterCreate.model_validate(json)
            assert parameter.algorithm.model_dump() == algorithm.model_dump(
                include={"algorithm_name", "algorithm_version"}
            )
            assert parameter.absolute_s3_path == parameter_uri("child")
            assert parameter.training_cutoff_time == datetime(2000, 9, 24, tzinfo=timezone.utc)
            previous = saved.get(parameter.algorithm_parameter_id)
            if previous is not None:
                assert previous == json
            saved[parameter.algorithm_parameter_id] = json
            if lost_response and previous is None:
                raise ConnectionError("Response lost after server accepted registration")
            payload = {
                **json,
                "algorithm": algorithm.model_dump(mode="json"),
                "evaluation_results": "{}",
                "created_at": "2000-09-24T00:05:00Z",
            }
        else:
            pytest.fail(f"Unexpected EMS operation: {method} {url}")
        response._content = serialize(payload).encode()
        return response

    monkeypatch.setattr("hotvect.experiment_management.client.requests.request", request)
    client = ExperimentManagementClient(base_url="https://ems.invalid", auth=SimpleNamespace())
    registrar = EmsOutputRegistrar(client)
    definition = requirement("child")
    if lost_response:
        with pytest.raises(ConnectionError):
            registrar(definition, binding("child"), parameter_uri("child"))
    else:
        registrar(definition, binding("child"), parameter_uri("child"))
    registrar(definition, binding("child"), parameter_uri("child"))
    assert sum(method == "POST" for method, _ in calls) == 1


def test_registration_uses_exact_generation_cutoff_not_tick_day():
    client = Ems()
    cutoff = datetime(2000, 9, 23, 10, 5, tzinfo=timezone.utc)
    EmsOutputRegistrar(client)(requirement("child", cutoff), binding("child"), parameter_uri("child"))
    assert client.parameters["parameter-child"].training_cutoff_time == cutoff


def test_schedule_stages_one_immutable_source_and_reuses_existing_s3_jars(integration):
    adapter, prepared, s3 = integration
    plan = job(prepared)
    config = adapter.prepare(plan, prepared, "hotvect-attempt")
    assert config == adapter.prepare(plan, prepared, "hotvect-attempt")
    assert "s3_uri_algorithm_jar" not in config["HyperParameters"]
    uri = config["HyperParameters"][OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER]
    manifest = json.loads(s3.objects["test", uri.split("/", 3)[3]])
    assert len(s3.objects) == 1
    assert manifest["schema_version"] == 1
    assert manifest["source"]["algorithm_jar_s3_uri"] == "s3://test/jars/algorithm.jar"
    assert manifest["source"]["algorithm_definition"] == prepared.nodes[PARENT].definition
    prepared.nodes[PARENT].provider = "s3://test/jars/changed.jar"
    with pytest.raises(ValueError, match="different algorithm source"):
        adapter.prepare(plan, prepared, "hotvect-attempt")


def test_schedule_fails_before_submission_when_source_staging_is_denied(integration):
    adapter, prepared, s3 = integration
    s3.denied = True
    with pytest.raises(ClientError, match="AccessDenied"):
        adapter.prepare(job(prepared), prepared, "hotvect-attempt")
    assert s3.objects == {}


def test_schedule_freezes_projects_once_per_attempt(integration, tmp_path):
    from pathlib import Path

    adapter, prepared, s3 = integration
    project = tmp_path / "trainer"
    project.mkdir()
    script = project / "train.py"
    script.write_text("version = 1")
    prepared.nodes[CHILD].definition["training"] = {"command": "train", "project": str(project)}
    s3.upload_file = lambda *, Filename, Bucket, Key: s3.objects.update({(Bucket, Key): Path(Filename).read_bytes()})
    plan = job(prepared)
    config = adapter.prepare(plan, prepared, "project-attempt")
    uri = config["HyperParameters"][OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER]
    manifest = json.loads(s3.objects["test", uri.split("/", 3)[3]])
    frozen = manifest["python_project_sources"][str(project)]
    assert frozen.startswith("s3://") and "#" not in frozen
    script.write_text("version = 2")
    assert config == adapter.prepare(plan, prepared, "project-attempt")
    assert json.loads(s3.objects["test", uri.split("/", 3)[3]]) == manifest
    assert prepared.nodes[CHILD].definition["training"]["project"] == str(project)
