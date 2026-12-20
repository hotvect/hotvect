"""Training in SageMaker.

This module has code that will facilitate the execution of the Hotvect algorithms in SageMaker.
"""

import copy
import datetime
import json
import logging
import os
import shutil
import tempfile
import time
import traceback
import typing as t
import warnings
from dataclasses import replace
from pathlib import Path
from urllib.parse import urlparse

import boto3
from botocore.exceptions import ClientError, NoRegionError
from mypy_boto3_s3 import S3Client
from mypy_boto3_sagemaker import SageMakerClient
from mypy_boto3_sagemaker.type_defs import CreateTrainingJobResponseTypeDef, DescribeTrainingJobResponseTypeDef

from hotvect.algorithm_definition_overrides import (
    apply_legacy_worker_override,
    parse_effective_algorithm_definition_payload,
    serialize_effective_algorithm_definition,
)
from hotvect.benchmark_contract import build_benchmark_contract
from hotvect.evaluation import evaluation
from hotvect.input_revisions import instant
from hotvect.jvm_args import normalize_pipeline_jvm_options
from hotvect.offline.source_manifest import (
    OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER,
    materialize_offline_algorithm_source,
    stage_offline_algorithm_source,
)
from hotvect.offline.task import DirectAlgorithmSource
from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext
from hotvect.s3_utils import download_json_from_s3, join_s3_uri, normalize_s3_prefix_uri, require_s3_uri
from hotvect.s3_utils import upload_directory_to_s3 as _shared_upload_directory_to_s3
from hotvect.s3_utils import upload_file_to_s3 as _shared_upload_file_to_s3
from hotvect.s3_utils import upload_json_to_s3 as _shared_upload_json_to_s3
from hotvect.sagemaker.config import HOTVECT_SUBMISSION_OPTIONS_KEY, preferred_instance_types
from hotvect.sagemaker.contracts import (
    ALGO_DEF_S3_URI_HYPERPARAMETER,
    HOTVECT_INSTANCE_TYPE_HYPERPARAMETER,
    PREDICT_PARAMETERS_ZIP_HYPERPARAMETER,
    supports_algorithm_python_projects,
    training_image_version,
)
from hotvect.sagemaker.submission import create_training_job_with_instance_fallbacks
from hotvect.training.invocation import aws_session

SAGEMAKER_TAR_INCLUDE_METADATA_ENV_VARIABLE = "SAGEMAKER_TAR_INCLUDE_METADATA"
SAGEMAKER_TAR_INCLUDE_OUTPUT_ENV_VARIABLE = "SAGEMAKER_TAR_INCLUDE_OUTPUT"

# Backward compatibility: older entrypoints and internal wheels imported these names.
WRITE_METADATA_ENV_VARIABLE = SAGEMAKER_TAR_INCLUDE_METADATA_ENV_VARIABLE
WRITE_OUTPUT_ENV_VARIABLE = SAGEMAKER_TAR_INCLUDE_OUTPUT_ENV_VARIABLE

EFFECTIVE_TRAINING_JOB_DEFINITION_BASENAME = "effective_training_job_definition.json"
EFFECTIVE_ALGORITHM_DEFINITION_BASENAME = "effective_algorithm_definition.json"

JOB_STATUS_POLLING_WAIT_IN_SECS = 60
"""Time to wait between checks for the status of a SageMaker training job"""
# Backward compatibility: some internal wheels referenced the old constant name.
ALGORITHM_DEFINITION_S3_URI_HYPERPARAMETER: str = ALGO_DEF_S3_URI_HYPERPARAMETER
"""This is the prefix that the algorithm definition keys will have in the hyperparameter dictionary."""
ALGO_PIPELINE_S3_URI_HYPERPARAMETER: str = "_pipeline_s3_uri"
ALGO_PIPELINE_S3_BASENAME = "pipeline.json"
SHOULD_UPDATE_EMS_PARAMETER_HYPERPARAMETER: str = "should_update_ems_parameter"
"""Set when the training job is expected to publish its parameters to experiment-management (EMS)."""
MANDATORY_PARAMETERS = [
    "s3_uri_result_file",
]
HOTVECT_JAVA_LOG_PATH = "/var/log/hotvect.log"
PARTITION_CACHE_CHANNEL_PREFIX = "hotvect_partition_cache_"
"""List of hyperparameters that HAVE to be set in order to successfully rebuild the AlgorithmPipeline.
The source manifest carries the root artifacts; deprecated separate root fields are also accepted."""

logger = logging.getLogger(__name__)

# Keep these module-level names stable so existing tests and internal callers can
# monkeypatch them without needing to know about the shared helper module.
_upload_file_to_s3 = _shared_upload_file_to_s3
_upload_directory_to_s3 = _shared_upload_directory_to_s3
_upload_json_to_s3 = _shared_upload_json_to_s3


def _warn_legacy_training_source() -> None:
    warnings.warn(
        "s3_uri_algorithm_jar and s3_uri_algorithm_definition are deprecated for training; "
        f"use {OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER} with a direct or bound-root source.",
        FutureWarning,
        stacklevel=3,
    )


def _encode_worker_training_commands(definition: dict, *, legacy_worker: bool) -> None:
    # All workers read training_command. Project-aware workers normalize it before merging overrides.
    training = definition.get("training")
    if "training" in definition and (legacy_worker or training is None or training.keys() == {"command"}):
        del definition["training"]
        if training is None or "command" in training:
            definition["training_command"] = None if training is None else training["command"]
    if legacy_worker:
        definition.pop("evaluation", None)
    dependencies = definition.get("dependencies")
    if isinstance(dependencies, dict):
        for child in dependencies.values():
            _encode_worker_training_commands(child, legacy_worker=legacy_worker)


def _legacy_dependency_overrides(node: AlgorithmPipeline, declaration: dict, originals: dict) -> None:
    # Workers load each dependency from its own JAR, then apply the parent's fragment.
    # Preserve versioned names and scopes on the submitted root's declarations.
    committed = originals.get(node.algorithm_name)
    command = node.algorithm_definition.get("training", {}).get("command")
    if committed is not None and command != committed.get("training_command"):
        declaration["training_command"] = command

    dependencies = declaration.get("dependencies") or {}
    references = {ref.split("@", 1)[0]: ref for ref in dependencies}
    for name, child in node.dependency_pipelines.items():
        ref = references.get(name, name)
        fragment = dependencies.get(ref, {}) if isinstance(dependencies, dict) else {}
        if name not in originals:
            originals[name] = child.algorithm_definition_provider().definition
        if committed is None:
            # This is the first JAR the worker merges with the uploaded definition.
            _clear_legacy_embedded_fields({"dependencies": originals[name].get("dependencies")}, fragment)
        _legacy_dependency_overrides(child, fragment, originals)
        if fragment:
            if isinstance(dependencies, list):
                dependencies = {ref: {} for ref in dependencies}
            dependencies[ref] = fragment
            declaration["dependencies"] = dependencies


def _clear_legacy_embedded_fields(defaults: dict, patch: dict) -> None:
    # A non-root JAR may itself override a grandchild using the new schema. A null
    # consumes that embedded field when the old worker merges this patch into the JAR.
    for key in ("training", "evaluation"):
        if key in defaults:
            patch[key] = None
    dependencies = defaults.get("dependencies")
    if isinstance(dependencies, dict):
        for ref, child in dependencies.items():
            name = ref.split("@", 1)[0]
            child_patch = patch.get("dependencies", {}).get(name, {})
            _clear_legacy_embedded_fields(child, child_patch)
            if child_patch:
                patch.setdefault("dependencies", {})[name] = child_patch


def _dependency_scopes(definition: dict) -> dict:
    dependencies = definition.get("dependencies") or {}
    if isinstance(dependencies, list):
        return dict.fromkeys(dependencies)
    return {ref: fragment.get("scope") for ref, fragment in dependencies.items()}


def _verify_legacy_dependency_commands(node: AlgorithmPipeline, definition: dict, originals: dict) -> None:
    dependencies = definition.get("dependencies") or {}
    for ref in dependencies:
        name = ref.split("@", 1)[0]
        if name not in node.dependency_pipelines:
            continue  # Unbound slot.
        child = node.dependency_pipelines[name]
        override = dict(dependencies[ref]) if isinstance(dependencies, dict) else {}
        override.pop("scope", None)
        try:
            rebuilt = apply_legacy_worker_override(originals[name], override)
            if ("training_command" in rebuilt) != child.should_train() or rebuilt.get(
                "training_command"
            ) != child.algorithm_definition.get("training", {}).get("command"):
                raise ValueError("the worker would execute a different training command")
            if _dependency_scopes(rebuilt) != _dependency_scopes(child.algorithm_definition):
                raise ValueError("the worker would change a dependency version or scope")
        except ValueError as error:
            raise ValueError(
                f"The selected SageMaker worker cannot rebuild dependency {name!r}: {error}. "
                "Use a v11 Hotvect training image >= 11.6.0."
            ) from error
        _verify_legacy_dependency_commands(child, rebuilt, originals)


