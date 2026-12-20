"""Shared scheduling configuration and operational job overrides."""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from packaging.specifiers import InvalidSpecifier, SpecifierSet

from hotvect.extra import config as hv_config
from hotvect.s3_utils import require_s3_uri, s3_prefixes_overlap
from hotvect.schedule.requests import validate_scheduled_job_definition
from hotvect.schedule.slots import SlotEvaluationConfig


def _job_override_selector(selector):
    match = re.fullmatch(r"([\w.-]+)@(.+)", selector)
    if match is None:
        raise ValueError(f"Job override requires algorithm@version-specifier: {selector}")
    try:
        versions = SpecifierSet(match[2])
    except InvalidSpecifier as error:
        raise ValueError(f"Invalid job override version specifier: {selector}") from error
    if not versions:
        raise ValueError(f"Job override requires a nonempty version specifier: {selector}")
    return match[1], versions


@dataclass(frozen=True)
class ScheduleConfig:
    data_environment: str
    control_prefix: str
    job_name_prefix: str
    sagemaker_training_job_definition: dict[str, Any]
    parameter_store: str | None = None
    sagemaker_training_job_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)
    max_attempts: int = 2
    max_running_jobs: int | None = None
    domain_model_jar_s3_uris: list[str] = field(default_factory=list)
    slot_evaluation: SlotEvaluationConfig | None = None
    aws_profile: str | None = None
    aws_region: str | None = None
    raw_config: dict[str, Any] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self):
        if not isinstance(self.data_environment, str) or not self.data_environment:
            raise ValueError("schedule.data_environment must select an input data environment")
        bucket, key = require_s3_uri(self.control_prefix)
        if not key.strip("/"):
            raise ValueError("schedule.control_prefix requires an explicit non-root S3 prefix")
        object.__setattr__(self, "control_prefix", f"s3://{bucket}/{key.rstrip('/')}")
        prefix = self.job_name_prefix
        if not isinstance(prefix, str) or len(prefix) > 24 or not prefix.replace("-", "").isalnum():
            raise ValueError("schedule.job_name_prefix must be 1-24 alphanumeric or hyphen characters")
        if not isinstance(self.sagemaker_training_job_definition, dict):
            raise ValueError("schedule.sagemaker_training_job_definition must be an object")
        validate_scheduled_job_definition(self.sagemaker_training_job_definition)
        if not isinstance(self.sagemaker_training_job_overrides, dict):
            raise ValueError("schedule.sagemaker_training_job_overrides must be an object")
        for selector, override in self.sagemaker_training_job_overrides.items():
            _job_override_selector(selector)
            if not isinstance(override, dict):
                raise ValueError(f"Job override for {selector} must be an object")
            validate_scheduled_job_definition(override)
        if type(self.max_attempts) is not int or self.max_attempts < 1:
            raise ValueError("schedule.max_attempts must be a positive integer")
        if self.max_running_jobs is not None and (type(self.max_running_jobs) is not int or self.max_running_jobs < 1):
            raise ValueError("schedule.max_running_jobs must be a positive integer")
        if not isinstance(self.domain_model_jar_s3_uris, list) or not all(
            isinstance(uri, str) for uri in self.domain_model_jar_s3_uris
        ):
            raise ValueError("schedule.domain_model_jar_s3_uris must be a list of S3 URIs")
        if len(set(self.domain_model_jar_s3_uris)) != len(self.domain_model_jar_s3_uris):
            raise ValueError("Duplicate schedule domain-model JAR")
        for uri in self.domain_model_jar_s3_uris:
            require_s3_uri(uri)

    def require_parameter_store(self) -> str:
        """Training writes parameters separately from expiring scheduler control objects."""
        if self.parameter_store is None:
            raise ValueError("Training requires parameter_store in Hotvect config")
        bucket, key = require_s3_uri(self.parameter_store)
        if not key.strip("/"):
            raise ValueError("parameter_store requires an explicit non-root S3 prefix")
        if s3_prefixes_overlap(self.parameter_store, self.control_prefix):
            raise ValueError("schedule.control_prefix and the final parameter prefix must not overlap")
        return f"s3://{bucket}/{key.rstrip('/')}"

    @property
    def jobs_prefix(self) -> str:
        return self.control_prefix + "/jobs"

    def training_job_override(self, algorithm_name: str, algorithm_version: str) -> dict[str, Any]:
        matches = {}
        for selector, override in self.sagemaker_training_job_overrides.items():
            name, versions = _job_override_selector(selector)
            if name == algorithm_name and versions.contains(algorithm_version, prereleases=bool(versions.prereleases)):
                matches[selector] = override
        if len(matches) > 1:
            raise ValueError(
                f"Multiple job overrides match {algorithm_name}@{algorithm_version}: {', '.join(sorted(matches))}"
            )
        return next(iter(matches.values())) if matches else {}

    @classmethod
    def read(cls, config_path: str | Path | None = None) -> "ScheduleConfig":
        """Read shared config without changing the process-wide CLI selection."""
        raw = hv_config.load_config() if config_path is None else json.loads(Path(config_path).expanduser().read_text())
        return cls.from_dict(raw)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "ScheduleConfig":
        """Construct scheduler settings from a shared Hotvect config object."""
        if not isinstance(raw, dict):
            raise ValueError("Invalid config JSON (expected object)")
        section = raw.get("schedule")
        if not isinstance(section, dict):
            raise ValueError("Config missing 'schedule' object")
        permitted = {
            "data_environment",
            "control_prefix",
            "job_name_prefix",
            "max_attempts",
            "max_running_jobs",
            "sagemaker_training_job_definition",
            "sagemaker_training_job_overrides",
            "domain_model_jar_s3_uris",
            "slot_evaluation",
        }
        unknown = set(section) - permitted
        if unknown:
            raise ValueError(f"Unknown schedule settings: {sorted(unknown)}")
        aws = raw.get("aws", {})
        if not isinstance(aws, dict):
            raise ValueError("Config field 'aws' must be an object")
        settings = {key: value for key, value in section.items() if key != "slot_evaluation"}
        if "databricks" in raw:
            settings.setdefault("sagemaker_training_job_definition", {})
        return cls(
            **settings,
            slot_evaluation=(
                SlotEvaluationConfig.parse(
                    section["slot_evaluation"],
                    data_environment=section["data_environment"],
                    control_prefix=section["control_prefix"],
                )
                if "slot_evaluation" in section
                else None
            ),
            parameter_store=raw.get("parameter_store"),
            aws_profile=aws.get("profile"),
            aws_region=aws.get("region"),
            raw_config=raw,
        )
