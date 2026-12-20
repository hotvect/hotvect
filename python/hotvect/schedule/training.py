"""Public training scheduling operations."""

from datetime import datetime, timezone
from functools import partial
from importlib import import_module
from typing import Any

from hotvect.experiment_management.hotvect_config import (
    create_client_from_hotvect_config,
    worker_registration_parameters,
)
from hotvect.parameter_store import ParameterStore
from hotvect.schedule.admission import discover_committed_targets, freeze_preparation
from hotvect.schedule.aws import EmsOutputRegistrar, SageMakerJobIntegration, aws_clients
from hotvect.schedule.config import ScheduleConfig
from hotvect.schedule.coordinator import TrainingCoordinator
from hotvect.schedule.databricks import DatabricksTrainingJobs
from hotvect.schedule.inputs import observe_ready_inputs
from hotvect.schedule.requests import training_execution_profile
from hotvect.schedule.runtime import TrainingRuntime
from hotvect.schedule.state import S3TickState
from hotvect.training.sources import CommittedInputs


def _readiness_provider(raw_config):
    """Build the configured {"input_readiness": {"provider": "module:factory", **factory_kwargs}}, if any."""
    if "input_readiness" not in raw_config:
        return None
    options = dict(raw_config["input_readiness"])
    module, name = options.pop("provider").split(":")
    return getattr(import_module(module), name)(**options)


def build_runtime(config, *, s3, sagemaker, ems, clock=None, algorithm=None, start=None, through=None, readiness=None):
    """Build one runtime from the shared Hotvect configuration."""
    clock = clock or (lambda: datetime.now(timezone.utc))
    store = ParameterStore(config.require_parameter_store(), client=s3)
    # Always available so a recorded Databricks attempt reports missing configuration on use.
    databricks = DatabricksTrainingJobs(config, s3, store)
    coordinator = TrainingCoordinator(
        parameter_store=store,
        jobs=SageMakerJobIntegration(config.jobs_prefix, s3, sagemaker),
        databricks=databricks,
        register_output=EmsOutputRegistrar(ems),
        job_prefix=config.job_name_prefix,
        max_attempts=config.max_attempts,
        max_running_jobs=config.max_running_jobs,
    )
    if readiness is None:
        readiness = _readiness_provider(config.raw_config)
    sources = CommittedInputs(s3, data_environment=config.data_environment, readiness=readiness)

    def algorithm_definitions(algorithm):
        return ems.get_algorithm_definitions(algorithm.algorithm_name, algorithm.algorithm_version)

    def discover(algorithms, *, latest_only=True):
        return discover_committed_targets(
            algorithms=algorithms,
            algorithm_definitions=algorithm_definitions,
            source_inputs=sources,
            parameter_store=store,
            until=through if through is not None else clock(),
            start=start,
            latest_only=latest_only,
        )

    def discover_active():
        algorithms = [
            item
            for item in ems.get_active_algorithms()
            if algorithm is None
            or algorithm in {item.algorithm_name, f"{item.algorithm_name}@{item.algorithm_version}"}
        ]
        if algorithm is not None and not algorithms:
            raise ValueError(f"No active algorithm matches {algorithm}")
        return discover(algorithms)

    def execution_profile(algorithm, definition):
        return {
            **training_execution_profile(
                algorithm,
                definition,
                schedule_job_definition=config.sagemaker_training_job_definition,
                job_override=config.training_job_override(algorithm.algorithm_name, algorithm.algorithm_version),
            ),
            "domain_model_jar_s3_uris": config.domain_model_jar_s3_uris,
        }

    return TrainingRuntime(
        coordinator=coordinator,
        state_store=S3TickState(s3, config.control_prefix, "training"),
        ems=ems,
        prepare_target=partial(
            freeze_preparation,
            resolve_algorithm=ems.get_algorithm,
            store=store,
            algorithm_definitions=algorithm_definitions,
            execution_profile=execution_profile,
            backend_profile=databricks.backend_profile if "databricks" in config.raw_config else None,
            data_environment=config.data_environment,
            source_inputs=sources,
        ),
        observe_inputs=partial(observe_ready_inputs, source_inputs=sources, parameter_store=store),
        discover_targets=discover_active,
        discover_initial_targets=lambda registered: discover([registered], latest_only=False),
    )


def tick(
    config: ScheduleConfig, *, dry_run: bool = False, s3=None, sagemaker=None, ems=None, clock=None, readiness=None
) -> dict[str, Any]:
    """Run one scheduling pass in-process; return a report or raise on failure.

    Missing clients are created from config. Callers must serialize ticks sharing
    a control prefix. A dry run reports errors in its result without writing.
    """
    clients = aws_clients(config, s3=s3, sagemaker=sagemaker)
    if ems is None:
        ems = create_client_from_hotvect_config(config=config.raw_config)
    runtime = build_runtime(config, **clients, ems=ems, clock=clock, readiness=readiness)
    if dry_run:
        return runtime.run(dry_run=True)
    return {"status": "reconciled", "targets": runtime.run()}


def retry(config: ScheduleConfig, *, algorithm=None, dry_run=False, s3=None, sagemaker=None, ems=None, clock=None):
    """Submit ready jobs for the latest eligible targets once, without scheduler recovery."""
    registration = worker_registration_parameters(config.raw_config)
    clients = aws_clients(config, s3=s3, sagemaker=sagemaker)
    if ems is None:
        ems = create_client_from_hotvect_config(config=config.raw_config)
    runtime = build_runtime(config, **clients, ems=ems, clock=clock, algorithm=algorithm)
    result = runtime.submit(worker_registration=registration, dry_run=dry_run)
    return result if dry_run else {"status": "reconciled", "targets": result}


def backfill(
    config: ScheduleConfig,
    *,
    start,
    through=None,
    algorithm=None,
    dry_run=False,
    s3=None,
    sagemaker=None,
    ems=None,
    clock=None,
):
    """Submit ready occurrences inside inclusive bounds once; report blocked work to the caller."""
    clock = clock or (lambda: datetime.now(timezone.utc))
    through = through if through is not None else clock()
    if start.tzinfo is None or through.tzinfo is None or start > through:
        raise ValueError("Backfill requires aware --from <= --through bounds")
    registration = worker_registration_parameters(config.raw_config)
    clients = aws_clients(config, s3=s3, sagemaker=sagemaker)
    if ems is None:
        ems = create_client_from_hotvect_config(config=config.raw_config)
    runtime = build_runtime(
        config,
        **clients,
        ems=ems,
        clock=clock,
        algorithm=algorithm,
        start=start,
        through=through,
    )
    result = runtime.submit(worker_registration=registration, dry_run=dry_run)
    return result if dry_run else {"status": "reconciled", "targets": result}


def status(config: ScheduleConfig, *, s3=None, algorithm: str | None = None) -> dict[str, Any]:
    """Show the recovery record without inventing cached remote observations."""
    s3 = aws_clients(config, s3=s3)["s3"]
    tick = S3TickState(s3, config.control_prefix, "training").inspect()
    state = tick["state"]
    targets = [
        item
        for item in state["targets"]
        if algorithm is None or algorithm in {item["algorithm"], item["algorithm"].split("@", 1)[0]}
    ]
    return {
        "view": "recorded",
        "control_prefix": config.control_prefix,
        "tick_uri": tick["tick_uri"],
        "targets": targets,
    }
