"""SageMaker CLI arguments and one-shot submission."""

import argparse
import copy
import json
import logging
import shlex
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from botocore.exceptions import ClientError

from hotvect.offline.source_manifest import (
    StagedLegacyOneShotSource,
    StagedOfflineAlgorithmSource,
    stage_legacy_one_shot_source,
    stage_offline_algorithm_source,
    stage_python_projects,
)
from hotvect.offline.task import (
    DirectAlgorithmSource,
    EmsHistorySource,
    EmsSnapshotSource,
    FixedCompositionSource,
    OfflineAlgorithmSource,
)
from hotvect.sagemaker.config import (
    apply_cli_sagemaker_job_overrides,
    build_training_job_definition,
    resolve_template_path,
    resolve_training_image,
)
from hotvect.sagemaker.contracts import (
    ALGORITHM_EVALUATION_TASK,
    OneShotSagemakerHyperparameters,
    ParallelExecutionConfig,
    TaskOutputConfig,
    build_one_shot_effective_algorithm_definition,
    resolve_one_shot_image_protocol,
)
from hotvect.sagemaker.job_name import build_one_shot_training_job_name
from hotvect.sagemaker.parallel_oneshot import (
    build_parallel_manifest,
    build_parallel_submission_state,
    build_parallel_worker_plans,
    build_submission_pointer,
    create_session,
    list_source_objects,
    load_parallel_manifest_for_dest,
    load_parallel_submission_state_for_dest,
    managed_manifest_uri,
    managed_status_uri,
    managed_submission_state_uri,
    normalize_s3_prefix_uri,
    parallel_submission_pointer_uri,
    put_json_to_s3,
    validate_parallel_dest_path_is_empty,
    verify_parallel_manifest,
    wait_for_parallel_manifest,
)
from hotvect.utils import generate_runid

logger = logging.getLogger(__name__)

_SOURCE_PREFLIGHT_ACCESS_DENIED_CODES = {"AccessDenied", "AccessDeniedException", "AllAccessDisabled", "403"}


def _require_s3_dest_path(dest_path: str | None) -> str:
    if not dest_path:
        raise ValueError("--dest-path is required for parallel SageMaker one-shot execution")
    if not str(dest_path).startswith("s3://"):
        raise ValueError("--dest-path must be an s3:// prefix for parallel SageMaker one-shot execution")
    return dest_path


def _parallel_verify_command(command_name: str, args: argparse.Namespace) -> str:
    parts = [
        "hv",
        command_name,
        "--sagemaker",
        "--verify",
        "--dest-path",
        shlex.quote(str(args.dest_path)),
        "--s3-output-base",
        shlex.quote(str(args.s3_output_base)),
    ]
    if getattr(args, "assume_role_arn", None):
        parts.extend(["--assume-role-arn", shlex.quote(str(args.assume_role_arn))])
    return " ".join(parts)


def _parallel_kind_short(task_kind_short: str, shard_index: int) -> str:
    return f"{task_kind_short[:4]}s{shard_index:02d}"


def _nested_get(mapping: dict[str, Any], *keys: str) -> Any:
    current: Any = mapping
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _validate_parallel_one_shot_output_contract(
    *,
    task: str,
    args: argparse.Namespace,
    effective_algorithm_definition: dict[str, Any],
) -> None:
    ordered_sources: list[str] = []

    if task in {"predict", "audit", "encode"} and getattr(args, "ordered", False):
        ordered_sources.append("CLI --ordered")

    if task == "predict":
        if _nested_get(effective_algorithm_definition, "hotvect_execution_parameters", "predict", "ordered") is True:
            ordered_sources.append("effective algorithm definition hotvect_execution_parameters.predict.ordered=true")
    elif task == "audit":
        if _nested_get(effective_algorithm_definition, "hotvect_execution_parameters", "audit", "ordered") is True:
            ordered_sources.append("effective algorithm definition hotvect_execution_parameters.audit.ordered=true")
    elif task == "encode":
        encode_ordering = _nested_get(effective_algorithm_definition, "train_decoder_parameters", "ordering")
        if isinstance(encode_ordering, str) and encode_ordering.lower() == "ordered":
            ordered_sources.append("effective algorithm definition train_decoder_parameters.ordering='ordered'")

    if ordered_sources:
        raise ValueError(
            "Parallel SageMaker one-shot requires unordered output, but ordered output was requested via: "
            + "; ".join(ordered_sources)
        )