class HotvectSagemakerError(Exception):
    pass


class SagemakerTrainingExecutor:
    """A class that sets up everything needed to create a training execution in Sagemaker.

    A SageMaker image that wants to be successfully be called using this executor has to implement the following:
        - Load the root JAR, effective definition, and dependencies from `hotvect_offline_source_manifest_s3_uri`.
        - Deprecated `s3_uri_algorithm_jar` / `s3_uri_algorithm_definition` inputs remain supported.
        - If the execution finishes successfully, the result file should be copied to the path specified in the
        the hyperparameter `s3_uri_result_file`.

    Those URIs are defined by a combination of the the `OutputDataConfig` and the `TrainingJobName` of the training
    job definition. That's the same path that SageMaker writes its outputs to (model and extra data), so doing it like
    that everything would be under the same path.
    See https://docs.aws.amazon.com/sagemaker/latest/dg/your-algorithms-training-algo-output.html

    This class creates boto3 sessions to interact with s3 and sagemaker. For them to work, you have to have configured
    some credentials with permissions to write to the `OutputDataConfig` and to execute TrainingJobs in SageMaker.
    See more about credentials in https://boto3.amazonaws.com/v1/documentation/api/latest/guide/credentials.html

    Args:
        algorithm_pipeline: The algorithm pipeline that will be executed.
        training_job_definition: The training job definition that will be sent to SageMaker. For the options you can
            check https://docs.aws.amazon.com/sagemaker/latest/APIReference/API_CreateTrainingJob.html
        role_arn_to_assume: If passed, this role would get tried to be assumed in order to make the SageMaker Requests

    TODO:
        - Send the hotvect version so the image can warn against differences
    """

    def __init__(
        self,
        *,
        algorithm_pipeline: AlgorithmPipeline,
        training_job_definition: t.Dict[str, t.Any],
        role_arn_to_assume: t.Optional[str] = None,
        session=None,
    ) -> None:
        self.algorithm_pipeline: AlgorithmPipeline = algorithm_pipeline
        self.training_job_definition: t.Dict[str, t.Any] = copy.deepcopy(training_job_definition)
        self._validate_cache_refresh_configuration(self.algorithm_pipeline)
        self._fail_if_algorithm_source_would_be_ignored()
        if not self._worker_supports_python_projects():
            self._check_legacy_worker_stages(algorithm_pipeline, algorithm_pipeline.run_target)
        self._instance_type_fallbacks: t.List[str] = self._normalize_instance_type_preferences()

        if session is not None and role_arn_to_assume is not None:
            raise ValueError("Pass a configured session or role_arn_to_assume, not both")
        session = session if session is not None else aws_session(role_arn=role_arn_to_assume)
        try:
            self._s3_client: S3Client = session.client("s3")
            self._sagemaker_client: SageMakerClient = session.client("sagemaker")
        except NoRegionError as e:
            raise ValueError(
                "AWS region is not configured. Set `AWS_DEFAULT_REGION` (or `AWS_REGION`), "
                "or configure a default region in your AWS profile (e.g. in `~/.aws/config`)."
            ) from e

        if "HyperParameters" not in self.training_job_definition:
            self.training_job_definition["HyperParameters"] = {}

        self._add_s3_uri_result_file()
        self._add_s3_uri_metadata()
        self._add_s3_uri_python_log_file()
        self._add_s3_uri_predict_parameters_zip()
        self._maybe_add_partition_cache_input_channel()
        execution = self.algorithm_pipeline.algorithm_pipeline_context.training_execution
        if execution is not None:
            parameter_channels = execution.plan.parameter_input_channels(self._s3_client)
            if parameter_channels:
                self.training_job_definition.setdefault("InputDataConfig", []).extend(parameter_channels)
        self._add_algorithm_pipeline_as_hyperparameter()
        self._fail_if_prediction_output_uri_is_not_s3_for_sagemaker()
        self._fail_if_algorithm_overrides_would_be_ignored()

    @property
    def hyperparameters(self) -> t.Dict[str, str]:
        return self.training_job_definition["HyperParameters"]

    def _validate_cache_refresh_configuration(self, pipeline: AlgorithmPipeline) -> None:
        pipeline._cache_refresh_enabled()
        for dependency_pipeline in pipeline.dependency_pipelines.values():
            self._validate_cache_refresh_configuration(dependency_pipeline)

    @property
    def sagemaker_output_s3_path(self) -> str:
        s3_output_path: str = self.training_job_definition["OutputDataConfig"]["S3OutputPath"]
        return f"{s3_output_path.rstrip('/')}/{self.training_job_name}"

    @property
    def training_job_name(self):
        return self.training_job_definition["TrainingJobName"]

    def build_submission_manifest(self, submission_response: CreateTrainingJobResponseTypeDef) -> t.Dict[str, t.Any]:
        prediction_output_uri = None
        try:
            if getattr(self.algorithm_pipeline, "run_target", "evaluate") == "predict":
                prediction_output_uri = self.algorithm_pipeline.prediction_output_uri()
        except Exception:
            logger.exception("Failed to resolve prediction output URI while building submission manifest")
        return {
            "training_job_name": self.training_job_name,
            "training_job_arn": submission_response.get("TrainingJobArn"),
            "submission_status": "submitted",
            "sagemaker_output_s3_path": self.sagemaker_output_s3_path,
            "parameter_version": self.algorithm_pipeline.parameter_version,
            "test_data_time": self.algorithm_pipeline.training_cutoff_time.isoformat(),
            "hyperparameter_slug": self.algorithm_pipeline.hyperparameter_slug(),
            "run_target": getattr(self.algorithm_pipeline, "run_target", "evaluate"),
            "data_environment": getattr(self.algorithm_pipeline, "data_environment", "production"),
            "prediction_output_uri": prediction_output_uri,
            "s3_uri_result_file": self.hyperparameters.get("s3_uri_result_file"),
            "s3_uri_metadata": self.hyperparameters.get("s3_uri_metadata"),
            "s3_uri_python_log_file": self.hyperparameters.get("s3_uri_python_log_file"),
            "s3_uri_predict_parameters_zip": self.hyperparameters.get(PREDICT_PARAMETERS_ZIP_HYPERPARAMETER),
            **{
                key: self.hyperparameters[key]
                for key in (
                    OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER,
                    "s3_uri_algorithm_jar",
                    ALGO_DEF_S3_URI_HYPERPARAMETER,
                )
                if key in self.hyperparameters
            },
        }

    def _normalize_instance_type_preferences(self) -> t.List[str]:
        preferred = preferred_instance_types(self.training_job_definition)
        self.training_job_definition.pop(HOTVECT_SUBMISSION_OPTIONS_KEY, None)
        if preferred:
            self.training_job_definition.setdefault("ResourceConfig", {})["InstanceType"] = preferred[0]
        return preferred[1:]

    def _add_s3_uri_result_file(self) -> None:
        self.hyperparameters["s3_uri_result_file"] = "/".join(
            [
                self.sagemaker_output_s3_path,
                self.algorithm_pipeline.hyperparameter_slug(),
                "result.json",
            ]
        )
        logger.info(f"Result file expected in {self.hyperparameters['s3_uri_result_file']}")

    def _add_s3_uri_metadata(self) -> None:
        self.hyperparameters["s3_uri_metadata"] = "/".join(
            [
                self.sagemaker_output_s3_path,
                self.algorithm_pipeline.hyperparameter_slug(),
                "metadata",
            ]
        )
        logger.info(f"Metadata expected in {self.hyperparameters['s3_uri_metadata']}")

    def _add_s3_uri_python_log_file(self) -> None:
        self.hyperparameters["s3_uri_python_log_file"] = "/".join(
            [
                self.sagemaker_output_s3_path,
                self.algorithm_pipeline.hyperparameter_slug(),
                "hotvect_python.log",
            ]
        )
        logger.info(f"Result file expected in {self.hyperparameters['s3_uri_python_log_file']}")

    def _add_s3_uri_predict_parameters_zip(self) -> None:
        if self.algorithm_pipeline.algorithm_pipeline_context.training_execution is not None:
            if self.hyperparameters.get(PREDICT_PARAMETERS_ZIP_HYPERPARAMETER) or self.hyperparameters.get(
                SHOULD_UPDATE_EMS_PARAMETER_HYPERPARAMETER
            ):
                raise ValueError("Planned training publishes per output; combined ZIP/EMS publication is not allowed")
            return
        if getattr(self.algorithm_pipeline, "run_target", "evaluate") == "encode-cache":
            return
        try:
            local_name = Path(self.algorithm_pipeline.predict_parameter_file_path()).name
        except Exception as exc:
            raise ValueError(
                "This SageMaker run is expected to publish a predict-parameters ZIP, but "
                "AlgorithmPipeline.predict_parameter_file_path() could not be resolved."
            ) from exc
        self.hyperparameters[PREDICT_PARAMETERS_ZIP_HYPERPARAMETER] = "/".join(
            [
                self.sagemaker_output_s3_path,
                self.algorithm_pipeline.hyperparameter_slug(),
                local_name,
            ]
        )

    def _add_algorithm_pipeline_as_hyperparameter(self) -> None:
        pipeline_context = self.algorithm_pipeline.algorithm_pipeline_context
        input_channels = {
            item["DataSource"]["S3DataSource"]["S3Uri"].rstrip("/") + "/": item["ChannelName"]
            for item in self.training_job_definition.get("InputDataConfig", [])
        }
        domain_model_jar_s3_uris = []
        if not self._supports_training_source_manifest():
            for index, jar in enumerate(pipeline_context.additional_jar_files or []):
                uri = join_s3_uri(self.hyperparameters["s3_uri_metadata"], "domain-model", f"{index}.jar")
                _upload_file_to_s3(str(jar), uri, self._s3_client, fail_fast=True)
                domain_model_jar_s3_uris.append(uri)
        training_cutoff_time = self.algorithm_pipeline.training_cutoff_time.isoformat()
        pipeline_params = {
            "training_cutoff_time": training_cutoff_time,
            "parameter_version": self.algorithm_pipeline.parameter_version,
            "run_target": self.algorithm_pipeline.run_target,
            "data_environment": self.algorithm_pipeline.data_environment,
            "execute_performance_test": self.algorithm_pipeline.execute_performance_test,
            "encode_test_data": self.algorithm_pipeline.encode_test_data,
            "execute_audit": self.algorithm_pipeline.execute_audit,
            "ran_at": self.algorithm_pipeline.ran_at,
        }
        encode_partition_dates_by_algorithm = self.algorithm_pipeline.encode_partition_dates_by_algorithm
        if encode_partition_dates_by_algorithm is not None:
            pipeline_params["encode_partition_dates_by_algorithm"] = {
                algorithm_name: [partition_date.isoformat() for partition_date in partition_dates]
                for algorithm_name, partition_dates in encode_partition_dates_by_algorithm.items()
            }
        outcome_evaluation = {}
        selection = getattr(pipeline_context, "outcome_evaluation", None)
        if selection is not None and self.algorithm_pipeline.run_target == "evaluate":
            staged = stage_offline_algorithm_source(
                selection.generator,
                destination_prefix=join_s3_uri(self.hyperparameters["s3_uri_metadata"], "outcome-generator"),
                s3_client=self._s3_client,
                effective_algorithm_definition=None,
                parameter_s3_uri=None,
            )
            outcome_evaluation = {
                "manifest": staged.manifest_s3_uri,
                "reward_function": selection.reward_function,
                "format": selection.format,
            }
        pipeline_s3_uri = join_s3_uri(
            self.hyperparameters["s3_uri_metadata"],
            ALGO_PIPELINE_S3_BASENAME,
        )
        bucket, key = require_s3_uri(pipeline_s3_uri)
        self._s3_client.put_object(
            Bucket=bucket,
            Key=key,
            Body=json.dumps(
                {
                    "params": pipeline_params,
                    **({"outcome_evaluation": outcome_evaluation} if outcome_evaluation else {}),
                    **(
                        {"execution_plan": pipeline_context.training_execution.plan.to_dict()}
                        if pipeline_context.training_execution is not None
                        else {}
                    ),
                    "context": {
                        **({"input_data_channels": input_channels} if input_channels else {}),
                        "jvm_options": pipeline_context.jvm_options,
                        "max_threads": pipeline_context.max_threads,
                        "queue_length": pipeline_context.queue_length,
                        "read_queue_length": pipeline_context.read_queue_length,
                        "write_queue_length": pipeline_context.write_queue_length,
                        "batch_size": pipeline_context.batch_size,
                        "benchmark_contract": self._build_pipeline_benchmark_contract(),
                        "partition_cache_channels": self._partition_cache_channel_names_by_root,
                        **({"domain_model_jar_s3_uris": domain_model_jar_s3_uris} if domain_model_jar_s3_uris else {}),
                    },
                },
                separators=(",", ":"),
            ).encode("utf-8"),
            ContentType="application/json",
        )
        self.hyperparameters[ALGO_PIPELINE_S3_URI_HYPERPARAMETER] = pipeline_s3_uri

    def _maybe_add_partition_cache_input_channel(self) -> None:
        self._partition_cache_channel_names_by_root: t.Dict[str, str] = {}
        cache_roots = self._collect_partition_cache_roots(self.algorithm_pipeline)
        if not cache_roots:
            return

        input_data_config = self.training_job_definition.setdefault("InputDataConfig", [])
        if not isinstance(input_data_config, list):
            raise ValueError("InputDataConfig must be a list in SageMaker training job definitions")

        existing_partition_channels = [
            channel.get("ChannelName")
            for channel in input_data_config
            if isinstance(channel, dict) and self._is_partition_cache_channel_name(channel.get("ChannelName"))
        ]
        if existing_partition_channels:
            raise ValueError(
                f"InputDataConfig already contains Hotvect partition cache channel(s): {existing_partition_channels}"
            )

        for channel_index, cache_root in enumerate(sorted(cache_roots)):
            channel_name = f"{PARTITION_CACHE_CHANNEL_PREFIX}{channel_index}"
            cache_s3_uri = normalize_s3_prefix_uri(join_s3_uri(cache_root, "partitions", "encode"))
            if not self._s3_prefix_has_objects(cache_s3_uri):
                logger.info("Partition cache input channel skipped because %s has no objects", cache_s3_uri)
                continue

            input_data_config.append(
                {
                    "ChannelName": channel_name,
                    "DataSource": {
                        "S3DataSource": {
                            "S3DataType": "S3Prefix",
                            "S3Uri": cache_s3_uri,
                            "S3DataDistributionType": "FullyReplicated",
                        }
                    },
                    "InputMode": "FastFile",
                }
            )
            self._partition_cache_channel_names_by_root[cache_root] = channel_name
            logger.info("Added partition cache input channel %s with %s", channel_name, cache_s3_uri)

    @staticmethod
    def _is_partition_cache_channel_name(channel_name: t.Any) -> bool:
        return isinstance(channel_name, str) and channel_name.startswith(PARTITION_CACHE_CHANNEL_PREFIX)

    def _collect_partition_cache_roots(self, pipeline: AlgorithmPipeline) -> set[str]:
        cache_roots = set()
        if pipeline._uses_prebuilt_parameters():
            return cache_roots
        if pipeline._uses_encode_partition_cache() and not pipeline._cache_refresh_enabled():
            cache_root = pipeline._cache_algorithm_root()
            if not cache_root:
                raise ValueError(
                    "SageMaker encode partition cache requires hotvect_execution_parameters.cache_base_dir"
                )
            if not cache_root.startswith("s3://"):
                raise ValueError(f"SageMaker encode partition cache requires an s3:// cache_base_dir, got {cache_root}")
            cache_roots.add(cache_root)

        for dependency_pipeline in pipeline.dependency_pipelines.values():
            cache_roots.update(self._collect_partition_cache_roots(dependency_pipeline))
        return cache_roots

    def _s3_prefix_has_objects(self, s3_uri: str) -> bool:
        bucket, key = require_s3_uri(s3_uri)
        response = self._s3_client.list_objects_v2(Bucket=bucket, Prefix=key, MaxKeys=1)
        return bool(response.get("KeyCount", 0))

    def _build_pipeline_benchmark_contract(self) -> t.Dict[str, t.Any]:
        resource_config = self.training_job_definition.get("ResourceConfig", {})
        algorithm_spec = self.training_job_definition.get("AlgorithmSpecification", {})
        input_channels = {}
        for channel in self.training_job_definition.get("InputDataConfig", []):
            if not isinstance(channel, dict) or not channel.get("ChannelName"):
                continue
            if self._is_partition_cache_channel_name(channel["ChannelName"]):
                continue
            s3_uri = channel.get("DataSource", {}).get("S3DataSource", {}).get("S3Uri")
            if s3_uri:
                input_channels[channel["ChannelName"]] = s3_uri

        output_prefixes = {
            "metadata": self.hyperparameters.get("s3_uri_metadata"),
            "result": self.hyperparameters.get("s3_uri_result_file"),
            "predict_parameters": self.hyperparameters.get(PREDICT_PARAMETERS_ZIP_HYPERPARAMETER),
        }
        try:
            output_prefixes["sagemaker_output"] = self.sagemaker_output_s3_path
        except KeyError:
            logger.debug("Could not resolve SageMaker output prefix for benchmark contract", exc_info=True)
        base_contract = {"input_channels": input_channels} if input_channels else None
        return build_benchmark_contract(
            base_contract=base_contract,
            parameter_s3_uri=self.hyperparameters.get(PREDICT_PARAMETERS_ZIP_HYPERPARAMETER),
            instance_type=resource_config.get("InstanceType"),
            training_image=algorithm_spec.get("TrainingImage"),
            max_threads=getattr(self.algorithm_pipeline.algorithm_pipeline_context, "max_threads", None),
            output_prefixes=output_prefixes,
        )

    def _supports_training_source_manifest(self) -> bool:
        training_image = self.training_job_definition.get("AlgorithmSpecification", {}).get("TrainingImage")
        version = training_image_version(training_image, require_patch=True)
        minimum_versions = {11: (11, 4, 0), 12: (12, 2, 0)}
        return version is not None and version[0] in minimum_versions and version >= minimum_versions[version[0]]

    def _worker_supports_python_projects(self) -> bool:
        if self.training_job_definition.get("HyperParameters", {}).get("s3_uri_custom_jar"):
            # A custom payload supplies its own runtime independently of the image tag.
            return True
        image = self.training_job_definition.get("AlgorithmSpecification", {}).get("TrainingImage")
        return supports_algorithm_python_projects(training_image_version(image, require_patch=True))

    def _check_legacy_worker_stages(self, node: AlgorithmPipeline, target: str) -> None:
        from hotvect.python_project import has_bundled_python_project

        definition = node.algorithm_definition
        if (
            "evaluation" in definition
            and target == "evaluate"
            and not node.algorithm_is_state
            and node._should_predict(True, target=target)
            and node._should_evaluate(True)
        ):
            raise ValueError(
                f"Algorithm-declared evaluation for {node.algorithm_name} requires a v11 Hotvect training image >= 11.6.0"
            )
        if node._uses_prebuilt_parameters():
            return
        if target != "encode-cache" and node.should_train():
            if "project" in definition["training"] or has_bundled_python_project(
                node.algorithm_definition_provider().path
            ):
                raise ValueError(
                    f"Python project training for {node.algorithm_name} requires a v11 Hotvect training image >= 11.6.0"
                )
        for child in node.dependency_pipelines.values():
            self._check_legacy_worker_stages(child, node._target_for_dependency(child, parent_target=target))

    def _fail_if_algorithm_source_would_be_ignored(self) -> None:
        if self.algorithm_pipeline.algorithm_pipeline_context.algorithm_source is None:
            return
        if not self._supports_training_source_manifest():
            training_image = self.training_job_definition.get("AlgorithmSpecification", {}).get("TrainingImage")
            raise ValueError(
                "Composed SageMaker training requires a versioned Hotvect training image >= 11.4.0 on v11 or >= 12.2.0 on v12 "
                "for the training offline-source manifest contract; "
                f"got TrainingImage={training_image!r}."
            )

    def _fail_if_algorithm_overrides_would_be_ignored(self) -> None:
        """Fail fast when the selected SageMaker image predates uploaded algorithm-definition support."""
        hyperparameters = self.training_job_definition.get("HyperParameters")
        if isinstance(hyperparameters, dict) and hyperparameters.get("s3_uri_custom_jar"):
            # Script-mode runs a caller-provided payload (custom.py), which can install a newer Hotvect runtime and
            # honor the effective algorithm definition written to S3, even if the base container image is v9.x.
            return

        algo_spec = self.training_job_definition.get("AlgorithmSpecification")
        training_image = algo_spec.get("TrainingImage") if isinstance(algo_spec, dict) else None
        if not isinstance(training_image, str) or not training_image:
            return

        semver = training_image_version(training_image, require_patch=True)

        if semver is None:
            logger.warning(
                "Training image tag is not a recognized semver; cannot verify whether it honors %s. "
                "If this image predates that support, SageMaker rebuilds may fail. TrainingImage=%r",
                ALGO_DEF_S3_URI_HYPERPARAMETER,
                training_image,
            )
            return

        minimum_supported_version = (10, 43, 7)
        if semver >= minimum_supported_version:
            return

        raise ValueError(
            "Refusing to submit SageMaker job: selected TrainingImage predates the uploaded algorithm-definition "
            "and S3 pipeline-parameters contract. "
            f"TrainingImage={training_image!r} resolves to "
            f"v{semver[0]}.{semver[1]}.{semver[2]}, but SageMaker training images must be >= v10.43.7 or use "
            "script-mode (`s3_uri_custom_jar`)."
        )

    def _fail_if_prediction_output_uri_is_not_s3_for_sagemaker(self) -> None:
        if getattr(self.algorithm_pipeline, "run_target", "evaluate") != "predict":
            return

        prediction_output_uri = self.algorithm_pipeline.prediction_output_uri()
        if not prediction_output_uri.startswith("s3://"):
            raise ValueError(
                "Refusing to submit SageMaker predict job: prediction_spec.output_uri must be an s3:// URI when "
                f"executing on SageMaker, got {prediction_output_uri!r} for {self.algorithm_pipeline.algorithm_name}."
            )

    def run(self) -> CreateTrainingJobResponseTypeDef:
        if self._supports_training_source_manifest():
            self._prepare_algorithm_source_for_sagemaker_execution()
        else:
            _warn_legacy_training_source()
            self._prepare_algorithm_definition_for_sagemaker_execution()
            self._prepare_jar_for_sagemaker_execution()
        self._check_that_mandatory_params_are_present()
        self._upload_effective_training_job_definition()
        logger.debug(f"Final training job params: {json.dumps(self.training_job_definition, indent=2)}")
        return self._create_training_job_with_instance_fallbacks()

    def _create_training_job_with_instance_fallbacks(self) -> CreateTrainingJobResponseTypeDef:
        def before_submit(index):
            if index:
                self._upload_effective_training_job_definition()

        return create_training_job_with_instance_fallbacks(
            self._sagemaker_client,
            self.training_job_definition,
            self._instance_type_fallbacks,
            before_submit=before_submit,
        )

    def _prepare_algorithm_source_for_sagemaker_execution(self) -> None:
        from hotvect.offline.source_manifest import stage_python_projects
        from hotvect.training.execution import walk_pipeline

        pipeline = self.algorithm_pipeline
        context = pipeline.algorithm_pipeline_context
        bindings = stage_python_projects(
            (node.algorithm_definition for _, node in walk_pipeline(pipeline)),
            destination_prefix=join_s3_uri(self.hyperparameters["s3_uri_metadata"], "python-projects"),
            s3_client=self._s3_client,
        )
        effective_definition = self._algorithm_definition_payload_for_remote_rebuild()
        root = DirectAlgorithmSource(
            pipeline.algorithm_jar_path(),
            pipeline.algorithm_name,
            domain_model_jars=tuple(context.additional_jar_files or ()) if context.algorithm_source is None else (),
        )
        source = replace(context.algorithm_source, root=root) if context.algorithm_source is not None else root
        existing_jar_uri = self.hyperparameters.get("s3_uri_algorithm_jar")
        if existing_jar_uri is not None:
            _warn_legacy_training_source()
        staged = stage_offline_algorithm_source(
            source,
            destination_prefix=join_s3_uri(self.hyperparameters["s3_uri_metadata"], "offline-source"),
            s3_client=self._s3_client,
            effective_algorithm_definition=effective_definition,
            python_project_sources=bindings,
            parameter_s3_uri=None,
            algorithm_jar_s3_uri=existing_jar_uri,
            include_encoding_composition=pipeline.should_train() or pipeline.execute_audit,
        )
        self.hyperparameters[OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER] = staged.manifest_s3_uri
        self.hyperparameters.pop("s3_uri_algorithm_jar", None)
        self.hyperparameters.pop(ALGO_DEF_S3_URI_HYPERPARAMETER, None)
        self._upload_effective_algorithm_definition(effective_definition)

    def _algorithm_definition_payload_for_remote_rebuild(self) -> dict:
        pipeline = self.algorithm_pipeline
        definition = serialize_effective_algorithm_definition(pipeline.algorithm_definition)
        image = self.training_job_definition.get("AlgorithmSpecification", {}).get("TrainingImage")
        version = training_image_version(image, require_patch=True)
        if version is not None and version[0] == 12:
            return definition

        legacy_worker = not self._worker_supports_python_projects()
        _encode_worker_training_commands(definition, legacy_worker=legacy_worker)
        if legacy_worker:
            originals = {}
            _legacy_dependency_overrides(pipeline, definition, originals)
            _verify_legacy_dependency_commands(pipeline, definition, originals)
        return definition

    def _prepare_algorithm_definition_for_sagemaker_execution(self):
        algorithm_definition_name = f"{self.algorithm_pipeline.hyperparameter_slug()}-algorithm_definition.json"
        s3_uri_algorithm_definition = f"{self.sagemaker_output_s3_path}/{algorithm_definition_name}"
        definition = self._algorithm_definition_payload_for_remote_rebuild()
        _upload_json_to_s3(definition, s3_uri_algorithm_definition, self._s3_client, fail_fast=True, default=str)
        self._add_s3_uri_algorithm_definition_to_hyperparameters(s3_uri_algorithm_definition)
        self._upload_effective_algorithm_definition(definition)

    def _upload_effective_training_job_definition(self) -> None:
        s3_uri_metadata = self.hyperparameters.get("s3_uri_metadata")
        if not s3_uri_metadata:
            return
        _upload_json_to_s3(
            self.training_job_definition,
            join_s3_uri(s3_uri_metadata, EFFECTIVE_TRAINING_JOB_DEFINITION_BASENAME),
            self._s3_client,
            default=str,
        )

    def _upload_effective_algorithm_definition(self, definition: dict) -> None:
        s3_uri_metadata = self.hyperparameters.get("s3_uri_metadata")
        if not s3_uri_metadata:
            return
        _upload_json_to_s3(
            definition,
            join_s3_uri(s3_uri_metadata, EFFECTIVE_ALGORITHM_DEFINITION_BASENAME),
            self._s3_client,
            default=str,
        )

    def _prepare_jar_for_sagemaker_execution(self):
        """Uploads the jar to s3 and adds its s3 uri to the HyperParameters.

        When a caller already provided `s3_uri_algorithm_jar`, reuse it instead of
        re-uploading the same jar again.
        """
        existing_s3_uri_jar = self.hyperparameters.get("s3_uri_algorithm_jar")
        if existing_s3_uri_jar:
            logger.info(f"Reusing pre-uploaded jar from {existing_s3_uri_jar}")
            return

        algorithm_jar_name: str = self.algorithm_pipeline.algorithm_jar_path().name
        s3_uri_jar = f"{self.sagemaker_output_s3_path}/{algorithm_jar_name}"

        self._upload_jar_to_s3(s3_uri_jar)
        self._add_s3_uri_algorithm_jar_to_hyperparameters(s3_uri_jar)

    def _check_that_mandatory_params_are_present(self):
        missing_parameters = list(filter(lambda x: x not in self.hyperparameters, MANDATORY_PARAMETERS))
        if OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER not in self.hyperparameters:
            if "s3_uri_algorithm_jar" not in self.hyperparameters:
                missing_parameters.append("s3_uri_algorithm_jar")
            if not _has_algorithm_definition(self.hyperparameters):
                missing_parameters.append(ALGO_DEF_S3_URI_HYPERPARAMETER)
        if missing_parameters:
            raise HotvectSagemakerError(f"The following mandatory parameters are missing: {missing_parameters}")

    def _upload_jar_to_s3(self, s3_uri_algorithm_jar: str):
        _upload_file_to_s3(
            str(self.algorithm_pipeline.algorithm_jar_path()),
            s3_uri_algorithm_jar,
            self._s3_client,
            fail_fast=True,
        )
        logger.info(f"Jar uploaded to {s3_uri_algorithm_jar}")

    def _add_s3_uri_algorithm_jar_to_hyperparameters(self, s3_uri_algorithm_jar: str):
        self.hyperparameters["s3_uri_algorithm_jar"] = s3_uri_algorithm_jar

    def _add_s3_uri_algorithm_definition_to_hyperparameters(self, s3_uri_algorithm_definition: str):
        self.hyperparameters[ALGO_DEF_S3_URI_HYPERPARAMETER] = s3_uri_algorithm_definition

    def get_hotvect_result(self) -> t.Dict:
        """Gets the file specified in the HyperParameter `s3_uri_result_file`

        Raises:
            HotvectSagemakerError: If the job didn't complete successfully or if it no execution could be found with
            this TrainingJobName.
        """
        job_description = self.wait_for_sagemaker_job_completion()
        if job_description["TrainingJobStatus"] != "Completed":
            raise HotvectSagemakerError(job_description["FailureReason"])
        return self._download_hotvect_result()

    def _download_hotvect_result(self) -> t.Dict:
        s3_uri_result_file = self.hyperparameters["s3_uri_result_file"]
        s3_uri_parsed = urlparse(s3_uri_result_file)
        s3_result_file_bucket: str = s3_uri_parsed.netloc
        s3_result_file_key: str = s3_uri_parsed.path.lstrip("/")

        with tempfile.NamedTemporaryFile() as temp_file:
            self._s3_client.download_fileobj(Bucket=s3_result_file_bucket, Key=s3_result_file_key, Fileobj=temp_file)
            temp_file.seek(0)
            result = json.load(temp_file)
        return result

    def wait_for_sagemaker_job_completion(self) -> DescribeTrainingJobResponseTypeDef:
        while True:
            job_description = self.get_job_description()
            if job_description["TrainingJobStatus"] != "InProgress":
                return job_description
            logger.debug(f"{self.training_job_name} is {job_description['TrainingJobStatus']}")
            logger.info(f"Job still running. Checking again in {JOB_STATUS_POLLING_WAIT_IN_SECS} seconds.")
            time.sleep(JOB_STATUS_POLLING_WAIT_IN_SECS)

    def get_job_description(self) -> DescribeTrainingJobResponseTypeDef:
        try:
            return self._sagemaker_client.describe_training_job(TrainingJobName=self.training_job_name)
        except ClientError:
            raise HotvectSagemakerError(
                f"Couldn't retrieve the job {self.training_job_name}. Are you sure the job was created/run?"
            )


