"""Package transport and deployment execution profiles."""

from hotvect.offline.source_manifest import OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER
from hotvect.sagemaker.config import algorithm_job_definition, merge_job_definitions, preferred_instance_types


def validate_scheduled_job_definition(job):
    """Reject settings that replace Hotvect's invocation transport."""
    preferred_instance_types(job)
    conflicts = ["TrainingJobName"] if "TrainingJobName" in job else []
    managed_parameters = {
        OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER,
        "schedule_target",
        "slot_evaluation_target",
        "produce",
        "parameter_store",
        "data_environment",
        "initial_training",
        "training_root",
        "s3_uri_result_file",
        "s3_uri_metadata",
        "s3_uri_python_log_file",
        "shared_algorithm_jar_s3_uris",
        "ems_uri",
        "ems_token_secret_id",
    }
    conflicts.extend(f"HyperParameters.{key}" for key in managed_parameters & job.get("HyperParameters", {}).keys())
    if job.get("AlgorithmSpecification", {}).get("TrainingInputMode", "FastFile") != "FastFile":
        conflicts.append("AlgorithmSpecification.TrainingInputMode")
    for key in ("SAGEMAKER_TAR_INCLUDE_METADATA", "SAGEMAKER_TAR_INCLUDE_OUTPUT"):
        if job.get("Environment", {}).get(key, "False") != "False":
            conflicts.append(f"Environment.{key}")
    conflicts.extend(f"Tags.{tag['Key']}" for tag in job.get("Tags", []) if tag["Key"] in {"application", "component"})
    if conflicts:
        raise ValueError(f"Cannot override Hotvect-managed job fields: {', '.join(sorted(conflicts))}")


def training_execution_profile(algorithm, definition, *, schedule_job_definition, job_override):
    identity = f"{algorithm.algorithm_name}@{algorithm.algorithm_version}"
    if "sagemaker_execution_parameters" in definition:
        raise ValueError(
            f"Algorithm {identity} uses removed sagemaker_execution_parameters; "
            "declare sagemaker_training_job_definition instead"
        )
    job = merge_job_definitions(algorithm_job_definition(definition), schedule_job_definition, job_override)
    validate_scheduled_job_definition(job)
    algorithm_specification = job.setdefault("AlgorithmSpecification", {})
    if not algorithm_specification.get("TrainingImage"):
        raise ValueError(f"Algorithm {identity} requires training_container or a configured TrainingImage override")
    algorithm_specification.setdefault("TrainingInputMode", "FastFile")
    resources = job.setdefault("ResourceConfig", {})
    preferred = preferred_instance_types(job)
    resources.setdefault("InstanceType", preferred[0] if preferred else "ml.m5.12xlarge")
    resources.setdefault("InstanceCount", 1)
    resources.setdefault("VolumeSizeInGB", 100)
    if resources["InstanceCount"] != 1:
        raise ValueError("Planned training requires instance_count=1; distributed ownership is not supported")
    stopping = job.setdefault("StoppingCondition", {})
    stopping.setdefault("MaxRuntimeInSeconds", 21000)
    return {"job_definition": job}
