"""Reconcile recorded targets against jobs and final parameters, without persistence."""

import zipfile
from dataclasses import asdict, replace
from datetime import datetime, timezone

from hotvect.parameter_store import bound_artifacts, same_requirement
from hotvect.schedule.jobs import TERMINAL, JobObservation, JobSubmissionRejected, can_retry, submit_job_once
from hotvect.training.execution import ProducedParameter, scheduled_production
from hotvect.utils import generate_runid


def new_training_state():
    return {
        "targets": [],
        "registered": [],
    }


def recorded_attempts(state):
    for index, target in enumerate(state["targets"]):
        for name, attempt in target["attempts"].items():
            yield index, name, attempt


def producers_with_status(state, include):
    return {
        producer
        for index, _, attempt in recorded_attempts(state)
        if include(attempt["status"])
        for producer in attempt_producers(state["targets"][index], attempt)
    }


def attempts_exhausted(state, producer, max_attempts, retryable_failure):
    attempts = [
        item
        for index, _, item in recorded_attempts(state)
        if producer in attempt_producers(state["targets"][index], item)
    ]
    if any(item["status"] not in TERMINAL for item in attempts):
        return False
    return any(
        not can_retry(
            item["status"], item.get("failure_reason", ""), item["attempt_count"], max_attempts, retryable_failure
        )
        for item in attempts
    )


def target_summary(prepared, state, max_attempts, retryable_failure, readiness=None, deferred=False):
    """Derive a diagnostic view; none of these decisions belongs in the tick record."""
    root = prepared.root
    if root not in prepared.nodes:
        outcome = {"status": "Succeeded", "parameter_mode": "NONE"}
    elif root in prepared.blocked:
        outcome = {"status": "Failed", "reason": prepared.blocked[root]}
    elif root in prepared.bindings:
        binding = prepared.bindings[root]
        registered = all(
            selected.parameter_id in state["registered"]
            for _, selected in bound_artifacts(prepared.requirement(root), binding)
        )
        status = "Succeeded" if registered else "Published"
        outcome = {"status": status, "parameter": binding.to_dict()}
    else:
        running = producers_with_status(state, lambda status: status not in TERMINAL)
        planned = producers_with_status(state, lambda status: status == "Planned")
        producers = {
            prepared.producer_for[path]
            for path in prepared.nodes
            if path in prepared.producer_for and not prepared.is_satisfied(path)
        }
        reasons = [prepared.blocked[path] for path in sorted(prepared.blocked)]
        if reasons or any(attempts_exhausted(state, key, max_attempts, retryable_failure) for key in producers):
            outcome = {"status": "Failed", "reason": "; ".join(reasons) or "Producer attempts exhausted"}
        elif producers & running:
            outcome = {"status": "Running" if producers & (running - planned) else "Planned"}
        else:
            for key in sorted(producers):
                producer = prepared.producers[key]
                if readiness is not None and not set(producer.aliases) & readiness.ready:
                    reasons.extend(
                        f"{path}: {readiness.blocked[path]}" for path in producer.aliases if path in readiness.blocked
                    )
                    if not any(path in readiness.blocked for path in producer.aliases):
                        reasons.append(f"Inputs or parameter history not ready: {producer.occurrence}")
            if not reasons and deferred:
                reasons.append("Waiting for running-job capacity (max_running_jobs)")
            outcome = {
                "status": "Waiting",
                "reason": "; ".join(reasons) or "No active job; tick checks current readiness",
            }
    status = outcome["status"] if outcome["status"] in {"Succeeded", "Failed"} else "Active"
    return {"status": status, "outcomes": {root: outcome}}


def _published_producers(preparations):
    return {
        key: prepared.bindings[producer.occurrence]
        for prepared in preparations
        for key, producer in prepared.producers.items()
        if producer.occurrence in prepared.bindings
    }


def attempt_producers(target, attempt):
    return {target["preparation"].producer_for[path]: path for path in attempt["plan"]["produce"]}


def attempt_plan(target, attempt):
    plan = attempt["plan"]
    return target["preparation"].job_plan(
        plan["root"],
        {path: ProducedParameter(**value) for path, value in plan["produce"].items()},
    )


