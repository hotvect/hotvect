import hashlib
import io
import json
import zipfile
from datetime import datetime, timezone
from functools import partial

import pytest
from botocore.exceptions import ClientError

from hotvect.experiment_management import Algorithm
from hotvect.experiment_management.algorithm_definitions import bundled_definitions
from hotvect.parameter_store import ParameterStore, same_requirement
from hotvect.schedule.admission import freeze_preparation, validate_target
from hotvect.schedule.requests import training_execution_profile
from hotvect.test.unit.test_training_coordinator import NOW
from hotvect.training.sources import CommittedInputs

IMAGE = "123456789012.dkr.ecr.eu-central-1.amazonaws.com/hotvect@sha256:" + "a" * 64
TAG_IMAGE = "123456789012.dkr.ecr.eu-central-1.amazonaws.com/hotvect:1.0.0"


@pytest.mark.parametrize(
    "algorithm_choice,schedule_choice,override_choice,expected",
    [
        (["g6", "g7"], None, None, ["g6", "g7"]),
        (["g6", "g7"], "g5", None, ["g5"]),
        ("g5", ["g6", "g7"], None, ["g6", "g7"]),
        (["g5", "g6"], ["g6", "g7"], None, ["g6", "g7"]),
        (["g5", "g6"], "g5", ["g6", "g7"], ["g6", "g7"]),
        ("g5", ["g6", "g7"], "g7", ["g7"]),
    ],
)
def test_instance_choice_precedence(algorithm_choice, schedule_choice, override_choice, expected):
    from hotvect.sagemaker.config import preferred_instance_types

    def fragment(choice):
        if choice is None:
            return {}
        if isinstance(choice, list):
            return {"HotvectSubmissionOptions": {"PreferredInstanceTypes": choice}}
        return {"ResourceConfig": {"InstanceType": choice}}

    definition = {"training_container": IMAGE, "sagemaker_training_job_definition": fragment(algorithm_choice)}
    shared = {"RoleArn": "role", **fragment(schedule_choice)}
    shared.setdefault("ResourceConfig", {})["VolumeSizeInGB"] = 200
    override = fragment(override_choice)
    before = json.dumps([definition, shared, override], sort_keys=True)
    job = training_execution_profile(
        algorithm("parent"),
        definition,
        schedule_job_definition=shared,
        job_override=override,
    )["job_definition"]
    assert job["ResourceConfig"]["InstanceType"] == expected[0]
    assert job["ResourceConfig"]["VolumeSizeInGB"] == 200
    assert (preferred_instance_types(job) or [job["ResourceConfig"]["InstanceType"]]) == expected
    assert json.dumps([definition, shared, override], sort_keys=True) == before


def test_instance_choice_in_one_layer_must_agree():
    with pytest.raises(ValueError, match="ResourceConfig.InstanceType must match"):
        training_execution_profile(
            algorithm("parent"),
            {},
            schedule_job_definition={"RoleArn": "role"},
            job_override={
                "ResourceConfig": {"InstanceType": "ml.g5.2xlarge"},
                "HotvectSubmissionOptions": {"PreferredInstanceTypes": ["ml.g6.2xlarge", "ml.g7.2xlarge"]},
            },
        )


