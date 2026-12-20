"""Schedule serving-slot replay independently of training or live EMS access."""

from datetime import datetime, timezone
from typing import Any

from hotvect.schedule.aws import aws_clients
from hotvect.schedule.config import ScheduleConfig
from hotvect.schedule.evaluation_runtime import SlotEvaluationRuntime
from hotvect.schedule.slots import SlotEvaluationConfig, latest_report_for_slot
from hotvect.schedule.state import S3TickState


def _evaluation_config(config: ScheduleConfig) -> SlotEvaluationConfig:
    if config.slot_evaluation is None:
        raise ValueError("Config missing 'schedule.slot_evaluation' object")
    return config.slot_evaluation


def build_runtime(config: ScheduleConfig, *, s3=None, sagemaker=None, clock=None) -> SlotEvaluationRuntime:
    evaluation = _evaluation_config(config)
    clients = aws_clients(config, s3=s3, sagemaker=sagemaker)
    return SlotEvaluationRuntime(
        evaluation_config=evaluation,
        data_environment=config.data_environment,
        control_prefix=config.control_prefix,
        job_prefix=config.job_name_prefix,
        max_attempts=config.max_attempts,
        max_running_jobs=config.max_running_jobs,
        domain_model_jar_s3_uris=config.domain_model_jar_s3_uris,
        base_job_definition=config.sagemaker_training_job_definition,
        **clients,
        clock=clock or (lambda: datetime.now(timezone.utc)),
    )


def tick(
    config: ScheduleConfig,
    *,
    dry_run=False,
    slot: str | None = None,
    s3=None,
    sagemaker=None,
    clock=None,
) -> dict[str, Any]:
    """Reconcile current slot periods and outstanding evaluation jobs.

    Callers serialize evaluation ticks sharing a control prefix. A dry run reports errors without submitting
    jobs or writing state.
    """
    evaluation = _evaluation_config(config)
    if slot is not None and slot not in evaluation.slots:
        raise ValueError(f"Slot is not configured for evaluation: {slot}")
    runtime = build_runtime(config, s3=s3, sagemaker=sagemaker, clock=clock)
    result = runtime.run(slot=slot, dry_run=dry_run)
    return result if dry_run else {"status": "reconciled", "targets": result}


def backfill(
    config: ScheduleConfig, *, start, through=None, slot=None, dry_run=False, s3=None, sagemaker=None, clock=None
):
    """Submit ready missing periods once, without reading or writing tick recovery state."""
    evaluation = _evaluation_config(config)
    if slot is not None and slot not in evaluation.slots:
        raise ValueError(f"Slot is not configured for evaluation: {slot}")
    clock = clock or (lambda: datetime.now(timezone.utc))
    now = clock()
    through = through if through is not None else now
    if start.tzinfo is None or through.tzinfo is None or start > through:
        raise ValueError("Backfill requires aware --from <= --through bounds")
    runtime = build_runtime(config, s3=s3, sagemaker=sagemaker, clock=clock)
    result = runtime.backfill(start=start, through=through, slot=slot, dry_run=dry_run)
    return result if dry_run else {"status": "reconciled", "targets": result}


def status(config: ScheduleConfig, *, s3=None, slot: str | None = None) -> dict[str, Any]:
    """Read evaluation recovery and reports without polling jobs or reading training."""
    evaluation = _evaluation_config(config)
    if slot is not None and slot not in evaluation.slots:
        raise ValueError(f"Slot is not configured for evaluation: {slot}")
    s3 = aws_clients(config, s3=s3)["s3"]
    record = S3TickState(s3, config.control_prefix, "evaluation").inspect()
    return {
        "view": "recorded",
        "control_prefix": config.control_prefix,
        "tick_uri": record["tick_uri"],
        "targets": [row for row in record["state"]["targets"] if slot is None or row["slot"] == slot],
        "latest_slot_reports": {
            name: latest_report_for_slot(s3, evaluation, name)
            for name in evaluation.slots
            if slot is None or name == slot
        },
    }
