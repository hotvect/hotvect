"""Deployment adapters for prepared Hotvect jobs.

These adapters submit native invocations without selecting execution policy. Final
ZIP publication happens in Hotvect, independently of EMS registration.
"""

import copy
import json

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from requests import HTTPError

from hotvect.algorithm_definition_overrides import serialize_effective_algorithm_definition
from hotvect.experiment_management import AlgorithmParameterCreate, AlgorithmReference
from hotvect.offline.source_manifest import (
    OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER,
    OFFLINE_SOURCE_MANIFEST_SCHEMA_VERSION,
    stage_python_projects,
)
from hotvect.s3_utils import is_s3_not_found, require_s3_uri
from hotvect.sagemaker.config import HOTVECT_SUBMISSION_OPTIONS_KEY, preferred_instance_types
from hotvect.sagemaker.submission import create_training_job_with_instance_fallbacks
from hotvect.schedule.config import ScheduleConfig
from hotvect.schedule.jobs import JobObservation, JobSubmissionRejected


def read_json(s3, bucket, key):
    """Return the JSON document at the key, or None when it does not exist."""
    try:
        response = s3.get_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if is_s3_not_found(error):
            return None
        raise
    with response["Body"] as body:
        return json.load(body)


def aws_clients(config: ScheduleConfig, **clients):
    missing = [service for service, client in clients.items() if client is None]
    if missing:
        session = boto3.Session(profile_name=config.aws_profile, region_name=config.aws_region)
        api_config = Config(connect_timeout=5, read_timeout=30, retries={"mode": "standard", "total_max_attempts": 3})
        for service in missing:
            clients[service] = session.client(service, config=api_config)
    return clients