class S3:
    def __init__(self):
        self.objects = {}
        self.reads = []

    def head_object(self, *, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "HeadObject")
        body = self.objects[Key]
        return {
            "ETag": hashlib.sha256(body).hexdigest(),
            "ContentLength": len(body),
            "Metadata": {},
        }

    def get_object(self, *, Bucket, Key, Range=None):
        head = self.head_object(Bucket=Bucket, Key=Key)
        self.reads.append(Key)
        body = self.objects[Key]
        if Range is not None:
            start, end = map(int, Range.removeprefix("bytes=").split("-"))
            body = body[start : end + 1]
        return {"Body": io.BytesIO(body), "ETag": head["ETag"]}

    def download_fileobj(self, *, Bucket, Key, Fileobj):
        with self.get_object(Bucket=Bucket, Key=Key)["Body"] as body:
            Fileobj.write(body.read())

    def download_file(self, *, Bucket, Key, Filename):
        with open(Filename, "wb") as destination:
            self.download_fileobj(Bucket=Bucket, Key=Key, Fileobj=destination)

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch=None, IfMatch=None, **_):
        exists = Key in self.objects
        if (IfNoneMatch == "*" and exists) or (
            IfMatch is not None and (not exists or IfMatch != self.head_object(Bucket=Bucket, Key=Key)["ETag"])
        ):
            raise ClientError({"Error": {"Code": "PreconditionFailed"}}, "PutObject")
        self.objects[Key] = Body if isinstance(Body, bytes) else Body.read()
        return {"ETag": self.head_object(Bucket=Bucket, Key=Key)["ETag"]}

    def delete_object(self, *, Bucket, Key):
        self.objects.pop(Key, None)

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def list_objects_v2(self, *, Bucket, Prefix, StartAfter="", MaxKeys=1000):
        keys = sorted(key for key in self.objects if key.startswith(Prefix) and key > StartAfter)
        return {
            "Contents": [
                {"Key": key, "ETag": self.head_object(Bucket=Bucket, Key=key)["ETag"]} for key in keys[:MaxKeys]
            ],
            "IsTruncated": len(keys) > MaxKeys,
        }

    def paginate(self, *, Bucket, Prefix, StartAfter="", Delimiter=None):
        if Delimiter is not None:
            assert Delimiter == "/"
            yield {
                "CommonPrefixes": [
                    {"Prefix": directory}
                    for directory in sorted(
                        {
                            Prefix + key[len(Prefix) :].split("/", 1)[0] + "/"
                            for key in self.objects
                            if key.startswith(Prefix) and "/" in key[len(Prefix) :]
                        }
                    )
                ]
            }
            return
        # Insertion order stands in for publication time.
        yield {
            "Contents": [
                {
                    "Key": key,
                    "ETag": self.head_object(Bucket=Bucket, Key=key)["ETag"],
                    "LastModified": datetime.fromtimestamp(index, timezone.utc),
                }
                for index, key in sorted(enumerate(self.objects), key=lambda item: item[1])
                if key.startswith(Prefix) and key > StartAfter
            ]
        }


def spec(algorithm_id):
    return {
        "training_cutoff_time": NOW.isoformat(),
        "algorithm": algorithm_id,
    }


def algorithm(name, mode="REQUIRED"):
    return Algorithm(
        algorithm_name=name,
        algorithm_version="1.0.0",
        state="ACTIVE",
        absolute_s3_jar_path="s3://test/algorithms.jar",
        algorithm_training_image_name=IMAGE,
        parameter_mode=mode,
    )


def definition(name, children=None, *, train=True):
    return {
        "algorithm_name": name,
        "algorithm_version": "1.0.0",
        "hotvect_version": "12.0.0",
        "training_container": IMAGE,
        "algorithm_factory_classname": "example.Factory",
        "dependencies": children or {},
        **(
            {
                "training": {"command": "train"},
                "train_data_spec": {
                    "data_prefix": name + "-data",
                    "uri": {"production": f"s3://test/data/{name}-data/"},
                    "window": "PT1H",
                    "lag": "PT0S",
                    "partition_duration": "PT1H",
                },
                "parameter_updates": {"snapshot_interval": "PT1H"},
            }
            if train
            else {}
        ),
    }


def jar(s3, *definitions, key="algorithms.jar"):
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        for item in definitions:
            archive.writestr(item["algorithm_name"] + "-algorithm-definition.json", json.dumps(item))
    s3.objects[key] = data.getvalue()


def registered_definitions(s3):
    """The definitions EMS records from each test JAR at registration; reading them is not a JAR download."""

    def definitions(algorithm):
        with zipfile.ZipFile(io.BytesIO(s3.objects[algorithm.absolute_s3_jar_path.split("/", 3)[3]])) as archive:
            return bundled_definitions(archive, algorithm.algorithm_name)

    return definitions


def with_registered_definitions(ems, s3):
    """Gives a fake EMS the definitions registration recorded from each record's JAR."""
    ems.get_algorithm_definitions = lambda name, version: registered_definitions(s3)(ems.get_algorithm(name, version))
    return ems


def freeze(s3, provider, request=None, **options):
    return freeze_preparation(
        spec=request or spec(provider.algorithm_name + "@1.0.0"),
        algorithm=provider,
        resolve_algorithm=options.pop("resolve_algorithm", lambda name, version: algorithm(name)),
        store=ParameterStore("s3://test/final", client=s3),
        algorithm_definitions=registered_definitions(s3),
        execution_profile=partial(
            training_execution_profile,
            schedule_job_definition={"RoleArn": "role"},
            job_override={},
        ),
        data_environment="production",
        source_inputs=options.pop("source_inputs", CommittedInputs(s3, data_environment="production")),
        **options,
    )