class TrainingCoordinator:
    def __init__(
        self,
        *,
        parameter_store,
        jobs,
        register_output,
        job_prefix,
        max_attempts,
        max_running_jobs=None,
        databricks=None,
    ):
        """Inject deployment integrations, not policy overrides.

        This planner state is in memory only; TrainingRuntime saves a minimal
        recovery record. jobs constructs native invocations, observes jobs and submits an
        attempt; databricks does so for attempts recorded with that backend. Unknown
        submission outcomes retain the name for reconciliation. Definitive rejection
        raises JobSubmissionRejected.
        """
        self.store = parameter_store
        self.jobs = jobs
        self.databricks = databricks
        self.register_output = register_output
        self.job_prefix = job_prefix
        self.max_attempts = max_attempts
        self.max_running_jobs = max_running_jobs
        self.deferred = set()
        self.state = new_training_state()
        self.actions = []
        self.checkpoint = None

    def preparations(self):
        return {index: target["preparation"] for index, target in enumerate(self.state["targets"])}

    def jobs_for(self, attempt):
        return self.databricks if attempt.get("backend") == "databricks" else self.jobs

    def retryable_failure(self, reason):
        return self.jobs.retryable_failure(reason) or (
            self.databricks is not None and self.databricks.retryable_failure(reason)
        )

    def summary(self, ready_inputs=None):
        return [
            target_summary(
                prepared,
                self.state,
                self.max_attempts,
                self.retryable_failure,
                ready_inputs.get(key) if ready_inputs is not None else None,
                key in self.deferred,
            )
            for key, prepared in self.preparations().items()
        ]

    def _status(self, prepared):
        return target_summary(prepared, self.state, self.max_attempts, self.retryable_failure)["status"]

    def admit(self, preparation):
        for index, existing in self.preparations().items():
            if preparation.same_target(existing):
                return index
        preparations = self.preparations()
        self._validate_shared(
            [preparation, *(item for item in preparations.values() if self._status(item) == "Active")]
        )
        self.state["targets"].append({"preparation": preparation, "attempts": {}})
        return len(self.state["targets"]) - 1

    def _active_outputs(self):
        return {
            key: ProducedParameter(**attempt["plan"]["produce"][path])
            for index, _, attempt in recorded_attempts(self.state)
            if attempt["status"] not in TERMINAL
            for key, path in attempt_producers(self.state["targets"][index], attempt).items()
        }

    def tick(self, observe_ready_inputs, *, submit_new=True, dry_run=False, worker_registration=None):
        """One bounded reconciliation pass; waiting belongs outside the worker.

        observe_ready_inputs(preparation) returns ready paths and blocker reasons.
        It runs after publication recovery so
        newly bound subtrees do not trigger unnecessary raw-data checks.
        """
        preparations = self.preparations()
        publications = _published_producers(preparations.values())
        reconciliation_errors = self._reconcile_attempts(preparations, publications, dry_run=dry_run)
        for preparation in preparations.values():
            for producer_id in preparation.producers:
                if producer_id in publications:
                    preparation.completed(producer_id, publications[producer_id])
        unavailable = self._resolve_unbound(preparations, publications, reconciliation_errors)
        unavailable |= self._resolve_external(preparations, reconciliation_errors)
        running = producers_with_status(self.state, lambda status: status not in TERMINAL)
        ready_inputs = {}
        self.readiness = ready_inputs
        self.deferred = set()
        active_jobs = sum(1 for _, _, attempt in recorded_attempts(self.state) if attempt["status"] not in TERMINAL)
        for index, preparation in preparations.items():
            if self._status(preparation) != "Active" or index in unavailable:
                continue
            try:
                ready_inputs[index] = observe_ready_inputs(preparation)
            except Exception as error:
                error.add_note(f"Observing inputs for {preparation.root} at {preparation.training_cutoff_time}")
                reconciliation_errors.append(error)
                if isinstance(error, ValueError):
                    preparation.blocked[preparation.root] = str(error)
                continue
        # Under max_running_jobs, the oldest targets go first so patch chains fill contiguously.
        for index, preparation in sorted(preparations.items(), key=lambda item: (item[1].boundary(), item[0])):
            if not submit_new or self._status(preparation) != "Active":
                continue
            if index not in ready_inputs:
                continue
            if preparation.is_complete():
                continue
            if self._at_capacity(active_jobs):
                self.deferred.add(index)
                continue
            try:
                run_id = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{generate_runid()}"
                plans = preparation.ready_jobs(
                    ready_inputs=ready_inputs[index].ready,
                    running=running,
                    attempt_id=run_id,
                )
            except ValueError as error:
                preparation.blocked[preparation.root] = str(error)
                reconciliation_errors.append(error)
                continue
            for plan_index, (plan, producers) in enumerate(plans):
                if any(
                    attempts_exhausted(self.state, producer, self.max_attempts, self.retryable_failure)
                    for producer in producers
                ):
                    continue
                if self._at_capacity(active_jobs):
                    self.deferred.add(index)
                    break
                name = f"{self.job_prefix}-{run_id}-{plan_index}"
                plan = replace(
                    plan,
                    produce=scheduled_production(
                        name,
                        {path: output.publish for path, output in plan.produce.items()},
                        plan.generations,
                    ),
                )
                attempt_count = 1 + max(
                    (
                        attempt["attempt_count"]
                        for owner, _, attempt in recorded_attempts(self.state)
                        if producers.keys() & attempt_producers(self.state["targets"][owner], attempt).keys()
                    ),
                    default=0,
                )
                spark = preparation.nodes[plan.root].profile.get("backend") == "databricks"
                attempt = {
                    "plan": {
                        "root": plan.root,
                        "produce": {path: asdict(output) for path, output in plan.produce.items()},
                    },
                    "status": None,
                    "attempt_count": attempt_count,
                    **({"backend": "databricks"} if spark else {}),
                }
                try:
                    if spark and worker_registration is not None:
                        raise ValueError("Databricks state publication requires a tracked training tick")
                    attempt["config"] = self.jobs_for(attempt).prepare(plan, preparation, name, dry_run=dry_run)
                    if worker_registration is not None:
                        attempt["config"]["HyperParameters"].update(worker_registration)
                except Exception as error:
                    error.add_note(f"Preparing job for {preparation.root} at {preparation.training_cutoff_time}")
                    reconciliation_errors.append(error)
                    if isinstance(error, ValueError):
                        preparation.blocked[plan.root] = str(error)
                    continue
                self.state["targets"][index]["attempts"][name] = attempt
                running.update(producers)
                active_jobs += 1
                try:
                    self._submit(index, name, dry_run=dry_run)
                except Exception as error:
                    error.add_note(f"Submitting training job {name}")
                    reconciliation_errors.append(error)
        # Register after dispatch so an EMS outage does not block consumers of published artifacts.
        registration_errors = []
        for index, preparation in preparations.items():
            if index in unavailable:
                continue
            for path, binding in preparation.bindings.items():
                # Shared children own registered publications independently of
                # their parent. Private internal production is not an EMS target.
                if preparation.is_target(path) and path not in preparation.blocked:
                    # A reused parent can cover shared children that still need their own registration.
                    for requirement, selected in bound_artifacts(preparation.requirement(path), binding):
                        error = self._try_register(requirement, selected, dry_run=dry_run)
                        if error is not None:
                            registration_errors.append(error)
        errors = reconciliation_errors + registration_errors
        if errors:
            message = (
                "Training reconciliation failed" if reconciliation_errors else "Training output registration failed"
            )
            raise ExceptionGroup(message, errors)
        return self.summary(ready_inputs if submit_new else None)

    def _resolve_external(self, preparations, errors):
        """Check external dependency readiness afresh; these selections are never persisted or sent to jobs."""
        unavailable = set()
        for index, prepared in preparations.items():
            external = set()
            for path in sorted(prepared.nodes, key=lambda value: (value.count("/"), value)):
                if path == prepared.root or prepared.has_parameter_source(path):
                    continue
                if any(path.startswith(parent + "/") for parent in external):
                    continue
                external.add(path)
                reason = f"No suitable published parameter for external dependency {path}"
                try:
                    binding = self.store.resolve(prepared.requirement(path))
                except Exception as error:
                    error.add_note(f"Checking external dependency {path}")
                    errors.append(error)
                    unavailable.add(index)
                    continue
                if binding is None:
                    prepared.blocked[path] = reason
                else:
                    prepared.bindings[path] = binding
                    if prepared.blocked.get(path) == reason:
                        del prepared.blocked[path]
        return unavailable

    def _resolve_unbound(self, preparations, publications, errors):
        """Adopt compatible publications; concrete child selection belongs to the worker."""
        running = self._active_outputs()
        unavailable = set()
        for index, prepared in preparations.items():
            if self._status(prepared) == "Succeeded":
                continue
            for key, producer in sorted(prepared.producers.items(), key=lambda item: len(item[1].occurrence)):
                path = producer.occurrence
                if key in running or prepared.is_satisfied(path):
                    continue
                if any(blocked == path or blocked.startswith(path + "/") for blocked in prepared.blocked):
                    continue
                requirement = prepared.requirement(path)
                try:
                    binding = self.store.resolve(requirement)
                except Exception as error:
                    error.add_note(f"Resolving parameters for {path} at {prepared.training_cutoff_time}")
                    errors.append(error)
                    unavailable.add(index)
                    break  # Unknown is never a cache miss or authorization to train.
                if binding is not None:
                    publications[key] = binding
                    for consumer in preparations.values():
                        if key in consumer.producers:
                            consumer.completed(key, binding)
        return unavailable

    def _validate_shared(self, preparations):
        shared = {}
        for prepared in preparations:
            for path, node in prepared.nodes.items():
                if node.scope != "shared":
                    continue
                key = (
                    node.generation.training_cutoff_time,
                    node.definition["algorithm_name"],
                    node.definition["algorithm_version"],
                )
                value = prepared.requirement(path)
                if key in shared and not same_requirement(shared[key], value):
                    raise ValueError(f"Conflicting shared parameter across active targets: {key[1]}")
                shared[key] = value

    def _at_capacity(self, active_jobs):
        return self.max_running_jobs is not None and active_jobs >= self.max_running_jobs

    def _submit(self, index, name, *, dry_run=False):
        target = self.state["targets"][index]
        attempt = target["attempts"][name]
        jobs = self.jobs_for(attempt)
        existing = jobs.describe(name)
        if existing is None:
            if dry_run:
                prepared = target["preparation"]
                self.actions.append(
                    {
                        "action": "submit",
                        "target": prepared.target_spec(attempt["plan"]["root"]),
                        "origin": prepared.target_spec(),
                        "produces": [prepared.target_spec(path) for path in attempt["plan"]["produce"]],
                        "attempt_count": attempt["attempt_count"],
                        **({"backend": "databricks"} if attempt.get("backend") == "databricks" else {}),
                    }
                )
                # Simulate ownership for subsequent targets in this pass. The runtime
                # never persists dry-run attempts or reserves their generated IDs.
                attempt["status"] = "Planned"
                return
            try:
                if "config" not in attempt:
                    attempt["config"] = jobs.prepare(
                        attempt_plan(target, attempt),
                        target["preparation"],
                        name,
                        dry_run=dry_run,
                    )
                if attempt.get("backend") == "databricks" and self.checkpoint:
                    self.checkpoint()
                submit_job_once(jobs, name, attempt["config"])
            except JobSubmissionRejected as error:
                attempt["status"] = "Failed"
                attempt["failure_reason"] = f"Job submission rejected: {error}"
                attempt["submission_error"] = attempt["failure_reason"]
                return
            # A lost response leaves status unknown. If the tick saves this row,
            # its next observer describes the same name before resubmitting.
            attempt["status"] = "InProgress"
        else:
            # Keep the attempt active until output recovery confirms its terminal status.
            # A transient read failure must not make a completed rebuild eligible
            # for another submission on the next tick.
            attempt["status"] = "InProgress"

    def _reconcile_attempts(self, preparations, publications, *, dry_run=False):
        errors = []
        for index, name, attempt in recorded_attempts(self.state):
            target = self.state["targets"][index]
            if attempt["status"] in TERMINAL:
                continue
            if attempt["status"] is None:
                try:
                    self._submit(index, name, dry_run=dry_run)
                except Exception as error:
                    error.add_note(f"Recovering training job submission {name}")
                    errors.append(error)
                    continue
                if attempt["status"] in TERMINAL or attempt["status"] == "Planned":
                    continue
            try:
                remote = (
                    JobObservation("Completed")
                    if "completed_parameters" in attempt
                    else self.jobs_for(attempt).describe(name)
                )
                if remote is None:
                    raise ValueError(f"Previously submitted job disappeared: {name}")
            except Exception as error:
                error.add_note(f"Observing training job {name}")
                errors.append(error)
                continue
            preparation = preparations[index]
            plan = attempt_plan(target, attempt)
            invalid_outputs = []
            recovery_pending = False
            reported = None
            result_error = None
            if remote.status == "Completed":
                try:
                    if "completed_parameters" in attempt:
                        reported = {
                            path: {"parameter_id": parameter_id}
                            for path, parameter_id in attempt["completed_parameters"].items()
                        }
                    elif attempt.get("backend") == "databricks":
                        reported = self.databricks.outputs(name, preparation, plan, dry_run=dry_run)
                        if reported is None:  # Dry run: the remote state is ready to package and publish.
                            action = {
                                "action": "publish",
                                "job_name": name,
                                "target": preparation.target_spec(plan.root),
                            }
                            if action not in self.actions:
                                self.actions.append(action)
                            continue
                    else:
                        reported = self.jobs.outputs(name)
                except (FileNotFoundError, ValueError, zipfile.BadZipFile) as error:
                    result_error = str(error)
                    errors.append(error)
                except Exception as error:
                    error.add_note(f"Reading completed training result {name}")
                    errors.append(error)
                    continue
            for producer, path in attempt_producers(target, attempt).items():
                if not plan.produce[path].publish or producer in publications:
                    continue
                requirement = preparation.requirement(path)
                if reported is not None and path not in reported:
                    invalid_outputs.append(f"Completed job did not report required parameter: {path}")
                    continue
                parameter_id = (
                    reported[path]["parameter_id"] if reported is not None else plan.produce[path].parameter_id
                )
                uri = self.store.uri_for(requirement, parameter_id)
                try:
                    artifact = self.store.inspect(uri)
                    binding = artifact.bind(requirement)
                except FileNotFoundError:
                    continue
                except (ValueError, zipfile.BadZipFile) as error:
                    invalid_outputs.append(f"Invalid published output {uri}: {error}")
                    errors.append(ValueError(invalid_outputs[-1]))
                    continue
                except Exception as error:
                    error.add_note(f"Recovering training output {uri}")
                    errors.append(error)
                    recovery_pending = True
                    continue
                publications[producer] = binding
            if recovery_pending:
                # A transient read failure does not authorize a replacement job.
                continue
            status = remote.status
            if result_error is not None:
                status = "Failed"
                attempt["failure_reason"] = result_error
                if attempt.get("backend") == "databricks":
                    attempt["output_error"] = result_error
            elif status in {"Failed", "Stopped"}:
                reason = remote.failure_reason
                attempt["failure_reason"] = reason or f"Job backend reported {status} without a retryable cause"
            if status == "Completed" and any(
                plan.produce[path].publish and producer not in publications
                for producer, path in attempt_producers(target, attempt).items()
            ):
                status = "Failed"
                attempt["failure_reason"] = (
                    "; ".join(invalid_outputs) or f"Completed job is missing a required final output: {name}"
                )
            if invalid_outputs and status in TERMINAL:
                status = "Failed"
                attempt["failure_reason"] = "; ".join(invalid_outputs)
            if status == "Completed":
                attempt["completed_parameters"] = {
                    path: publications[producer].parameter_id
                    for producer, path in attempt_producers(target, attempt).items()
                    if plan.produce[path].publish
                }
            attempt["status"] = status
        return errors

    def _try_register(self, requirement, binding, *, dry_run=False):
        uri = self.store.uri_for(requirement, binding.parameter_id)
        if binding.parameter_id in self.state["registered"]:
            return
        try:
            already_registered = self.register_output(requirement, binding, uri, dry_run=dry_run)
        except Exception as error:
            return error
        if dry_run and not already_registered:
            action = {
                "action": "register",
                "algorithm": f"{requirement.definition['algorithm_name']}@{requirement.definition['algorithm_version']}",
                "parameter_id": binding.parameter_id,
            }
            if action not in self.actions:
                self.actions.append(action)
            return
        self.state["registered"].append(binding.parameter_id)
