import hashlib
from datetime import datetime

from hotvect.extra.result_paths import result_test_time
from hotvect.sagemaker.config import validate_job_prefix, validate_training_job_name_length
from hotvect.utils import generate_runid, hexigest_as_alphanumeric


def compute_hph(hyperparameter_version: str) -> str:
    """Compute hyperparameter hash token exactly like backtest does."""
    hyperparam_hash = hashlib.md5(hyperparameter_version.encode("utf-8")).hexdigest()[:6]
    return hexigest_as_alphanumeric(hyperparam_hash)


def build_one_shot_training_job_name(*, prefix: str, hyperparameter_version: str, kind: str) -> str:
    validate_job_prefix(prefix)
    runid = generate_runid()
    hph = compute_hph(hyperparameter_version or "")
    name = f"{prefix}-{runid}-{hph}-{kind}"
    validate_training_job_name_length(name)
    return name


def build_backtest_training_job_name(
    *,
    prefix: str,
    git_commit_hash: str,
    hyperparameter_version: str,
    training_cutoff_time: datetime,
) -> str:
    validate_job_prefix(prefix)
    training_cutoff_time = result_test_time(training_cutoff_time.isoformat())
    git_hash = git_commit_hash[:6]
    hph = compute_hph(hyperparameter_version or "")
    name = f"{prefix}-{git_hash}-{hph}-{training_cutoff_time.strftime('%Y%m%dT%H%M%SZ')}"
    validate_training_job_name_length(name)
    return name