def test_shared_provider_is_resolved_without_slots_and_never_from_parent_bundle():
    s3 = S3()
    child = definition("child")
    child["algorithm_parameters"] = {"origin": "independent"}
    jar(s3, child, key="child.jar")
    parent = definition("parent", {"child@1.0.0": {"scope": "shared"}})
    other = definition("other", {"child@1.0.0": {"scope": "shared"}})
    jar(s3, parent, other, {**child, "algorithm_parameters": {"origin": "wrong bundled copy"}})
    resolved = []

    def registry(name, version):
        resolved.append((name, version))
        return algorithm("child").model_copy(update={"absolute_s3_jar_path": "s3://test/child.jar"})

    prepared = freeze(s3, algorithm("parent"), resolve_algorithm=registry)
    assert resolved == [("child", "1.0.0")]
    second = freeze(s3, algorithm("other"), resolve_algorithm=registry)
    assert prepared.nodes["parent@1.0.0/child"].definition == child
    assert prepared.is_target("parent@1.0.0/child")
    assert prepared.nodes["parent@1.0.0/child"].provider == "s3://test/child.jar"
    assert same_requirement(prepared.requirement("parent@1.0.0/child"), second.requirement("other@1.0.0/child"))
    assert prepared.ready_jobs(ready_inputs=set(prepared.nodes), running=set(), attempt_id="first") == []


def test_shared_training_dependency_must_be_active():
    s3 = S3()
    jar(s3, definition("parent", {"child@1.0.0": {"scope": "shared"}}), definition("child"))
    with pytest.raises(ValueError, match="must be ACTIVE"):
        freeze(
            s3,
            algorithm("parent"),
            resolve_algorithm=lambda *_: algorithm("child").model_copy(update={"state": "INACTIVE"}),
        )


@pytest.mark.parametrize(
    "removed_fields, error",
    [
        (("window", "lag", "partition_duration"), "definition-owned input windows: legacy@1.0.0"),
        (("window",), "Scheduled input train requires window"),
    ],
)
def test_definition_without_input_windows_is_rejected_during_admission(removed_fields, error):
    s3 = S3()
    legacy = definition("legacy")
    del legacy["parameter_updates"]
    for field in removed_fields:
        del legacy["train_data_spec"][field]
    jar(s3, legacy)
    with pytest.raises(ValueError, match=error):
        freeze(s3, algorithm("legacy"))


def test_freezes_real_jar_graph_windows_and_provider_per_algorithm():
    s3 = S3()
    root = definition("parent", {"child": {}})
    child = definition("child")
    child["test_data_spec"] = {**child["train_data_spec"], "data_prefix": "child-test"}
    jar(s3, root, child)
    owner = freeze(
        s3,
        algorithm("child"),
    )
    assert owner.nodes["child@1.0.0"].profile["job_definition"]["AlgorithmSpecification"]["TrainingImage"] == IMAGE
    prepared = freeze(s3, algorithm("parent"))
    assert prepared.nodes["parent@1.0.0"].definition == root
    assert s3.reads == []
    assert owner.nodes["child@1.0.0"].provider == "s3://test/algorithms.jar"
    assert not prepared.blocked
    assert set(owner.nodes["child@1.0.0"].generation.inputs) == {"train", "test"}
    assert prepared.producer_for["parent@1.0.0/child"] != owner.producer_for["child@1.0.0"]


def test_parameterless_wrapper_creates_no_fake_job():
    s3 = S3()
    jar(s3, definition("rules", {"ranking-slot": {"scope": "slot"}}, train=False))
    prepared = freeze(s3, algorithm("rules", "NONE"))
    assert prepared.root == "rules@1.0.0"
    assert not prepared.nodes
    assert prepared.is_complete()
    assert prepared.ready_jobs(ready_inputs=set(), running=set(), attempt_id="attempt") == []


def test_parameterless_metadata_cannot_hide_owned_training():
    s3 = S3()
    jar(s3, definition("rules"))
    with pytest.raises(ValueError, match="owned production"):
        freeze(s3, algorithm("rules", "NONE"))


def test_wrong_ems_version_fails_admission():
    s3 = S3()
    jar(s3, {**definition("child"), "algorithm_version": "2.0.0"})
    with pytest.raises(ValueError, match="EMS identity differs"):
        freeze(s3, algorithm("child"))