class SageMakerJobIntegration:
    """Submit native SageMaker invocations with an immutable algorithm-source manifest.

    Profiles are reconstructed from config and versioned packages each tick.
    The tick record identifies existing attempts; SageMaker only reports their status.
    """

    def __init__(self, jobs_prefix, s3, client):
        self.jobs_prefix = jobs_prefix
        self.s3 = s3
        self.client = client

    def prepare(self, plan, preparation, name, *, dry_run=False):
        inputs = self.input_channels(plan.committed_input_channels())
        inputs.extend(plan.parameter_input_channels(self.s3))
        config = self._configuration(plan, preparation, name, inputs)
        if dry_run:
            return config
        root = preparation.nodes[preparation.root]
        manifest = {
            "schema_version": OFFLINE_SOURCE_MANIFEST_SCHEMA_VERSION,
            "source": {
                "kind": "direct",
                "algorithm_jar_s3_uri": root.provider,
                "algorithm_definition": serialize_effective_algorithm_definition(root.definition),
                "domain_model_jar_s3_uris": preparation.nodes[plan.root].profile.get("domain_model_jar_s3_uris", []),
            },
        }
        bucket, key = require_s3_uri(config["HyperParameters"][OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER])
        existing = read_json(self.s3, bucket, key)
        if existing is not None:
            self._validate_source_manifest(name, manifest, existing)
            return config
        manifest["python_project_sources"] = stage_python_projects(
            (node.definition for node in preparation.nodes.values()),
            destination_prefix=f"{self.job_uri(name)}/python-projects",
            s3_client=self.s3,
        )
        try:
            self.s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=json.dumps(manifest, sort_keys=True).encode(),
                ContentType="application/json",
                IfNoneMatch="*",
            )
        except ClientError as error:
            if error.response["Error"]["Code"] not in {"PreconditionFailed", "412"}:
                raise
            self._validate_source_manifest(name, manifest, read_json(self.s3, bucket, key))
        return config

    @staticmethod
    def _validate_source_manifest(name, expected, existing):
        if existing is None or any(existing[field] != expected[field] for field in ("schema_version", "source")):
            raise ValueError(f"Training attempt {name} already has a different algorithm source")

    @staticmethod
    def input_channels(channels):
        return [
            {
                "ChannelName": channel,
                "DataSource": {
                    "S3DataSource": {
                        "S3DataType": "S3Prefix",
                        "S3Uri": uri,
                        "S3DataDistributionType": "FullyReplicated",
                    }
                },
                "InputMode": "FastFile",
            }
            for channel, uri in sorted(channels.items())
        ]

    def _configuration(self, plan, preparation, name, inputs):
        node = preparation.nodes[plan.root]
        job_uri = self.job_uri(name)
        hyperparameters = {
            OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER: f"{job_uri}/offline-source/manifest.json",
            "schedule_target": json.dumps(preparation.target_spec(), separators=(",", ":")),
            "produce": json.dumps(
                {path: output.publish for path, output in plan.produce.items()}, separators=(",", ":")
            ),
            "parameter_store": plan.parameter_store,
            "data_environment": plan.data_environment,
            "initial_training": json.dumps(plan.initial_training),
            "training_root": plan.root,
            "s3_uri_result_file": f"{job_uri}/result.json",
            "s3_uri_metadata": f"{job_uri}/metadata",
            "s3_uri_python_log_file": f"{job_uri}/hotvect_python.log",
        }
        shared = {
            f"{node.definition['algorithm_name']}@{node.definition['algorithm_version']}": node.provider
            for node in preparation.nodes.values()
            if node.scope == "shared"
        }
        if shared:
            hyperparameters["shared_algorithm_jar_s3_uris"] = json.dumps(shared, separators=(",", ":"))
        return self.job_configuration(
            node.profile["job_definition"],
            name,
            hyperparameters=hyperparameters,
            inputs=inputs,
            tags=[{"Key": "application", "Value": "hotvect-training"}, {"Key": "component", "Value": "trainer"}],
        )

    def job_configuration(self, job_definition, name, *, hyperparameters, inputs, tags):
        """Combine configured settings with Hotvect's generated attempt values."""
        job_definition = copy.deepcopy(job_definition)
        channels = {channel["ChannelName"]: channel for channel in job_definition.pop("InputDataConfig", [])}
        conflicts = channels.keys() & {channel["ChannelName"] for channel in inputs}
        if conflicts:
            raise ValueError(f"Cannot override Hotvect-managed input channels: {', '.join(sorted(conflicts))}")
        channels.update({channel["ChannelName"]: channel for channel in inputs})
        environment = job_definition.get("Environment", {})
        managed_environment = {"SAGEMAKER_TAR_INCLUDE_METADATA": "False", "SAGEMAKER_TAR_INCLUDE_OUTPUT": "False"}

        resources = job_definition["ResourceConfig"]
        spot = job_definition.get("EnableManagedSpotTraining", False)
        stopping = job_definition["StoppingCondition"]
        max_runtime = stopping["MaxRuntimeInSeconds"]
        config = {
            **job_definition,
            "TrainingJobName": name,
            "HyperParameters": {**job_definition.get("HyperParameters", {}), **hyperparameters},
            "AlgorithmSpecification": {
                **job_definition["AlgorithmSpecification"],
                "TrainingInputMode": "FastFile",
            },
            "OutputDataConfig": {
                "S3OutputPath": f"{self.job_uri(name)}/sagemaker",
                **job_definition.get("OutputDataConfig", {}),
            },
            "ResourceConfig": resources,
            "StoppingCondition": {
                **stopping,
                **({"MaxWaitTimeInSeconds": stopping.get("MaxWaitTimeInSeconds", 2 * max_runtime)} if spot else {}),
            },
            "Environment": {**environment, **managed_environment},
            "Tags": [*job_definition.get("Tags", []), *tags],
        }
        if channels:
            config["InputDataConfig"] = list(channels.values())
        return config

    def _describe(self, name):
        try:
            result = self.client.describe_training_job(TrainingJobName=name)
        except ClientError as error:
            detail = error.response["Error"]
            if detail["Code"] == "ResourceNotFound" or (
                detail["Code"] == "ValidationException" and detail.get("Message") == "Requested resource not found."
            ):
                return None
            raise
        return result

    def describe(self, name):
        result = self._describe(name)
        if result is None:
            return None
        return JobObservation(
            result["TrainingJobStatus"],
            failure_reason=result.get("FailureReason", ""),
            hyperparameters=result.get("HyperParameters", {}),
        )

    def job_uri(self, name):
        return f"{self.jobs_prefix.rstrip('/')}/{name}"

    def outputs(self, name):
        bucket, key = require_s3_uri(f"{self.job_uri(name)}/result.json")
        try:
            response = self.s3.get_object(Bucket=bucket, Key=key)
        except ClientError as error:
            if is_s3_not_found(error):
                raise FileNotFoundError(f"Completed job result is missing: s3://{bucket}/{key}") from error
            raise
        with response["Body"] as body:
            return json.load(body)["published_parameters"]

    @staticmethod
    def retryable_failure(reason):
        return reason.startswith(
            (
                "InternalServerError",
                "InternalError",
                "CapacityError",
                "InsufficientInstanceCapacity",
            )
        )

    def submit(self, name, config):
        request = copy.deepcopy(config)
        preferred = preferred_instance_types(request)
        request.pop(HOTVECT_SUBMISSION_OPTIONS_KEY, None)
        if preferred:
            request.setdefault("ResourceConfig", {})["InstanceType"] = preferred[0]
        try:
            create_training_job_with_instance_fallbacks(self.client, request, preferred[1:])
        except ClientError as error:
            detail = error.response["Error"]
            if detail["Code"] == "ValidationException" and "already exists" in detail.get("Message", "").lower():
                # An overlapping tick may have submitted this recorded attempt. Describe
                # can lag Create: retain the name and reconcile on the next tick.
                raise
            if detail["Code"] in {
                "ValidationException",
                "AccessDeniedException",
                "AccessDenied",
            }:
                raise JobSubmissionRejected(str(error)) from error
            raise


class EmsOutputRegistrar:
    """Register an already-published EMS target; never gate on its parent job.

    Shared children are always independent publication/registration targets.
    Private cross-job outputs need an EMS entry only when explicitly requested.
    """

    def __init__(self, client):
        self.client = client

    def __call__(self, requirement, binding, parameter_uri, *, dry_run=False) -> bool:
        """Return whether EMS already holds this exact immutable registration."""
        definition = requirement.definition
        name = definition["algorithm_name"]
        version = definition["algorithm_version"]
        algorithm = self.client.get_algorithm(name, version)
        if algorithm.parameter_mode != "REQUIRED":
            raise ValueError("Cannot register parameters for an EMS parameterless algorithm")
        parameter = AlgorithmParameterCreate(
            algorithm_parameter_id=binding.parameter_id,
            algorithm=AlgorithmReference(algorithm_name=name, algorithm_version=version),
            absolute_s3_path=parameter_uri,
            training_cutoff_time=requirement.generation.training_cutoff_time,
            artifact_type=requirement.generation.artifact_type,
            base_training_cutoff_time=requirement.generation.base_training_cutoff_time,
        )
        try:
            saved = self.client.get_algorithm_parameter(parameter.algorithm_parameter_id)
        except HTTPError as error:
            if error.response is None or error.response.status_code != 404:
                raise
        else:
            if AlgorithmParameterCreate.model_validate(saved, from_attributes=True) != parameter:
                raise ValueError(f"EMS parameter {binding.parameter_id} already identifies a different artifact")
            return True

        if not dry_run:
            self.client.create_algorithm_parameter(parameter)
        return False
