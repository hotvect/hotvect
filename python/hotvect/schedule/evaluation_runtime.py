"""Reconcile one SageMaker evaluation job per slot and logical target time."""

import json
from dataclasses import replace
from time import time_ns

from hotvect.input_revisions import instant
from hotvect.s3_utils import join_s3_uri
from hotvect.sagemaker.config import merge_job_definitions, validate_training_job_name_length
from hotvect.schedule.aws import SageMakerJobIntegration
from hotvect.schedule.jobs import RUNNING, JobSubmissionRejected, can_retry, submit_job_once
from hotvect.schedule.slots import SlotEvaluationTarget, exists, request_source
from hotvect.schedule.state import S3TickState
from hotvect.schedule.timing import scheduled_cutoffs
from hotvect.training.sources import CommittedInputs, CommittedSourceUnavailable, aligned_target, input_channel_uri
from hotvect.utils import generate_runid


class SlotEvaluationRuntime:
    def __init__(
        self,
        *,
        evaluation_config,
        data_environment,
        control_prefix,
        job_prefix,
        max_attempts,
        max_running_jobs,
        domain_model_jar_s3_uris,
        base_job_definition,
        s3,
        sagemaker,
        clock,
    ):
        self.config = evaluation_config
        self.s3 = s3
        self.sources = CommittedInputs(s3, data_environment=data_environment)
        self.state_store = S3TickState(s3, control_prefix, "evaluation")
        self.clock = clock
        self.max_attempts = max_attempts
        self.max_running_jobs = max_running_jobs
        self.domain_model_jars = tuple(domain_model_jar_s3_uris)
        self.job_prefix = job_prefix
        self.base_job_definition = base_job_definition
        self.jobs = SageMakerJobIntegration(join_s3_uri(control_prefix, "jobs"), s3, sagemaker)
        self.actions = []
        self.current = {}

    def run(self, *, slot=None, dry_run=False):
        now = self.clock()
        selected = {
            name: (aligned_target(now, settings.evaluation_interval),)
            for name, settings in self.config.slots.items()
            if slot is None or name == slot
        }
        return self._run(selected, manual=False, dry_run=dry_run)

    def backfill(self, *, start, through, slot=None, dry_run=False):
        selected = {
            name: tuple(scheduled_cutoffs(start, through, settings.evaluation_interval))
            for name, settings in self.config.slots.items()
            if slot is None or name == slot
        }
        return self._run(selected, manual=True, dry_run=dry_run)

    def _run(self, selected, *, manual, dry_run):
        started_at = time_ns()
        self.restore([] if manual else self.state_store.read()["targets"])
        try:
            return self.reconcile(selected, manual=manual, dry_run=dry_run)
        except Exception as error:
            if manual:
                names = [row["job_name"] for row in self.current.values() if "job_name" in row]
                if names:
                    error.add_note(f"SageMaker job names: {names}; inspect these jobs before repeating the command")
            raise
        finally:
            if not manual and not dry_run:
                self.state_store.write({"targets": self.record()}, started_at=started_at)

    def restore(self, rows):
        self.current = {(row["slot"], instant(row["evaluation_cutoff_time"])): dict(row) for row in rows}
        self.actions = []

    def record(self):
        return [self.current[key] for key in sorted(self.current)]

    def _target(self, slot_name, boundary) -> SlotEvaluationTarget:
        slot = self.config.slots[slot_name]
        return SlotEvaluationTarget(
            slot=slot_name,
            evaluation_cutoff_time=boundary,
            request_data_spec=slot.request_data_spec,
            history_uri=slot.history_uri(boundary),
            report_uri=self.config.report_uri(slot_name, boundary),
            domain_model_jar_s3_uris=self.domain_model_jars,
            evaluation=slot.evaluation,
            python_project_sources=None,
        )

    def _job_name(self, target, attempt_count, *, manual) -> str:
        suffix = generate_runid() if manual else f"a{attempt_count}"
        name = f"{self.job_prefix}-se-{target.slot}-{target.evaluation_cutoff_time:%Y%m%dT%H%M%S}-{suffix}"
        validate_training_job_name_length(name)
        return name

    def _prepare(self, target, attempt_count, *, manual) -> dict:
        job = merge_job_definitions(self.base_job_definition, self.config.slots[target.slot].job_override)
        name = self._job_name(target, attempt_count, manual=manual)
        channel = input_channel_uri(tuple(item.data_uri for item in target.request_window().partitions))
        return self.jobs.job_configuration(
            job,
            name,
            hyperparameters={
                "slot_evaluation_target": json.dumps(target.to_dict(), separators=(",", ":")),
                "s3_uri_metadata": f"{self.jobs.job_uri(name)}/metadata",
            },
            inputs=SageMakerJobIntegration.input_channels({"requests": channel}),
            tags=[
                {"Key": "application", "Value": "hotvect-slot-evaluation"},
                {"Key": "component", "Value": "evaluator"},
            ],
        )

    def reconcile(self, selected, *, manual=False, dry_run=False):
        self.actions = []
        self.observed, self.running = {}, set()
        observation_errors = {}
        # Observe every recorded job before allocating capacity to pending work.
        for key, attempt in self.current.items():
            if "job_name" not in attempt:
                continue
            name = attempt["job_name"]
            try:
                remote = self.jobs.describe(name)
                self.observed[name] = remote
                if remote is not None and remote.status in RUNNING:
                    self.running.add(name)
            except Exception as error:
                observation_errors[key] = error
                self.running.add(name)

        selected_keys = {(name, boundary) for name, boundaries in selected.items() for boundary in boundaries}
        for name, boundary in selected_keys:
            self.current.setdefault(
                (name, boundary),
                {"slot": name, "evaluation_cutoff_time": boundary.isoformat(), "attempt_count": 0},
            )

        keys = selected_keys
        if not manual:
            keys = keys | {key for key in self.current if key[0] in selected}
        # Recover existing attempts first, then admit pending periods oldest first.
        ordered = sorted(keys, key=lambda key: ("job_name" not in self.current[key], key[1], key[0]))
        summaries, errors = [], []
        for key in ordered:
            try:
                if key in observation_errors:
                    raise observation_errors[key]
                summary = self._period(key, manual=manual, dry_run=dry_run)
                if summary["status"] == "Failed" and key not in selected_keys:
                    # Like a superseded training target, a failed earlier period is reported once more and then left
                    # to backfill instead of failing every later tick.
                    self.current.pop(key)
                summaries.append(summary)
            except Exception as error:
                error.add_note(f"Reconciling slot evaluation {key[0]} at {key[1].isoformat()}")
                errors.append(error)
                summaries.append(
                    {
                        "target": {"slot": key[0], "evaluation_cutoff_time": key[1].isoformat()},
                        "status": "Error",
                        "reason": str(error),
                    }
                )
        for summary in summaries:
            if summary["status"] == "Failed":
                target = summary["target"]
                errors.append(
                    RuntimeError(
                        f"Slot evaluation {target['slot']} at {target['evaluation_cutoff_time']} failed: "
                        f"{summary.get('reason', 'unknown reason')}"
                    )
                )
        if dry_run:
            return {
                "view": "live",
                "targets": summaries,
                "actions": self.actions,
                "errors": [str(error) for error in errors],
            }
        if errors:
            raise ExceptionGroup("Slot evaluation reconciliation failed", errors)
        return summaries

    def _period(self, key, *, manual=False, dry_run):
        attempt = self.current[key]
        remote = self.observed[attempt["job_name"]] if "job_name" in attempt else None
        target = (
            SlotEvaluationTarget.from_dict(json.loads(remote.hyperparameters["slot_evaluation_target"]))
            if remote is not None
            else SlotEvaluationTarget.from_dict(attempt["target"])
            if "job_name" in attempt
            else self._target(*key)
        )
        if exists(self.s3, target.report_uri):
            self.current.pop(key)
            return self._summary(target, "Succeeded")
        if "job_name" not in attempt:
            return self._submit(target, attempt_count=attempt["attempt_count"] + 1, manual=manual, dry_run=dry_run)
        if remote is None:
            if "submission_error" not in attempt:
                return self._submit_config(
                    target, attempt, self._prepare(target, attempt["attempt_count"], manual=manual), dry_run=dry_run
                )
            reason, retryable = attempt["submission_error"], False
        else:
            status = remote.status
            if status in RUNNING:
                return self._summary(target, "Running", attempt)
            if status == "Completed":
                reason, retryable = "Completed job did not publish its evaluation report", False
            elif status in {"Failed", "Stopped"}:
                reason = remote.failure_reason
                retryable = can_retry(
                    status, reason, attempt["attempt_count"], self.max_attempts, self.jobs.retryable_failure
                )
            else:
                raise ValueError(f"Unknown SageMaker job status: {status}")
        if not retryable:
            return self._summary(target, "Failed", attempt, reason)
        return self._submit(target, attempt_count=attempt["attempt_count"] + 1, manual=False, dry_run=dry_run)

    def _submit(self, target, *, attempt_count, manual, dry_run):
        config = self._prepare(target, attempt_count, manual=manual)
        key = (target.slot, target.evaluation_cutoff_time)
        attempt = {
            "slot": target.slot,
            "evaluation_cutoff_time": target.evaluation_cutoff_time.isoformat(),
            "job_name": config["TrainingJobName"],
            "attempt_count": attempt_count,
            "target": target.to_dict(),
        }
        remote = None if manual else self.jobs.describe(attempt["job_name"])
        self.observed[attempt["job_name"]] = remote
        if remote is not None:
            self.current[key] = attempt
            if remote.status in RUNNING:
                self.running.add(attempt["job_name"])
            return self._period(key, dry_run=dry_run)
        return self._submit_config(target, attempt, config, dry_run=dry_run)

    def _submit_config(self, target, attempt, config, *, dry_run):
        window = target.request_window()
        try:
            self.sources.partitions(request_source(target.request_data_spec), start=window.start, end=window.end)
        except CommittedSourceUnavailable as error:
            return self._summary(target, "Waiting", reason=str(error))
        if not exists(self.s3, target.history_uri):
            return self._summary(target, "Waiting", reason=f"Missing EMS history: {target.history_uri}")
        name = attempt["job_name"]
        if (
            self.max_running_jobs is not None
            and name not in self.running
            and len(self.running) >= self.max_running_jobs
        ):
            return self._summary(target, "Waiting", reason="Evaluation job capacity is full")
        if not dry_run and target.python_project_sources is None:
            from hotvect.offline.source_manifest import stage_python_projects

            target = replace(
                target,
                python_project_sources=stage_python_projects(
                    [{"evaluation": target.evaluation}],
                    destination_prefix=f"{self.jobs.job_uri(name)}/python-projects",
                    s3_client=self.s3,
                ),
            )
            config["HyperParameters"]["slot_evaluation_target"] = json.dumps(target.to_dict(), separators=(",", ":"))
            attempt["target"] = target.to_dict()
        self.current[(target.slot, target.evaluation_cutoff_time)] = attempt
        self.running.add(name)
        if dry_run:
            self.actions.append(
                {
                    "action": "submit",
                    "target": {
                        "slot": target.slot,
                        "evaluation_cutoff_time": target.evaluation_cutoff_time.isoformat(),
                    },
                    "attempt_count": attempt["attempt_count"],
                }
            )
            return self._summary(target, "Planned", attempt)
        try:
            submit_job_once(self.jobs, name, config)
        except JobSubmissionRejected as error:
            attempt["submission_error"] = f"Job submission rejected: {error}"
            self.running.discard(name)
            return self._summary(target, "Failed", attempt, attempt["submission_error"])
        return self._summary(target, "Running", attempt)

    @staticmethod
    def _summary(target, status, attempt=None, reason=None):
        result = {
            "target": {"slot": target.slot, "evaluation_cutoff_time": target.evaluation_cutoff_time.isoformat()},
            "status": status,
            "report_uri": target.report_uri,
        }
        if attempt is not None:
            result.update(job_name=attempt["job_name"], attempt_count=attempt["attempt_count"])
        if reason:
            result["reason"] = reason
        return result
