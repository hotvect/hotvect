"""One reconciliation pass and one immutable recovery snapshot."""

from dataclasses import replace
from datetime import datetime, timezone
from time import time_ns

from hotvect.parameter_store import bound_artifacts
from hotvect.schedule.admission import validate_target
from hotvect.schedule.coordinator import TERMINAL, new_training_state
from hotvect.schedule.inputs import InputReadiness
from hotvect.schedule.state import ATTEMPT_DETAILS, recorded_target
from hotvect.training.execution import scheduled_production
from hotvect.training.preparation import Producer
from hotvect.utils import generate_runid


class TrainingRuntime:
    def __init__(
        self,
        *,
        coordinator,
        state_store,
        ems,
        prepare_target,
        observe_inputs,
        discover_targets,
        discover_initial_targets,
    ):
        self.coordinator = coordinator
        self.state_store = state_store
        self.ems = ems
        self.prepare_target = prepare_target
        self.observe_inputs = observe_inputs
        self.discover_targets = discover_targets
        self.discover_initial_targets = discover_initial_targets
        self.discovered = None
        self.unrestored = []
        self.requested = []

    def train(self, spec, *, ems_uri, token_secret_id):
        """Submit one package training job; its worker publishes and registers outputs."""
        explicit = "training_cutoff_time" in spec
        discovered = None
        if explicit:
            candidates = [spec]
        else:
            algorithm = self.ems.get_algorithm(*spec["algorithm"].split("@"))
            if algorithm.parameter_mode == "NONE":
                return {"ok": True, "status": "Ready", "parameter_mode": "NONE"}
            discovered = self.discover_initial_targets(algorithm)
            candidates = (item for item in discovered if "base_training_cutoff_time" not in item)
        name = f"{self.coordinator.job_prefix}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{generate_runid()}"
        try:
            for candidate in candidates:
                prepared = self._prepare(candidate, initial_training=True)
                if prepared.is_complete():
                    # Reuse needs only verification/registration calls, no training job.
                    self.coordinator.admit(prepared)
                    report = self.coordinator.tick(self.observe_inputs, submit_new=False)
                    if not all(target["status"] == "Succeeded" for target in report):
                        raise RuntimeError(f"Published parameters are unavailable: {report}")
                    return {"ok": True, "status": "Ready", "training_cutoff_time": candidate["training_cutoff_time"]}
                if prepared.blocked:
                    missing_shared = any(
                        not prepared.can_produce(path) and not prepared.has_parameter_source(path)
                        for path in prepared.nodes
                    )
                    invalid_owned = any(
                        prepared.can_produce(path) and not prepared.has_parameter_source(path)
                        for path in prepared.blocked
                    )
                    if explicit or invalid_owned or not missing_shared:
                        raise ValueError(f"Cannot train the package: {prepared.blocked}")
                    continue
                plans = prepared.ready_jobs(
                    ready_inputs=self.observe_inputs(prepared).ready, running=set(), attempt_id=name
                )
                if len(plans) == 1 and plans[0][0].root == spec["algorithm"]:
                    break
            else:
                raise ValueError(
                    "No eligible package training cutoff with all inputs ready and shared parameters available"
                )
        finally:
            if hasattr(discovered, "close"):
                discovered.close()
        plan, _ = plans[0]
        plan = replace(plan, initial_training=True)
        if prepared.nodes[plan.root].profile.get("backend") == "databricks":
            raise ValueError("Databricks state publication requires a tracked training tick")
        config = self.coordinator.jobs.prepare(plan, prepared, name)
        config["HyperParameters"].update(ems_uri=ems_uri, ems_token_secret_id=token_secret_id)
        try:
            self.coordinator.jobs.submit(name, config)
        except Exception as error:
            error.add_note(f"SageMaker job name: {name}; inspect it before retrying an uncertain submission")
            raise
        return {
            "ok": True,
            "status": "Submitted",
            "job_name": name,
            "training_cutoff_time": candidate["training_cutoff_time"],
        }

    def run(self, *, dry_run=False):
        started_at = time_ns()
        previous = self.state_store.read()
        errors = self.restore(previous)

        def checkpoint():
            nonlocal started_at
            self.state_store.write(self.record(), started_at=started_at)
            started_at += 1  # Keep this tick's checkpoints ordered within its original start time.

        self.coordinator.checkpoint = None if dry_run else checkpoint
        try:
            return self._run(dry_run=dry_run, errors=errors)
        finally:
            # Save known effects even after a failed submission/observation.
            self.coordinator.checkpoint = None
            if not dry_run:
                self.state_store.write(self.record(), started_at=started_at)

    def submit(self, *, worker_registration, dry_run=False):
        """Submit ready work once without reading or writing scheduler recovery state."""
        self.restore({"targets": []})
        try:
            report = self._run(dry_run=dry_run, errors=[], worker_registration=worker_registration)
        except Exception as error:
            names = [name for item in self.coordinator.state["targets"] for name in item["attempts"]]
            if names:
                error.add_note(f"SageMaker job names: {names}; inspect these jobs before repeating the command")
            raise
        if dry_run:
            return report
        return [
            {"target": item["preparation"].target_spec(), **result, "jobs": list(item["attempts"])}
            for item, result in zip(self.coordinator.state["targets"], report)
        ] + self.deferred

    def record(self):
        """Carry unresolved attempts."""
        state = self.coordinator.state
        targets = list(self.unrestored)
        for item in state["targets"]:
            prepared = item["preparation"]
            for name, attempt in item["attempts"].items():
                terminal = attempt["status"] in TERMINAL
                if terminal:
                    if self.coordinator._status(prepared) == "Succeeded":
                        continue
                    reconciled = attempt["status"] == "Completed" and all(
                        path in prepared.bindings
                        and (
                            not prepared.is_target(path)
                            or all(
                                selected.parameter_id in state["registered"]
                                for _, selected in bound_artifacts(prepared.requirement(path), prepared.bindings[path])
                            )
                        )
                        for path, output in attempt["plan"]["produce"].items()
                        if output["publish"]
                    )
                    if reconciled:
                        continue
                    requested = self.discovered is None or any(prepared.matches(spec) for spec in self.discovered)
                    if (
                        attempt["status"] != "Completed"
                        and not requested
                        and self.coordinator._status(prepared) != "Active"
                    ):
                        continue
                if terminal and any(
                    other is not attempt
                    and other["plan"]["root"] == attempt["plan"]["root"]
                    and other["attempt_count"] > attempt["attempt_count"]
                    for other in item["attempts"].values()
                ):
                    continue
                targets.append(
                    {
                        **prepared.target_spec(),
                        "root": attempt["plan"]["root"],
                        "produce": {path: output["publish"] for path, output in attempt["plan"]["produce"].items()},
                        "job_name": name,
                        "attempt_count": attempt["attempt_count"],
                        **{key: attempt[key] for key in ATTEMPT_DETAILS if key in attempt},
                    }
                )
        return {"targets": targets}

    def restore(self, record):
        """Rebuild attempts from the tick record and check their existence on the recorded backend."""
        self.coordinator.state = new_training_state()
        self.coordinator.actions = []
        self.deferred = []
        self.discovered = None
        self.unrestored = []
        pending = []
        unsubmitted = set()
        for saved in record["targets"]:
            validate_target(recorded_target(saved))
            terminal = any(key in saved for key in ("completed_parameters", "submission_error", "output_error"))
            if not terminal and self.coordinator.jobs_for(saved).describe(saved["job_name"]) is None:
                unsubmitted.add(saved["job_name"])
            pending.append(saved)

        errors = []
        while pending:
            spec = recorded_target(pending[0])
            rows = [saved for saved in pending if recorded_target(saved) == spec]
            try:
                prepared = self._prepare(spec)
                rows = [
                    saved
                    for saved in pending
                    if recorded_target(saved) == spec or prepared.matches(recorded_target(saved))
                ]
                if any(prepared.matches(recorded_target(saved)) for saved in self.unrestored):
                    raise ValueError("Another recorded job for this target could not be restored")
                attempts = {}
                for saved in rows:
                    name = saved["job_name"]
                    plan = prepared.job_plan(
                        saved["root"],
                        scheduled_production(
                            name,
                            saved["produce"],
                            {path: node.generation for path, node in prepared.nodes.items()},
                        ),
                    )
                    for path, output in plan.produce.items():
                        key = (
                            prepared.producer_for.get(path)
                            or prepared.equivalent_producer(path)
                            or prepared.producer_id(path)
                        )
                        prepared.producer_for[path] = key
                        if not prepared.is_satisfied(path):
                            producer = prepared.producers.setdefault(key, Producer(path, [path], output.publish))
                            producer.occurrence = path
                            producer.output_target |= output.publish
                    # Reconciliation observes terminal jobs and recovers their outputs too.
                    attempts[name] = {
                        "plan": {"root": plan.root, "produce": plan.to_dict()["produce"]},
                        "status": None if name in unsubmitted else "InProgress",
                        "attempt_count": saved["attempt_count"],
                        **{key: saved[key] for key in ATTEMPT_DETAILS if key in saved},
                    }
                    failure = saved.get("submission_error") or saved.get("output_error")
                    if failure:
                        attempts[name].update(status="Failed", failure_reason=failure)
                index = self.coordinator.admit(prepared)
                self.coordinator.state["targets"][index]["attempts"].update(attempts)
            except Exception as error:
                error.add_note(f"Restoring training target {spec}; jobs: {[row['job_name'] for row in rows]}")
                errors.append(error)
                self.unrestored.extend(rows)
                self.deferred.append({"target": spec, "status": "Failed", "reason": str(error)})
            pending = [saved for saved in pending if saved not in rows]
        return errors

    def _prepare(self, spec, *, initial_training=False):
        return self.prepare_target(
            spec=spec,
            algorithm=self.ems.get_algorithm(*spec["algorithm"].split("@")),
            initial_training=initial_training,
        )

    def _run(self, *, dry_run=False, errors, worker_registration=None):
        # Recover recorded attempts/publications before inspecting new sources.
        # This first pass deliberately submits no newly planned jobs.
        try:
            self.coordinator.tick(lambda _: InputReadiness(), submit_new=False, dry_run=dry_run)
        except ExceptionGroup as error:
            errors.extend(error.exceptions)
        discovered = []
        discovery_errors = []
        # A discovery failure must not stop existing jobs from progressing.
        try:
            for spec in self.discover_targets():
                discovered.append(spec)
        except Exception as error:
            discovery_errors.append(error)
        requested = list(discovered)
        self.requested = requested
        for spec in requested:
            try:
                self._admit(spec)
            except Exception as error:
                error.add_note(f"Admitting training target {spec}")
                errors.append(error)
        if not discovery_errors:
            self.discovered = requested
            self.coordinator.state["targets"] = [
                item
                for item in self.coordinator.state["targets"]
                if any(attempt["status"] not in TERMINAL for attempt in item["attempts"].values())
                or any(item["preparation"].matches(spec) for spec in requested)
                # Publication validation/registration must finish even if discovery moved on.
                or (item["preparation"].is_complete() and self.coordinator._status(item["preparation"]) == "Active")
            ]
        errors.extend(discovery_errors)

        def observe(prepared):
            # Superseded targets retain running jobs for recovery, but launch no new work.
            if not any(prepared.matches(spec) for spec in requested):
                return InputReadiness()
            return self.observe_inputs(prepared)

        try:
            report = self.coordinator.tick(observe, dry_run=dry_run, worker_registration=worker_registration)
        except ExceptionGroup as error:
            errors.extend(error.exceptions)
            report = self.coordinator.summary(self.coordinator.readiness)
        results = list(zip(self.coordinator.preparations().values(), report))
        failures = [
            str(result["outcomes"])
            for prepared, result in results
            if result["status"] == "Failed" and any(prepared.matches(spec) for spec in requested)
        ]
        if failures:
            errors.append(RuntimeError("Training targets failed: " + "; ".join(failures)))
        if dry_run:

            def messages(error):
                if isinstance(error, ExceptionGroup):
                    return [message for child in error.exceptions for message in messages(child)]
                return ["; ".join([str(error), *getattr(error, "__notes__", [])])]

            return {
                "view": "live",
                "targets": [{"target": prepared.target_spec(), **result} for prepared, result in results]
                + self.deferred,
                "actions": self.coordinator.actions,
                "errors": [message for error in errors for message in messages(error)],
            }
        if errors:
            raise ExceptionGroup("Training reconciliation failed", errors)
        return [result for _, result in results]

    def _admit(self, spec):
        prepared = next(
            (prepared for prepared in self.coordinator.preparations().values() if prepared.matches(spec)),
            None,
        )
        if prepared is None:
            prepared = self._prepare(spec)
        if any(prepared.matches(recorded_target(saved)) for saved in self.unrestored):
            return
        missing = [
            path
            for path in prepared.nodes
            if not prepared.can_produce(path) and not prepared.has_parameter_source(path)
        ]
        if missing:
            for path in missing:
                child = prepared.target_spec(path)
                if child not in self.requested:
                    self.requested.append(child)
                self._admit(child)
            self.deferred.append(
                {
                    "target": spec,
                    "status": "Waiting",
                    "reason": "No suitable published shared parameter for: " + ", ".join(missing),
                }
            )
            return
        self.coordinator.admit(prepared)