class OneShotSagemakerExecutor:
    """Submit an already-materialized one-shot job without rebuilding an AlgorithmPipeline."""

    _normalize_instance_type_preferences = SagemakerTrainingExecutor._normalize_instance_type_preferences

    def __init__(
        self,
        *,
        training_job_definition: t.Dict[str, t.Any],
        output_slug: str,
        role_arn_to_assume: t.Optional[str] = None,
    ) -> None:
        self.training_job_definition = copy.deepcopy(training_job_definition)
        self._instance_type_fallbacks = self._normalize_instance_type_preferences()
        session = aws_session(role_arn=role_arn_to_assume)
        try:
            self._s3_client: S3Client = session.client("s3")
            self._sagemaker_client: SageMakerClient = session.client("sagemaker")
        except NoRegionError as error:
            raise ValueError(
                "AWS region is not configured. Set `AWS_DEFAULT_REGION` (or `AWS_REGION`), "
                "or configure a default region in your AWS profile (e.g. in ~/.aws/config)."
            ) from error

        output_prefix = join_s3_uri(
            self.training_job_definition["OutputDataConfig"]["S3OutputPath"],
            self.training_job_name,
            output_slug,
        )
        hyperparameters = self.training_job_definition.setdefault("HyperParameters", {})
        hyperparameters["s3_uri_result_file"] = join_s3_uri(output_prefix, "result.json")
        hyperparameters["s3_uri_metadata"] = join_s3_uri(output_prefix, "metadata")
        hyperparameters["s3_uri_python_log_file"] = join_s3_uri(output_prefix, "hotvect_python.log")

    @property
    def training_job_name(self) -> str:
        return self.training_job_definition["TrainingJobName"]

    @property
    def hyperparameters(self) -> t.Dict[str, str]:
        return self.training_job_definition["HyperParameters"]

    @property
    def sagemaker_output_s3_path(self) -> str:
        return join_s3_uri(
            self.training_job_definition["OutputDataConfig"]["S3OutputPath"],
            self.training_job_name,
        )

    @property
    def s3_client(self) -> S3Client:
        return self._s3_client

    def run(self) -> CreateTrainingJobResponseTypeDef:
        return self._create_training_job_with_instance_fallbacks()

    def _create_training_job_with_instance_fallbacks(self) -> CreateTrainingJobResponseTypeDef:
        def before_submit(index):
            if HOTVECT_INSTANCE_TYPE_HYPERPARAMETER in self.hyperparameters:
                self.hyperparameters[HOTVECT_INSTANCE_TYPE_HYPERPARAMETER] = self.training_job_definition[
                    "ResourceConfig"
                ]["InstanceType"]
            self._upload_effective_training_job_definition()

        return create_training_job_with_instance_fallbacks(
            self._sagemaker_client,
            self.training_job_definition,
            self._instance_type_fallbacks,
            before_submit=before_submit,
        )

    def _upload_effective_training_job_definition(self) -> None:
        _upload_json_to_s3(
            self.training_job_definition,
            join_s3_uri(self.hyperparameters["s3_uri_metadata"], EFFECTIVE_TRAINING_JOB_DEFINITION_BASENAME),
            self._s3_client,
            fail_fast=True,
            default=str,
        )

    def build_submission_manifest(self, submission_response: CreateTrainingJobResponseTypeDef) -> t.Dict[str, t.Any]:
        return {
            "training_job_name": self.training_job_name,
            "training_job_arn": submission_response.get("TrainingJobArn"),
            "submission_status": "submitted",
            "sagemaker_output_s3_path": self.sagemaker_output_s3_path,
            "s3_uri_result_file": self.hyperparameters["s3_uri_result_file"],
            "s3_uri_metadata": self.hyperparameters["s3_uri_metadata"],
            "offline_source_manifest_s3_uri": self.hyperparameters.get(OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER),
        }


