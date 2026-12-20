"""Shared instance preferences and SageMaker submission policy."""

import logging

from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)


def create_training_job_with_instance_fallbacks(client, job_definition, fallbacks, *, before_submit=None):
    """Advance only after AWS rejects creation with ResourceLimitExceeded."""
    instance_types = [job_definition["ResourceConfig"]["InstanceType"], *fallbacks]
    for index, instance_type in enumerate(instance_types):
        job_definition["ResourceConfig"]["InstanceType"] = instance_type
        if index:
            logger.warning(
                "Retrying SageMaker job %s with fallback instance type %s after ResourceLimitExceeded",
                job_definition["TrainingJobName"],
                instance_type,
            )
        if before_submit is not None:
            before_submit(index)
        try:
            return client.create_training_job(**job_definition)
        except ClientError as error:
            if error.response["Error"]["Code"] != "ResourceLimitExceeded" or index == len(instance_types) - 1:
                raise