@pytest.mark.parametrize(
    "change",
    [
        {"algorithm": "child@*"},
        {"algorithm": []},
        {"algorithm": ["child@1.0.0"]},
        {"algorithm": "child"},
        {"deadline": NOW.isoformat()},
        {"training_cutoff_time": "2000-09-16T00:00:00"},
        {"unexpected": "field"},
    ],
)
def test_invalid_target_fails_before_submission(change):
    request = spec("child@1.0.0")
    request.update(change)
    with pytest.raises(ValueError):
        validate_target(request)


@pytest.mark.parametrize(
    "image",
    [TAG_IMAGE, IMAGE, TAG_IMAGE.replace("eu-central-1", "eu-west-1"), "registry.example.org/team/trainer:12.2.0"],
)
@pytest.mark.parametrize("selected_from", ["container", "algorithm", "schedule", "override"])
def test_training_image_selection_precedence_preserves_the_configured_reference(image, selected_from):
    registered = algorithm("parent").model_copy(update={"algorithm_training_image_name": TAG_IMAGE + "-ems"})
    configured = definition("parent")
    schedule_job = {"RoleArn": "role"}
    job_override = {}
    if selected_from == "container":
        configured["training_container"] = image
    elif selected_from == "algorithm":
        configured["sagemaker_training_job_definition"] = {"AlgorithmSpecification": {"TrainingImage": image}}
    else:
        configured["sagemaker_training_job_definition"] = {
            "AlgorithmSpecification": {"TrainingImage": TAG_IMAGE + "-algorithm"}
        }
        schedule_job["AlgorithmSpecification"] = {"TrainingImage": image}
        if selected_from == "override":
            schedule_job["AlgorithmSpecification"]["TrainingImage"] = TAG_IMAGE + "-schedule"
            job_override = {"AlgorithmSpecification": {"TrainingImage": image}}
    profile = training_execution_profile(
        registered,
        configured,
        schedule_job_definition=schedule_job,
        job_override=job_override,
    )
    assert profile["job_definition"]["AlgorithmSpecification"] == {
        "TrainingImage": image,
        "TrainingInputMode": "FastFile",
    }
    assert profile["job_definition"]["RoleArn"] == "role"


@pytest.mark.parametrize("kind,used,unused", [("snapshot", "state", "changes"), ("patch", "changes", "state")])
def test_split_sources_prepare_a_job_with_only_the_used_input_channel(kind, used, unused):
    from datetime import timedelta

    from hotvect.schedule.aws import SageMakerJobIntegration
    from hotvect.test.unit.test_training_input_generations import NOW as CUTOFF
    from hotvect.test.unit.test_training_input_generations import split_definition
    from hotvect.training.execution import ProducedParameter

    s3 = S3()
    configured = split_definition()
    configured["training_container"] = IMAGE
    for source in configured["source_data"].values():
        source["uri"]["production"] = source["uri"].pop("test")
    jar(s3, configured)
    request = {"algorithm": "state@1.0.0", "training_cutoff_time": CUTOFF.isoformat()}
    if kind == "patch":
        request["base_training_cutoff_time"] = (CUTOFF - timedelta(minutes=15)).isoformat()
    prepared = freeze(s3, algorithm("state"), request)
    plan = prepared.job_plan(prepared.root, {prepared.root: ProducedParameter("attempt", True)})
    generation = plan.generations[prepared.root]
    for partition in generation.inputs[used].partitions:
        s3.objects[partition.data_uri.removeprefix("s3://test/") + "_SUCCESS"] = b""
    adapter = SageMakerJobIntegration("s3://test/jobs", s3, None)
    config = adapter.prepare(plan, prepared, "hv-test-attempt")
    [channel] = config["InputDataConfig"]
    assert channel["DataSource"]["S3DataSource"]["S3Uri"].startswith(f"s3://test/inputs/{used}/")
    assert set(generation.inputs) == {"state", "changes"}
    assert generation.inputs[unused].source_uri == f"s3://test/inputs/{unused}/"
    assert not generation.inputs[unused].partitions
    assert len(generation.inputs[used].partitions) == (1 if kind == "snapshot" else 3)


def test_training_image_does_not_fall_back_to_the_ems_registration():
    configured = definition("parent")
    del configured["training_container"]
    with pytest.raises(ValueError, match="requires training_container"):
        training_execution_profile(
            algorithm("parent"),
            configured,
            schedule_job_definition={"RoleArn": "role"},
            job_override={},
        )
