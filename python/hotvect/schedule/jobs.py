"""Shared job observation, submission recovery and terminal-state vocabulary."""

from dataclasses import dataclass, field

RUNNING = frozenset({"InProgress", "Stopping"})
TERMINAL = frozenset({"Completed", "Failed", "Stopped"})


@dataclass(frozen=True)
class JobObservation:
    status: str
    failure_reason: str = ""
    hyperparameters: dict = field(default_factory=dict, compare=False)

    def __post_init__(self):
        if self.status not in TERMINAL | RUNNING:
            raise ValueError(f"Unknown job status: {self.status}")


class JobSubmissionRejected(Exception):
    """The backend definitively rejected creation; no remote attempt exists."""


def submit_job_once(jobs, name, config):
    """Submit a job the caller observed as absent; propagate uncertain outcomes."""
    try:
        jobs.submit(name, config)
    except JobSubmissionRejected:
        observed = jobs.describe(name)
        if observed is None:
            raise
        return observed
    return JobObservation("InProgress")


def can_retry(status, reason, attempt_count, max_attempts, retryable_failure):
    """Only failed jobs with a retryable backend cause may consume another attempt."""
    return status == "Failed" and attempt_count < max_attempts and retryable_failure(reason)