def _best_effort_validate_parallel_source_prefix(*, s3_client, source_s3_uri: str) -> dict[str, Any]:
    try:
        source_objects = list_source_objects(s3_client, source_s3_uri)
    except ClientError as exc:
        error = exc.response.get("Error", {})
        error_code = str(error.get("Code", ""))
        if error_code in _SOURCE_PREFLIGHT_ACCESS_DENIED_CODES:
            logger.warning(
                "Skipping parallel source-prefix validation because listing %s is not permitted (%s). "
                "SageMaker shard jobs will validate the source at runtime.",
                source_s3_uri,
                error_code,
            )
            return {"status": "skipped", "reason": "access_denied", "error_code": error_code}
        raise

    source_total_bytes = sum(source_object.size for source_object in source_objects)
    logger.info(
        "Validated parallel source prefix %s: %d usable source files, %d bytes",
        source_s3_uri,
        len(source_objects),
        source_total_bytes,
    )
    return {
        "status": "validated",
        "source_object_count": len(source_objects),
        "source_total_bytes": source_total_bytes,
    }


def _verify_parallel_one_shot_sagemaker_job(*, command_name: str, args: argparse.Namespace) -> None:
    if not getattr(args, "sagemaker", False):
        raise ValueError("--verify requires --sagemaker")
    if getattr(args, "job_parallelism", 1) not in (None, 1):
        logger.info("--job-parallelism is ignored in --verify mode")
    _require_s3_dest_path(getattr(args, "dest_path", None))
    if not getattr(args, "s3_output_base", None):
        raise ValueError("--s3-output-base is required for --verify")

    session = create_session(getattr(args, "assume_role_arn", None))
    s3_client = session.client("s3")
    sagemaker_client = session.client("sagemaker")
    manifest = load_parallel_manifest_for_dest(
        s3_client=s3_client,
        dest_path=args.dest_path,
        s3_output_base=args.s3_output_base,
    )
    submission_state = load_parallel_submission_state_for_dest(
        s3_client=s3_client,
        dest_path=args.dest_path,
        s3_output_base=args.s3_output_base,
    )
    result = verify_parallel_manifest(
        s3_client=s3_client,
        sagemaker_client=sagemaker_client,
        manifest=manifest,
        submission_state=submission_state,
        write_success=True,
    )
    put_json_to_s3(s3_client, managed_status_uri(args.s3_output_base, manifest["run_id"]), result)
    if result["complete"]:
        logger.info("Parallel one-shot verification succeeded. Wrote %s", result["success_marker_uri"])
        return
    if result["unsubmitted_shards"]:
        raise ValueError(
            "Parallel one-shot run was not fully submitted. Missing training-job names for shards: "
            + ", ".join(str(index) for index in result["unsubmitted_shards"])
        )
    if result["failed_jobs"]:
        raise ValueError("Parallel one-shot run failed for jobs: " + ", ".join(result["failed_jobs"]))
    raise ValueError("Parallel one-shot run is not complete yet. Running jobs: " + ", ".join(result["running_jobs"]))


def _load_one_shot_template_job_definition(args: argparse.Namespace) -> dict[str, Any] | None:
    template_source = resolve_template_path(args.sagemaker_config)
    if template_source.path is None:
        return None
    return json.loads(Path(template_source.path).read_text())


def _offline_algorithm_source_kind(source: OfflineAlgorithmSource) -> str:
    if isinstance(source, DirectAlgorithmSource):
        if source.domain_model_jars:
            return "direct --domain-model-jar"
        return "direct"
    if isinstance(source, FixedCompositionSource):
        return "fixed-composition"
    if isinstance(source, (EmsSnapshotSource, EmsHistorySource)):
        return "EMS"
    raise TypeError(f"Unsupported offline algorithm source: {type(source).__name__}")


