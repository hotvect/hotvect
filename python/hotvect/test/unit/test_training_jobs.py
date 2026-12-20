"""SageMaker execution and control-storage boundaries for the Hotvect coordinator."""

import pytest
from botocore.exceptions import ClientError

from hotvect.schedule.aws import SageMakerJobIntegration
from hotvect.schedule.jobs import JobSubmissionRejected
from hotvect.test.unit.test_training_coordinator import Ledger


def missing(operation):
    return ClientError(
        {"Error": {"Code": "ValidationException", "Message": "Requested resource not found."}},
        operation,
    )


@pytest.mark.parametrize(
    "detail",
    [
        {"Code": "ValidationException", "Message": "Invalid training job name"},
        {"Code": "AccessDeniedException", "Message": "Denied"},
    ],
)
def test_describe_errors_are_not_job_absence(monkeypatch, detail):
    cloud = SageMaker(Ledger())
    backend = SageMakerJobIntegration("s3://test/jobs", None, cloud)

    def fail(**kwargs):
        raise ClientError({"Error": detail}, "DescribeTrainingJob")

    monkeypatch.setattr(cloud, "describe_training_job", fail)
    with pytest.raises(ClientError):
        backend.describe("example-job")


class SageMaker:
    def __init__(self, ledger):
        self.jobs = {}
        self.configs = {}
        self.ledger = ledger
        self.lose_response = False
        self.submissions = 0
        self.failure_reasons = {}

    def describe_training_job(self, *, TrainingJobName):
        if TrainingJobName not in self.jobs:
            raise missing("DescribeTrainingJob")
        return {
            **self.configs[TrainingJobName],
            "TrainingJobStatus": self.jobs[TrainingJobName],
            "FailureReason": self.failure_reasons.get(
                TrainingJobName, "AlgorithmError: deterministic training failure"
            ),
        }

    def create_training_job(self, **config):
        name = config["TrainingJobName"]
        assert name not in self.jobs
        self.configs[name] = config
        self.jobs[name] = "InProgress"
        self.submissions += 1
        if self.lose_response:
            self.lose_response = False
            raise TimeoutError("Submission response lost")

    def get_paginator(self, operation):
        raise AssertionError("Reconciliation must not scan account job history")


@pytest.mark.parametrize(
    "code,rejected",
    [
        ("ValidationException", True),
        ("AccessDeniedException", True),
        ("InternalFailure", False),
        ("ResourceLimitExceeded", False),
        ("ThrottlingException", False),
    ],
)
def test_submission_only_releases_ownership_for_definitive_rejection(monkeypatch, code, rejected):
    cloud = SageMaker(Ledger())
    backend = SageMakerJobIntegration("s3://test/jobs", None, cloud)

    def fail(**kwargs):
        raise ClientError({"Error": {"Code": code, "Message": "test"}}, "CreateTrainingJob")

    monkeypatch.setattr(cloud, "create_training_job", fail)
    with pytest.raises(JobSubmissionRejected if rejected else ClientError):
        backend.submit("job", {"TrainingJobName": "job", "ResourceConfig": {"InstanceType": "ml.m5.xlarge"}})