class SagemakerAlgorithmPipelineRebuilder:
    """Rebuilds the AlgorithmPipeline based on the Sagemaker training environment.

    It works by taking values sent in the HyperParameters and using them to reconstruct the
    AlgorithmPipeline from which the execution was launched. The source manifest carries the root JAR,
    full effective definition, and dependency source. Deprecated separate root artifact fields are
    accepted with a warning for existing callers.

    After the execution is finished, the result file will be written to `s3_uri_result_file` so the local
    Hotvect that triggered the job can retrieve and analyze the results asynchronously.
    """

    def __init__(self):
        from sagemaker_training.environment import Environment

        self.sagemaker_env: "Environment" = Environment()
        self._s3_client: S3Client = boto3.client("s3")

        self.algorithm_pipeline: t.Optional[AlgorithmPipeline] = None

    def rebuild_pipeline_and_run(self) -> None:
        logging.getLogger().setLevel(self.sagemaker_env.log_level)
        try:
            self._check_mandatory_parameters()
            self.algorithm_pipeline = self.rebuild_algorithm_pipeline()
            self._check_parameter_publication_is_supported()
            # Materialize inside run_all so the parameter metadata recorded in result.json and in the
            # uploaded metadata directory names the package we are about to publish.
            result = self.algorithm_pipeline.run_all(
                clean=False,
                materialize_parameter_package=True if self._publishes_predict_parameters() else None,
            )
            self._add_sagemaker_metadata_to_result_file()
            self._upload_metadata_to_s3()
            self._maybe_upload_predict_parameters_zip()
            self._save_result_file_to_s3()
            logger.info(f"Evaluation: {result['evaluate']}")
        except (Exception, SystemExit):
            self._upload_metadata_to_s3()
            traceback_ = traceback.format_exc()
            self._write_failure_reason_and_exit(traceback_)

    def _publishes_predict_parameters(self) -> bool:
        hyperparameters = self.sagemaker_env.hyperparameters
        return bool(hyperparameters.get(PREDICT_PARAMETERS_ZIP_HYPERPARAMETER)) or bool(
            hyperparameters.get(SHOULD_UPDATE_EMS_PARAMETER_HYPERPARAMETER)
        )

    def _check_parameter_publication_is_supported(self) -> None:
        if (
            self.algorithm_pipeline.algorithm_pipeline_context.training_execution is not None
            and self._publishes_predict_parameters()
        ):
            raise ValueError("Planned training publishes per output; combined ZIP/EMS publication is not allowed")
        run_target = getattr(self.algorithm_pipeline, "run_target", "evaluate")
        if run_target == "encode-cache" and self._publishes_predict_parameters():
            raise ValueError(
                "Publishing predict parameters is not supported with run target 'encode-cache', because that "
                "target skips training and therefore never produces a complete predict parameter package. "
                "Run a target that trains the algorithm, or drop the parameter publication hyperparameters."
            )

    def _upload_metadata_to_s3(self) -> None:
        """
        Upload metadata for the entire pipeline run.

        Dependency pipelines can store their metadata outside the top-level pipeline's metadata directory.
        Upload dependency metadata as well so failures are debuggable from S3 without relying solely on
        CloudWatch logs.
        """
        if not self.algorithm_pipeline:
            return

        s3_uri_metadata = self.sagemaker_env.hyperparameters["s3_uri_metadata"].rstrip("/")

        try:
            _upload_directory_to_s3(self.algorithm_pipeline.metadata_path(), s3_uri_metadata, self._s3_client)
        except Exception:
            logger.exception("Failed to upload top-level metadata to %s", s3_uri_metadata)

        try:
            for dep in _collect_dependency_pipelines(self.algorithm_pipeline):
                dep_target = f"{s3_uri_metadata}/deps/{dep.hyperparameter_slug()}"
                _upload_directory_to_s3(dep.metadata_path(), dep_target, self._s3_client)
        except Exception:
            logger.exception("Failed to upload dependency metadata to %s", s3_uri_metadata)

    def _add_sagemaker_metadata_to_result_file(self) -> None:
        if self.algorithm_pipeline is None:
            raise RuntimeError("Cannot add SageMaker metadata before rebuilding the algorithm pipeline.")

        result_path = Path(self.algorithm_pipeline.metadata_path()).joinpath("result.json")
        result = json.loads(result_path.read_text())
        if not isinstance(result, dict):
            raise ValueError(f"Expected result.json to contain an object: {result_path}")

        result["sagemaker_training_job_name"] = self.sagemaker_env.job_name
        result["s3_uri_result_file"] = self.sagemaker_env.hyperparameters["s3_uri_result_file"]
        artifacts = result.get("evaluate", {}).get("outcome_artifacts")
        if artifacts:
            output = Path(self.sagemaker_env.output_data_dir).resolve()
            result["evaluate"]["outcome_artifacts"] = {
                name: Path(path).relative_to(output).as_posix() for name, path in artifacts.items()
            }
        parameters = self._retain_unpublished_parameters()
        if parameters:
            result["job_parameter_packages"] = parameters
        result_path.write_text(json.dumps(result, indent=2, sort_keys=True) + "\n")

    def _retain_unpublished_parameters(self) -> dict[str, str]:
        """Keep read-only-store outputs in SageMaker's output.tar.gz, not the final store."""
        execution = self.algorithm_pipeline.algorithm_pipeline_context.training_execution
        if execution is None:
            return {}
        retained = {}
        for path, produced in execution.plan.produce.items():
            pipeline = execution.pipelines[path]
            if produced.publish or execution.reuses(pipeline):
                continue
            if path != execution.plan.root:
                parent, name = path.rsplit("/", 1)
                if name not in execution.pipelines[parent].shared_dependencies:
                    continue  # Private children are bundled in their owner's ZIP.
            source = Path(pipeline.materialize_predict_parameter_package())
            relative = Path("parameters") / pipeline.algorithm_name / pipeline.algorithm_version / source.name
            destination = Path(self.sagemaker_env.output_data_dir) / relative
            destination.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, destination)
            retained[path] = relative.as_posix()
        return retained

    def _check_mandatory_parameters(self):
        parameters = self.sagemaker_env.hyperparameters
        missing_parameters = [key for key in MANDATORY_PARAMETERS if key not in parameters]
        mode_parameters = (
            ["schedule_target", "produce", "parameter_store", "data_environment"]
            if "schedule_target" in parameters
            else [ALGO_PIPELINE_S3_URI_HYPERPARAMETER]
        )
        missing_parameters.extend(key for key in mode_parameters if key not in parameters)
        if OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER not in parameters:
            if "s3_uri_algorithm_jar" not in parameters:
                missing_parameters.append("s3_uri_algorithm_jar")
        elif "s3_uri_algorithm_jar" in parameters or ALGO_DEF_S3_URI_HYPERPARAMETER in parameters:
            raise ValueError(
                "Use the source manifest alone; do not combine it with deprecated root artifact hyperparameters"
            )
        if missing_parameters:
            raise KeyError(f"The following mandatory parameters are missing: {missing_parameters}")

    def rebuild_algorithm_pipeline(self) -> AlgorithmPipeline:
        parameters = self.sagemaker_env.hyperparameters
        scheduled = "schedule_target" in parameters
        pipeline_payload = {} if scheduled else self._load_algorithm_pipeline_hyperparameter()
        context = {
            **(
                {
                    "jvm_options": ["-XX:MaxRAMPercentage=80.0"],
                    "domain_model_jar_s3_uris": parameters.get("domain_model_jar_s3_uris", []),
                }
                if scheduled
                else {}
            ),
            **pipeline_payload.get("context", {}),
        }
        if OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER in parameters:
            source_directory = Path(self._get_metadata_dir()) / "offline-source"
            source = materialize_offline_algorithm_source(
                parameters[OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER],
                scratch=source_directory,
                s3_client=self._s3_client,
            )
            root = source if isinstance(source, DirectAlgorithmSource) else source.root
            if root is None:
                raise ValueError("A training source manifest requires an explicit root")
            if root.parameter_path is not None:
                raise ValueError("A training root must not bind pre-trained parameters")
            algorithm_definition = parse_effective_algorithm_definition_payload(
                json.loads(Path(root.algorithm_definition_arg).read_text())
            )
            algorithm_jar_local_path = root.algorithm_jar_path
            manifest = json.loads((source_directory / "manifest.json").read_text())
            manifest_source = manifest["source"]
            root_descriptor = manifest_source if isinstance(source, DirectAlgorithmSource) else manifest_source["root"]
            s3_uri_algorithm_jar = root_descriptor["algorithm_jar_s3_uri"]
            algorithm_pipeline_context = self._rebuild_algorithm_pipeline_context(
                algorithm_jar_local_path, context
            )._replace(
                algorithm_source=None if isinstance(source, DirectAlgorithmSource) else replace(source, root=None),
                additional_jar_files=list(root.domain_model_jars),
                python_project_sources=manifest.get("python_project_sources"),
            )
        else:
            _warn_legacy_training_source()
            s3_uri_algorithm_jar = parameters["s3_uri_algorithm_jar"]
            algorithm_jar_local_path = s3_uri_algorithm_jar.split("/")[-1]
            self._download_algorithm_jar(algorithm_jar_local_path, s3_uri_algorithm_jar)
            algorithm_definition = (
                parameters["schedule_target"]["algorithm"].split("@", 1)[0]
                if scheduled
                else self._get_algorithm_definition(algorithm_jar_local_path)
            )
            algorithm_pipeline_context = self._rebuild_algorithm_pipeline_context(algorithm_jar_local_path, context)
        if "outcome_evaluation" in pipeline_payload:
            from hotvect.offline.task import FixedCompositionSource, OutcomeEvaluation

            selection = pipeline_payload["outcome_evaluation"]
            generator = materialize_offline_algorithm_source(
                selection["manifest"],
                scratch=Path(self._get_metadata_dir()) / "outcome-generator",
                s3_client=self._s3_client,
            )
            if not isinstance(generator, FixedCompositionSource):
                raise ValueError("Outcome generator manifest requires a fixed composition")
            algorithm_pipeline_context = algorithm_pipeline_context._replace(
                outcome_evaluation=OutcomeEvaluation(
                    generator,
                    selection["reward_function"],
                    selection["format"],
                    Path(self.sagemaker_env.output_data_dir) / "outcome-evaluation",
                )
            )
        if scheduled:
            target = parameters["schedule_target"]
            algorithm_pipeline_params = {
                "training_cutoff_time": target["training_cutoff_time"],
                "parameter_version": None,
                "run_target": "parameters",
                "data_environment": parameters["data_environment"],
                "execute_performance_test": False,
                "encode_test_data": False,
                "execute_audit": False,
                "ran_at": None,
            }
        else:
            algorithm_pipeline_params = pipeline_payload["params"]
        if scheduled or "execution_plan" in pipeline_payload:
            shared_jars = {}
            downloaded = {s3_uri_algorithm_jar: Path(algorithm_jar_local_path).resolve()}
            shared_artifacts = (
                parameters.get("shared_algorithm_jar_s3_uris", {})
                if scheduled
                else pipeline_payload["execution_plan"]["shared_artifacts"]
            )
            for index, (identity, uri) in enumerate(shared_artifacts.items()):
                if uri not in downloaded:
                    destination = Path(algorithm_jar_local_path).resolve().parent / "shared-algorithms" / f"{index}.jar"
                    destination.parent.mkdir(exist_ok=True)
                    self._download_algorithm_jar(str(destination), uri)
                    downloaded[uri] = destination
                shared_jars[identity] = downloaded[uri]
            algorithm_pipeline_context = algorithm_pipeline_context._replace(shared_algorithm_jars=shared_jars)
        logger.info("Algorithm pipeline params: " + json.dumps(algorithm_pipeline_params))
        algorithm_pipeline = AlgorithmPipeline(
            algorithm_pipeline_context=algorithm_pipeline_context,
            # Scheduled invocations derive definitions from the package, including private-child overrides.
            algorithm_definition=algorithm_definition,
            training_cutoff_time=instant(algorithm_pipeline_params["training_cutoff_time"]),
            # TODO: support other evaluation functions.
            evaluation_func=evaluation.standard_evaluation,
            hyperparameter_version=None,
            parameter_version=algorithm_pipeline_params["parameter_version"],
            execute_performance_test=algorithm_pipeline_params["execute_performance_test"],
            encode_test_data=algorithm_pipeline_params["encode_test_data"],
            execute_audit=algorithm_pipeline_params["execute_audit"],
            run_target=algorithm_pipeline_params["run_target"],
            data_environment=algorithm_pipeline_params["data_environment"],
            ran_at=algorithm_pipeline_params["ran_at"],
            encode_partition_dates_by_algorithm=(
                {
                    algorithm_name: [datetime.date.fromisoformat(raw_date) for raw_date in partition_dates]
                    for algorithm_name, partition_dates in algorithm_pipeline_params[
                        "encode_partition_dates_by_algorithm"
                    ].items()
                }
                if "encode_partition_dates_by_algorithm" in algorithm_pipeline_params
                else None
            ),
        )
        if scheduled or "execution_plan" in pipeline_payload:
            from hotvect.training.execution import (
                TrainingExecution,
                TrainingJobPlan,
                rebuild_scheduled_plan,
                walk_pipeline,
            )
            from hotvect.training.sources import CommittedInputs

            if scheduled:
                algorithm_pipeline, plan = rebuild_scheduled_plan(
                    algorithm_pipeline,
                    parameters,
                    self.sagemaker_env.job_name,
                    CommittedInputs(self._s3_client, data_environment=algorithm_pipeline.data_environment),
                )
                channels = plan.committed_input_channels()
                mounted = self.sagemaker_env.channel_input_dirs
                if "hotvect-parameters" in mounted:
                    channels["hotvect-parameters"] = plan.parameter_store.rstrip("/") + "/"
                channel_paths = {uri: Path(mounted[name]) for name, uri in channels.items()}
                for _, node in walk_pipeline(algorithm_pipeline, plan.root):
                    node.algorithm_pipeline_context = node.algorithm_pipeline_context._replace(
                        input_data_channels=channel_paths
                    )
                algorithm_pipeline.run_target = plan.target(plan.root)
            else:
                plan = TrainingJobPlan.from_dict(pipeline_payload["execution_plan"])
            algorithm_pipeline_context = algorithm_pipeline.algorithm_pipeline_context
            store = plan.mounted_parameter_store(
                self._s3_client,
                algorithm_pipeline_context.input_data_channels or {},
                Path(tempfile.mkdtemp(prefix="hotvect-parameters-")),
            )
            register_output = None
            if "ems_uri" in parameters:
                from hotvect.experiment_management import ExperimentManagementClient, SecretsManagerAuth
                from hotvect.schedule.aws import EmsOutputRegistrar

                register_output = EmsOutputRegistrar(
                    ExperimentManagementClient(
                        base_url=parameters["ems_uri"],
                        auth=SecretsManagerAuth(parameters["ems_token_secret_id"]),
                    )
                )
            TrainingExecution(
                algorithm_pipeline,
                plan,
                store,
                register_output=register_output,
            )
        return algorithm_pipeline

    def _load_algorithm_pipeline_hyperparameter(self) -> t.Dict[str, t.Dict[str, t.Any]]:
        pipeline_s3_uri = self.sagemaker_env.hyperparameters.get(ALGO_PIPELINE_S3_URI_HYPERPARAMETER)
        if not pipeline_s3_uri:
            raise KeyError(f"Missing {ALGO_PIPELINE_S3_URI_HYPERPARAMETER}.")
        payload = download_json_from_s3(pipeline_s3_uri, self._s3_client)
        if not isinstance(payload, dict):
            raise ValueError(
                f"Expected {ALGO_PIPELINE_S3_URI_HYPERPARAMETER} to contain a JSON object, " f"got {type(payload)!r}"
            )
        if "params" not in payload or not set(payload) <= {"params", "context", "execution_plan", "outcome_evaluation"}:
            raise ValueError(
                f"Expected {ALGO_PIPELINE_S3_URI_HYPERPARAMETER} to contain params and optional context, "
                "execution_plan or outcome_evaluation, "
                f"got {sorted(payload)}"
            )
        for field_name in payload:
            if not isinstance(payload[field_name], dict):
                raise ValueError(
                    f"Expected {ALGO_PIPELINE_S3_URI_HYPERPARAMETER}.{field_name} to be a JSON object, "
                    f"got {type(payload[field_name])!r}"
                )
        return payload

    def _get_algorithm_definition(self, algorithm_jar_local_path):
        s3_uri_algorithm_definition = self.sagemaker_env.hyperparameters.get(ALGO_DEF_S3_URI_HYPERPARAMETER)
        if not s3_uri_algorithm_definition:
            raise KeyError(f"Missing algorithm definition. Provide {ALGO_DEF_S3_URI_HYPERPARAMETER}.")

        algorithm_definition = self._download_algorithm_definition(s3_uri_algorithm_definition)
        logger.info(
            "Effective algorithm definition loaded from s3_uri_algorithm_definition: "
            + json.dumps(algorithm_definition)
        )
        return algorithm_definition

    def _download_algorithm_jar(self, algorithm_jar, s3_uri_algorithm_jar):
        s3_uri_algorithm_jar_parsed = urlparse(s3_uri_algorithm_jar)
        s3_algorithm_jar_bucket: str = s3_uri_algorithm_jar_parsed.netloc
        s3_algorithm_jar_key: str = s3_uri_algorithm_jar_parsed.path.lstrip("/")
        self._s3_client.download_file(Bucket=s3_algorithm_jar_bucket, Key=s3_algorithm_jar_key, Filename=algorithm_jar)

    def _download_algorithm_definition(self, s3_uri_algorithm_definition: str) -> t.Dict[str, t.Any]:
        return parse_effective_algorithm_definition_payload(
            download_json_from_s3(s3_uri_algorithm_definition, self._s3_client)
        )

    def _rebuild_algorithm_pipeline_context(
        self,
        algorithm_jar_path,
        context_in_hyperparameters: t.Dict[str, t.Any],
    ) -> AlgorithmPipelineContext:
        metadata_dir = self._get_metadata_dir()
        output_dir = self._get_output_dir()

        data_base_path = Path(self.sagemaker_env.input_dir).joinpath("data")

        metadata_base_path = Path(metadata_dir).joinpath("meta")
        output_data_base_path = Path(output_dir)
        metadata_base_path.mkdir(parents=True, exist_ok=True)
        output_data_base_path.mkdir(parents=True, exist_ok=True)

        logger.info(f"Algorithm context got from Hyperparameters: {json.dumps(context_in_hyperparameters, indent=2)}")
        jvm_options = normalize_pipeline_jvm_options(context_in_hyperparameters.get("jvm_options"))
        partition_cache_base_paths = self._rebuild_partition_cache_base_paths(
            data_base_path,
            context_in_hyperparameters.get("partition_cache_channels"),
        )
        domain_jars = []
        for index, uri in enumerate(context_in_hyperparameters.get("domain_model_jar_s3_uris", [])):
            destination = metadata_base_path / f"domain-model-{index}.jar"
            self._download_algorithm_jar(str(destination), uri)
            domain_jars.append(destination)
        algorithm_pipeline_context = AlgorithmPipelineContext(
            algorithm_jar_path=Path(algorithm_jar_path),
            # State source inputs should be resolved from SageMaker input channels.
            # This matches how train/test data is mounted under /opt/ml/input/data/{ChannelName}.
            state_source_base_path=data_base_path,
            data_base_path=data_base_path,
            metadata_base_path=metadata_base_path,
            output_base_path=output_data_base_path,
            jvm_options=jvm_options,
            max_threads=context_in_hyperparameters.get("max_threads"),
            queue_length=context_in_hyperparameters.get("queue_length"),
            read_queue_length=context_in_hyperparameters.get("read_queue_length"),
            write_queue_length=context_in_hyperparameters.get("write_queue_length"),
            batch_size=context_in_hyperparameters.get("batch_size"),
            additional_jar_files=domain_jars,
            benchmark_contract=context_in_hyperparameters.get("benchmark_contract"),
            partition_cache_base_paths=partition_cache_base_paths or None,
            input_data_channels={
                uri: data_base_path / name
                for uri, name in context_in_hyperparameters.get("input_data_channels", {}).items()
            }
            or None,
        )
        return algorithm_pipeline_context

    @staticmethod
    def _rebuild_partition_cache_base_paths(
        data_base_path: Path,
        partition_cache_channels: t.Any,
    ) -> t.Dict[str, Path]:
        if partition_cache_channels is None:
            return {}
        if not isinstance(partition_cache_channels, dict):
            raise ValueError("partition_cache_channels must be a mapping of cache root to SageMaker channel name")
        if not partition_cache_channels:
            return {}

        partition_cache_base_paths = {}
        for cache_root, channel_name in partition_cache_channels.items():
            if not isinstance(cache_root, str) or not isinstance(channel_name, str):
                raise ValueError("partition_cache_channels must map string cache roots to string channel names")
            channel_path = data_base_path / channel_name
            if not channel_path.exists():
                raise FileNotFoundError(
                    f"Partition cache channel {channel_name} for {cache_root} was not mounted at {channel_path}"
                )
            partition_cache_base_paths[cache_root] = channel_path
        return partition_cache_base_paths

    def _get_metadata_dir(self) -> str:
        if _get_bool_from_env_variable(SAGEMAKER_TAR_INCLUDE_METADATA_ENV_VARIABLE, False):
            return self.sagemaker_env.output_data_dir
        logger.info(
            f"{SAGEMAKER_TAR_INCLUDE_METADATA_ENV_VARIABLE} env variable was set to a falsy value. "
            "Metadata will not be included in output.tar.gz."
        )
        return "/tmp/"

    def _get_output_dir(self) -> str:
        if _get_bool_from_env_variable(SAGEMAKER_TAR_INCLUDE_OUTPUT_ENV_VARIABLE, False):
            return self.sagemaker_env.output_data_dir
        logger.info(
            f"{SAGEMAKER_TAR_INCLUDE_OUTPUT_ENV_VARIABLE} env variable was set to a falsy value. "
            "Output artifacts will not be included in output.tar.gz."
        )
        return "/tmp/output"

    def _save_result_file_to_s3(self):
        _upload_file_to_s3(
            str(Path(self.algorithm_pipeline.metadata_path()).joinpath("result.json")),
            self.sagemaker_env.hyperparameters["s3_uri_result_file"],
            self._s3_client,
            fail_fast=True,
        )
        logger.info(f"result.json saved to {self.sagemaker_env.hyperparameters['s3_uri_result_file']}")

    def _maybe_upload_predict_parameters_zip(self) -> None:
        s3_uri = self.sagemaker_env.hyperparameters.get(PREDICT_PARAMETERS_ZIP_HYPERPARAMETER)
        if not s3_uri:
            return
        local_zip = self.algorithm_pipeline.materialize_predict_parameter_package()
        if not os.path.isfile(local_zip):
            raise FileNotFoundError(
                f"Predict parameters ZIP was advertised for upload to {s3_uri}, but no local ZIP exists at {local_zip}"
            )
        _upload_file_to_s3(local_zip, s3_uri, self._s3_client, fail_fast=True)

    def _write_failure_reason_and_exit(self, traceback_: str):
        """Write traceback message to the SageMaker defined output file.

        In case of failure sagemaker will display the text written to the file as FailureReason.
        Ref: https://docs.aws.amazon.com/sagemaker/latest/dg/your-algorithms-training-algo-output.html

        This message could be anything but as the argument suggests, a very useful thing is to include
        the error traceback there.
        """
        failure_file_path = Path(self.sagemaker_env.output_dir).joinpath("failure")
        with open(failure_file_path, "w") as f:
            logger.error(traceback_)
            logger.info(f"Writing error reason to {failure_file_path}")
            f.write(traceback_)

        if failure_file_path.exists():
            _upload_file_to_s3(
                str(failure_file_path),
                self.sagemaker_env.hyperparameters["s3_uri_python_log_file"],
                self._s3_client,
                fail_fast=False,
            )
        else:
            logger.error(f"Failed to create the failure file at {failure_file_path}")

        exit(1)


def _collect_dependency_pipelines(pipeline: "AlgorithmPipeline") -> t.List["AlgorithmPipeline"]:
    ret: t.List["AlgorithmPipeline"] = []
    visited: t.Set[int] = set()

    def _walk(node: "AlgorithmPipeline") -> None:
        node_id = id(node)
        if node_id in visited:
            return
        visited.add(node_id)
        for child in (node.dependency_pipelines or {}).values():
            ret.append(child)
            _walk(child)

    _walk(pipeline)
    return ret


def _get_bool_from_env_variable(env_variable: str, default: bool):
    if env_variable not in os.environ:
        return default
    value = os.getenv(env_variable)
    if not value or value.lower() in ["0", "false"]:
        return False
    return True


def _has_algorithm_definition(hyperparameters: t.Dict[str, str]) -> bool:
    return ALGO_DEF_S3_URI_HYPERPARAMETER in hyperparameters