def _run_parallel_one_shot_sagemaker_job(
    *,
    task: str,
    task_kind_short: str,
    command_name: str,
    args: argparse.Namespace,
    algorithm_source: OfflineAlgorithmSource,
) -> None:
    _require_s3_dest_path(getattr(args, "dest_path", None))
    if not getattr(args, "s3_output_base", None):
        raise ValueError("--s3-output-base is required for parallel SageMaker one-shot execution")
    if not getattr(args, "source_s3_uri", None):
        raise ValueError("--source-s3-uri is required for parallel SageMaker one-shot execution")
    if not getattr(args, "sagemaker_job_prefix", None):
        raise ValueError("--sagemaker-job-prefix is required for parallel SageMaker one-shot execution")
    if getattr(args, "job_parallelism", 1) <= 1:
        raise ValueError("--job-parallelism must be > 1 for parallel SageMaker one-shot execution")

    compression = getattr(args, "compression", "none")
    verify_command = _parallel_verify_command(command_name, args)
    source_s3_uri = normalize_s3_prefix_uri(args.source_s3_uri)
    direct_root = algorithm_source if isinstance(algorithm_source, DirectAlgorithmSource) else algorithm_source.root
    effective_algorithm_definition = (
        build_one_shot_effective_algorithm_definition(
            algorithm_jar=str(direct_root.algorithm_jar_path),
            algorithm_name=direct_root.algorithm_definition_arg,
            algorithm_override=getattr(args, "algorithm_override", None),
            task=task,
            parameter_s3_uri=getattr(args, "parameter_s3_uri", None),
        )
        if direct_root is not None
        else {}
    )
    template_job_def = _load_one_shot_template_job_definition(args)
    training_image = resolve_training_image(
        cli_training_image=getattr(args, "training_image", None),
        algorithm_definition=effective_algorithm_definition,
        template_job_def=template_job_def,
    )
    image_protocol = resolve_one_shot_image_protocol(
        training_image,
        source_kind=_offline_algorithm_source_kind(algorithm_source),
    )
    logger.info("Selected %s one-shot protocol for training image %s", image_protocol, training_image)
    _validate_parallel_one_shot_output_contract(
        task=task,
        args=args,
        effective_algorithm_definition=effective_algorithm_definition,
    )
    session = create_session(getattr(args, "assume_role_arn", None))
    s3_client = session.client("s3")
    validate_parallel_dest_path_is_empty(s3_client=s3_client, dest_path=args.dest_path)
    source_preflight = _best_effort_validate_parallel_source_prefix(
        s3_client=s3_client,
        source_s3_uri=source_s3_uri,
    )

    run_id = generate_runid()
    shard_plans = build_parallel_worker_plans(
        source_s3_uri=source_s3_uri,
        task=task,
        dest_path=args.dest_path,
        compression=compression,
        job_parallelism=int(args.job_parallelism),
    )
    offline_source_prefix = f"{args.s3_output_base.rstrip('/')}/_parallel_oneshot_runs/{run_id}/offline-source"
    shared_legacy_one_shot_source = None
    shared_offline_source = None
    if image_protocol == "legacy-direct":
        direct_source = cast(DirectAlgorithmSource, algorithm_source)
        shared_legacy_one_shot_source = stage_legacy_one_shot_source(
            direct_source,
            destination_prefix=offline_source_prefix,
            s3_client=s3_client,
            effective_algorithm_definition=effective_algorithm_definition,
            parameter_s3_uri=getattr(args, "parameter_s3_uri", None),
        )
    else:
        shared_offline_source = stage_offline_algorithm_source(
            algorithm_source,
            destination_prefix=offline_source_prefix,
            s3_client=s3_client,
            effective_algorithm_definition=(effective_algorithm_definition if direct_root is not None else None),
            parameter_s3_uri=getattr(args, "parameter_s3_uri", None),
        )
    manifest_uri = managed_manifest_uri(args.s3_output_base, run_id)
    submission_state_uri = managed_submission_state_uri(args.s3_output_base, run_id)
    manifest = build_parallel_manifest(
        run_id=run_id,
        task=task,
        source_s3_uri=source_s3_uri,
        dest_path=args.dest_path,
        s3_output_base=args.s3_output_base,
        compression=compression,
        job_parallelism_requested=int(args.job_parallelism),
        shards=shard_plans,
        verify_command=verify_command,
    )
    manifest["source_preflight"] = source_preflight
    submission_state = build_parallel_submission_state(
        run_id=run_id,
        task=task,
        dest_path=args.dest_path,
        shards=shard_plans,
    )
    put_json_to_s3(s3_client, manifest_uri, manifest)
    put_json_to_s3(s3_client, submission_state_uri, submission_state)
    put_json_to_s3(
        s3_client,
        parallel_submission_pointer_uri(args.dest_path),
        build_submission_pointer(
            task=task,
            run_id=run_id,
            manifest_s3_uri=manifest_uri,
            submission_state_s3_uri=submission_state_uri,
            dest_path=args.dest_path,
        ),
    )
    put_json_to_s3(
        s3_client,
        managed_status_uri(args.s3_output_base, run_id),
        {
            "status": "submitting",
            "run_id": run_id,
            "task": task,
            "updated_at": datetime.now(timezone.utc).isoformat(),
        },
    )

    for shard_plan in shard_plans:
        shard_args = copy.deepcopy(args)
        shard_args.source_s3_uri = source_s3_uri
        shard_args.parallel_task_output_s3_uri = args.dest_path
        shard_args.parallel_worker_count = int(args.job_parallelism)
        shard_args.parallel_worker_index = shard_plan.index
        if task in {"predict", "audit"}:
            shard_args.ordered = False
            shard_args.unordered = True
        shard_args.parallel_preuploaded_legacy_one_shot_source = shared_legacy_one_shot_source
        shard_args.parallel_preuploaded_offline_source = shared_offline_source
        submission = _submit_one_shot_sagemaker_job(
            task=task,
            task_kind_short=_parallel_kind_short(task_kind_short, shard_plan.index),
            args=shard_args,
            algorithm_source=algorithm_source,
        )
        shard_plan.training_job_name = submission["training_job_name"]
        shard_plan.s3_uri_result_file = submission.get("s3_uri_result_file")
        shard_plan.s3_uri_metadata = submission.get("s3_uri_metadata")
        shard_plan.task_output_s3_uri = submission.get("task_output_s3_uri")
        shard_plan.sagemaker_output_s3_path = submission.get("sagemaker_output_s3_path")
        shard_plan.hyperparameter_slug = submission.get("hyperparameter_slug")
        submission_state = build_parallel_submission_state(
            run_id=run_id,
            task=task,
            dest_path=args.dest_path,
            shards=shard_plans,
        )
        put_json_to_s3(s3_client, submission_state_uri, submission_state)

    logger.info("Parallel one-shot mode active: submitted %s shard jobs.", len(shard_plans))
    logger.info("Final part-file outputs will be written directly under: %s", args.dest_path)
    logger.info("Managed manifests/status live under: %s", args.s3_output_base)
    logger.info("If this local process is interrupted, the remote SageMaker jobs continue running.")
    logger.info("To finalize the run later and write _SUCCESS, use:\n%s", verify_command)

    status_uri = managed_status_uri(args.s3_output_base, run_id)
    if getattr(args, "no_wait", False):
        put_json_to_s3(
            s3_client,
            status_uri,
            {
                "status": "submitted",
                "run_id": run_id,
                "task": task,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        logger.info("--no-wait was set, so the command is exiting after submission.")
        return

    logger.info("Waiting for all shard jobs to finish. Press Ctrl-C to stop waiting; later run:\n%s", verify_command)
    sagemaker_client = session.client("sagemaker")
    try:
        result = wait_for_parallel_manifest(
            s3_client=s3_client,
            sagemaker_client=sagemaker_client,
            manifest=manifest,
            submission_state=submission_state,
            status_s3_uri=status_uri,
        )
    except KeyboardInterrupt:
        logger.warning("Local process interrupted. Remote SageMaker jobs keep running.")
        logger.warning("Run the following later to verify/finalize and write _SUCCESS:\n%s", verify_command)
        raise

    if result["complete"]:
        logger.info("Parallel one-shot run completed successfully. Wrote %s", result["success_marker_uri"])
        return
    if result["unsubmitted_shards"]:
        raise ValueError(
            "Parallel one-shot run was not fully submitted. Missing training-job names for shards: "
            + ", ".join(str(index) for index in result["unsubmitted_shards"])
        )
    raise ValueError(
        "Parallel one-shot run did not complete successfully. Failed jobs: " + ", ".join(result["failed_jobs"])
    )


def _require_for_template_free(value: str | None, flag: str) -> str:
    if not value:
        raise ValueError(f"Missing required flag for template-free SageMaker mode: {flag}")
    return value


def _add_or_keep_source_channel(
    training_job_definition: dict[str, Any],
    *,
    source_s3_uri: str,
    channel_name: str = "source",
) -> None:
    source_s3_uri = normalize_s3_prefix_uri(source_s3_uri)
    input_data_config = training_job_definition.setdefault("InputDataConfig", [])
    if not isinstance(input_data_config, list):
        raise ValueError("InputDataConfig must be a list in SageMaker config.")
    for channel in input_data_config:
        if not isinstance(channel, dict) or channel.get("ChannelName") != channel_name:
            continue
        data_source = channel.setdefault("DataSource", {})
        if not isinstance(data_source, dict):
            raise ValueError(f"Existing SageMaker input channel {channel_name!r} has invalid DataSource")
        s3_data_source = data_source.setdefault("S3DataSource", {})
        if not isinstance(s3_data_source, dict):
            raise ValueError(f"Existing SageMaker input channel {channel_name!r} has invalid S3DataSource")
        s3_data_source["S3DataType"] = "S3Prefix"
        s3_data_source["S3Uri"] = source_s3_uri
        if "InputMode" not in channel:
            channel["InputMode"] = (
                training_job_definition.get("AlgorithmSpecification", {}).get("TrainingInputMode") or "FastFile"
            )
        return
    training_input_mode = (
        training_job_definition.get("AlgorithmSpecification", {}).get("TrainingInputMode") or "FastFile"
    )
    input_data_config.append(
        {
            "ChannelName": channel_name,
            "DataSource": {"S3DataSource": {"S3DataType": "S3Prefix", "S3Uri": source_s3_uri}},
            "InputMode": training_input_mode,
        }
    )


def _submit_one_shot_sagemaker_job(
    *,
    task: str,
    task_kind_short: str,
    args: argparse.Namespace,
    algorithm_source: OfflineAlgorithmSource,
) -> dict[str, Any]:
    if not args.sagemaker_job_prefix:
        raise ValueError("--sagemaker-job-prefix is required for --sagemaker")
    if not args.source_s3_uri:
        raise ValueError("--source-s3-uri is required for --sagemaker")

    direct_root = algorithm_source if isinstance(algorithm_source, DirectAlgorithmSource) else algorithm_source.root
    effective_algorithm_definition = None
    if direct_root is not None:
        effective_algorithm_definition = build_one_shot_effective_algorithm_definition(
            algorithm_jar=str(direct_root.algorithm_jar_path),
            algorithm_name=direct_root.algorithm_definition_arg,
            algorithm_override=getattr(args, "algorithm_override", None),
            task=task,
            parameter_s3_uri=getattr(args, "parameter_s3_uri", None),
        )

    if direct_root is not None:
        hyperparameter_version = str(effective_algorithm_definition.get("hyperparameter_version", "") or "")
        source_slug = (
            f"{effective_algorithm_definition['algorithm_name']}@{effective_algorithm_definition['algorithm_version']}"
        )
        if hyperparameter_version:
            source_slug = f"{source_slug}-{hyperparameter_version}"
    elif isinstance(algorithm_source, FixedCompositionSource):
        hyperparameter_version = ""
        source_slug = f"fixed-{algorithm_source.composition_path.stem}"
    else:
        hyperparameter_version = ""
        source_slug = f"ems-{algorithm_source.root_slot}"
    if not source_slug or any(not (character.isalnum() or character in ".-_@") for character in source_slug):
        raise ValueError(f"Offline source identity is not safe for an S3 path: {source_slug!r}")

    training_job_name = build_one_shot_training_job_name(
        prefix=args.sagemaker_job_prefix,
        hyperparameter_version=hyperparameter_version,
        kind=task_kind_short,
    )

    template_job_def = _load_one_shot_template_job_definition(args)

    template_free = template_job_def is None
    role_arn = args.role_arn
    s3_output_base = args.s3_output_base
    instance_type = args.instance_type
    if template_free:
        _require_for_template_free(role_arn, "--role-arn")
        _require_for_template_free(s3_output_base, "--s3-output-base")
        _require_for_template_free(instance_type, "--instance-type")

    training_image = resolve_training_image(
        cli_training_image=getattr(args, "training_image", None),
        algorithm_definition=effective_algorithm_definition,
        template_job_def=template_job_def,
    )

    job_def = build_training_job_definition(
        template_job_def=template_job_def,
        training_job_name=training_job_name,
        role_arn=role_arn,
        s3_output_base=s3_output_base,
        instance_type=instance_type,
        volume_gb=args.volume_gb,
        max_runtime_seconds=args.max_runtime_seconds,
        training_image=training_image,
    )

    if effective_algorithm_definition is not None:
        algorithm_job_overrides = effective_algorithm_definition.get("sagemaker_training_job_definition")
        if algorithm_job_overrides:
            from hotvect.backtest import apply_sagemaker_job_overrides

            logger.info("Applying algorithm-declared SageMaker job overrides")
            apply_sagemaker_job_overrides(job_def, algorithm_job_overrides)

        legacy_params_override = None
        if effective_algorithm_definition.get("sagemaker_execution_parameters"):
            from hotvect.backtest import apply_sagemaker_job_overrides, legacy_sagemaker_params_to_overrides

            legacy_params_override = legacy_sagemaker_params_to_overrides(
                effective_algorithm_definition.get("sagemaker_execution_parameters")
            )
        if legacy_params_override:
            logger.warning(
                "Algorithm %s uses deprecated sagemaker_execution_parameters. "
                "Please move these settings into sagemaker_training_job_definition.ResourceConfig/StoppingCondition.",
                direct_root.algorithm_definition_arg,
            )
            apply_sagemaker_job_overrides(job_def, legacy_params_override)

    apply_cli_sagemaker_job_overrides(
        job_def,
        role_arn=role_arn,
        s3_output_base=s3_output_base,
        instance_type=instance_type,
        volume_gb=args.volume_gb,
        max_runtime_seconds=args.max_runtime_seconds,
        training_image=getattr(args, "training_image", None),
    )

    if (
        task == "evaluate"
        and effective_algorithm_definition is not None
        and (
            "evaluation" in effective_algorithm_definition
            or effective_algorithm_definition.get("hotvect_execution_parameters", {}).get("evaluation_function")
            is not None
        )
    ):
        task = ALGORITHM_EVALUATION_TASK

    final_training_image = job_def["AlgorithmSpecification"]["TrainingImage"]
    image_protocol = resolve_one_shot_image_protocol(
        final_training_image,
        source_kind=_offline_algorithm_source_kind(algorithm_source),
        algorithm_evaluation=task == ALGORITHM_EVALUATION_TASK,
    )
    logger.info("Selected %s one-shot protocol for training image %s", image_protocol, final_training_image)

    _add_or_keep_source_channel(job_def, source_s3_uri=args.source_s3_uri, channel_name="source")

    try:
        from hotvect.sagemaker.execution import OneShotSagemakerExecutor
    except ImportError as error:
        raise ImportError(
            "SageMaker support is not installed. Install the SageMaker extra for hotvect to use remote execution."
        ) from error

    executor = OneShotSagemakerExecutor(
        training_job_definition=job_def,
        output_slug=source_slug,
        role_arn_to_assume=args.assume_role_arn,
    )
    sagemaker_job_output_prefix = executor.sagemaker_output_s3_path
    if task == ALGORITHM_EVALUATION_TASK and "evaluation" in effective_algorithm_definition:
        evaluation = effective_algorithm_definition["evaluation"]
        bindings = stage_python_projects(
            [{"evaluation": evaluation}],
            destination_prefix=f"{sagemaker_job_output_prefix}/python-projects",
            s3_client=executor.s3_client,
        )
        if bindings:
            projects = {name: bindings.get(source, source) for name, source in evaluation["projects"].items()}
            effective_algorithm_definition = {
                **effective_algorithm_definition,
                "evaluation": {**evaluation, "projects": projects},
            }
    legacy_one_shot_source = None
    staged_offline_source = None
    if image_protocol == "legacy-direct":
        preuploaded_legacy_source = getattr(args, "parallel_preuploaded_legacy_one_shot_source", None)
        legacy_one_shot_source = (
            cast(StagedLegacyOneShotSource, preuploaded_legacy_source)
            if preuploaded_legacy_source is not None
            else stage_legacy_one_shot_source(
                cast(DirectAlgorithmSource, algorithm_source),
                destination_prefix=f"{sagemaker_job_output_prefix}/{source_slug}/offline-source",
                s3_client=executor.s3_client,
                effective_algorithm_definition=effective_algorithm_definition,
                parameter_s3_uri=getattr(args, "parameter_s3_uri", None),
            )
        )
    elif task != "evaluate":
        preuploaded_offline_source = getattr(args, "parallel_preuploaded_offline_source", None)
        staged_offline_source = (
            cast(StagedOfflineAlgorithmSource, preuploaded_offline_source)
            if preuploaded_offline_source is not None
            else stage_offline_algorithm_source(
                algorithm_source,
                destination_prefix=f"{sagemaker_job_output_prefix}/{source_slug}/offline-source",
                s3_client=executor.s3_client,
                effective_algorithm_definition=effective_algorithm_definition,
                parameter_s3_uri=getattr(args, "parameter_s3_uri", None),
            )
        )

    parallel_task_output_s3_uri = getattr(args, "parallel_task_output_s3_uri", None)
    parallel_worker_count = getattr(args, "parallel_worker_count", None)
    parallel_worker_index = getattr(args, "parallel_worker_index", None)
    compression = getattr(args, "compression", "none")
    task_output_s3_uri = (
        str(parallel_task_output_s3_uri)
        if parallel_task_output_s3_uri is not None
        else f"{sagemaker_job_output_prefix}/{source_slug}/{task_kind_short}"
    )
    ordered = bool(getattr(args, "ordered", False))
    unordered = bool(getattr(args, "unordered", False))
    if task in {"predict", "audit"} and parallel_task_output_s3_uri is not None:
        ordered = False
        unordered = True
    elif task == "encode" and parallel_task_output_s3_uri is None and not ordered and not unordered:
        ordered = True

    one_shot_hp = OneShotSagemakerHyperparameters(
        task=task,
        task_output=TaskOutputConfig(s3_uri=task_output_s3_uri, compression=compression),
        source_s3_uri=(normalize_s3_prefix_uri(args.source_s3_uri) if task == "performance-test" else None),
        algorithm_jar_s3_uri=(
            legacy_one_shot_source.algorithm_jar_s3_uri if legacy_one_shot_source is not None else None
        ),
        algorithm_definition_s3_uri=(
            legacy_one_shot_source.algorithm_definition_s3_uri if legacy_one_shot_source is not None else None
        ),
        offline_source_manifest_s3_uri=(
            staged_offline_source.manifest_s3_uri if staged_offline_source is not None else None
        ),
        parameter_zip_s3_uri=(
            legacy_one_shot_source.parameter_s3_uri
            if legacy_one_shot_source is not None
            else staged_offline_source.parameter_s3_uri
            if staged_offline_source is not None
            else None
        ),
        metadata_s3_uri=executor.hyperparameters["s3_uri_metadata"],
        result_file_s3_uri=executor.hyperparameters["s3_uri_result_file"],
        instance_type=(job_def.get("ResourceConfig", {}).get("InstanceType") if task == "performance-test" else None),
        training_image=(
            job_def.get("AlgorithmSpecification", {}).get("TrainingImage") if task == "performance-test" else None
        ),
        sagemaker_output_s3_uri=sagemaker_job_output_prefix if task == "performance-test" else None,
        ordered=ordered,
        unordered=unordered,
        writer_num_shards=getattr(args, "writer_num_shards", None),
        include_feature_store_responses=bool(getattr(args, "include_feature_store_responses", False)),
        max_threads=getattr(args, "max_threads", None),
        log_features=bool(getattr(args, "log_features", False)),
        samples=getattr(args, "samples", None),
        sample_pool_size=(getattr(args, "sample_pool_size", None) if task == "performance-test" else None),
        target_rps=(getattr(args, "target_rps", None) if task == "performance-test" else None),
        target_throughput_fraction=(
            getattr(args, "target_throughput_fraction", None) if task == "performance-test" else None
        ),
        workload_mode=(getattr(args, "workload_mode", None) if task == "performance-test" else None),
        parallel_execution=(
            ParallelExecutionConfig(worker_count=int(parallel_worker_count), worker_index=int(parallel_worker_index))
            if parallel_task_output_s3_uri is not None
            else None
        ),
    )
    executor.hyperparameters.update(one_shot_hp.to_hyperparameters())
    submission_response = executor.run()
    logger.info("SageMaker job submitted: %s", executor.training_job_name)
    logger.info("s3_uri_result_file: %s", executor.hyperparameters["s3_uri_result_file"])
    logger.info("s3_uri_metadata: %s", executor.hyperparameters["s3_uri_metadata"])
    logger.info("task_output_s3_uri: %s", task_output_s3_uri)

    submission_manifest = executor.build_submission_manifest(submission_response)
    submission_manifest["task_output_s3_uri"] = task_output_s3_uri
    submission_manifest["hyperparameter_slug"] = source_slug
    return submission_manifest


def add_sagemaker_args(
    parser: argparse.ArgumentParser,
    *,
    job_prefix_required_with_config: bool,
    training_image_help: str,
    include_source_s3_uri: bool = False,
    source_s3_uri_help: str = "S3 prefix for the input data (one-shot SageMaker mode)",
    include_parameter_s3_uri: bool = False,
    parameter_s3_uri_help: str = (
        "S3 URI to a direct algorithm's parameters zip (optional except for audit SageMaker mode)"
    ),
    include_parallel_args: bool = False,
) -> None:
    """Add the shared SageMaker CLI surface used by train/backtest and one-shot commands."""

    job_prefix_help = (
        "Required when using --sagemaker or --sagemaker-config. Must be a valid SageMaker TrainingJobName prefix."
        if job_prefix_required_with_config
        else "Required when using --sagemaker. Must be a valid SageMaker TrainingJobName prefix."
    )

    parser.add_argument("--sagemaker", action="store_true", help="Execute this command remotely on SageMaker")
    parser.add_argument("--sagemaker-job-prefix", help=job_prefix_help)
    parser.add_argument("--sagemaker-config", help="Path to JSON file containing SageMaker training job configuration")
    parser.add_argument(
        "--role-arn",
        help="SageMaker job execution role ARN (CreateTrainingJob.RoleArn). Required in template-free mode.",
    )
    parser.add_argument(
        "--assume-role-arn",
        help="AWS role ARN to assume for SageMaker submission (optional; defaults to using current AWS credentials)",
    )
    parser.add_argument(
        "--s3-output-base", help="S3 output base prefix used in template-free mode (OutputDataConfig.S3OutputPath)"
    )
    parser.add_argument(
        "--instance-type",
        help=(
            "Primary SageMaker instance type used in template-free mode (ResourceConfig.InstanceType). "
            "For ordered capacity fallback, set HotvectSubmissionOptions.PreferredInstanceTypes in the "
            "job definition."
        ),
    )
    parser.add_argument("--volume-gb", type=int, help="EBS volume size in GB (ResourceConfig.VolumeSizeInGB)")
    parser.add_argument(
        "--max-runtime-seconds", type=int, help="Max runtime in seconds (StoppingCondition.MaxRuntimeInSeconds)"
    )
    parser.add_argument("--training-image", dest="training_image", help=training_image_help)

    if include_source_s3_uri:
        parser.add_argument("--source-s3-uri", help=source_s3_uri_help)
    if include_parameter_s3_uri:
        parser.add_argument("--parameter-s3-uri", help=parameter_s3_uri_help)
    if include_parallel_args:
        parser.add_argument(
            "--job-parallelism",
            type=int,
            default=1,
            help="Parallelize one-shot SageMaker runs across N shard jobs (SageMaker-only, optional)",
        )
        parser.add_argument(
            "--verify",
            action="store_true",
            help="Verify/finalize a previously submitted parallel one-shot SageMaker run and write _SUCCESS",
        )
        parser.add_argument(
            "--no-wait",
            action="store_true",
            help=(
                "Submit a SageMaker one-shot run and exit after submission. "
                "For parallel runs this skips waiting/finalization; for single-job runs this is a no-op convenience flag."
            ),
        )
