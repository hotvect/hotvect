"""Slot-evaluation targets selected from committed request windows and EMS state."""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from botocore.exceptions import ClientError
from jsonpointer import JsonPointer

from hotvect.evaluation.configuration import resolve_evaluation
from hotvect.input_revisions import duration, instant
from hotvect.s3_utils import is_s3_not_found, join_s3_uri, require_s3_uri, s3_prefixes_overlap
from hotvect.schedule.requests import validate_scheduled_job_definition
from hotvect.source_uri import reject_legacy_input_uri, resolved_source_uri, sagemaker_input_uri
from hotvect.training.sources import InputSource, select_source_window


def _exact_object(value: Any, keys: set[str], *, context: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError(f"{context} requires exactly {sorted(keys)}")
    return value


def request_source(spec: dict[str, str]) -> InputSource:
    """The request-log input described by a slot's resolved `request_data_spec`."""
    reject_legacy_input_uri(spec, "request_data_spec")
    return InputSource(
        name="requests",
        data_prefix="requests",
        source_uri=spec["uri"],
        window=duration(spec["window"]),
        lag=duration(spec["lag"]),
        partition_duration=duration(spec["partition_duration"]),
        partition=spec.get("partition"),
    )


def target_partition(boundary: datetime) -> str:
    if boundary.tzinfo is None:
        raise ValueError("Slot evaluation target must be timezone-aware")
    return "evaluation_cutoff_time=" + boundary.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


@dataclass(frozen=True)
class SlotEvaluationSlot:
    request_data_spec: dict[str, str]
    history_prefix: str
    evaluation_interval: timedelta
    job_override: dict[str, Any]
    evaluation: dict[str, Any]

    @classmethod
    def parse(cls, slot: str, raw: Any, *, data_environment: str) -> "SlotEvaluationSlot":
        _exact_object(
            raw,
            {
                "request_data_spec",
                "history_prefix",
                "evaluation_interval",
                "sagemaker_training_job_definition",
                "evaluation",
            },
            context=f"schedule.slot_evaluation.slots.{slot}",
        )
        spec = raw["request_data_spec"]
        if isinstance(spec, dict):
            reject_legacy_input_uri(spec, f"slot {slot} request_data_spec")
        required = {"uri", "window", "lag", "partition_duration", "request_time_json_pointer"}
        optional = {"partition", "debug_data_json_pointer", "assignment_key_json_pointer"}
        if not isinstance(spec, dict) or not required <= set(spec) or set(spec) - (required | optional):
            raise ValueError(
                f"Slot {slot} request_data_spec requires {sorted(required)} and optional {sorted(optional)}"
            )
        debug_data_pointer = JsonPointer(spec.get("debug_data_json_pointer", ""))
        uri = resolved_source_uri(spec, data_environment, f"slot {slot} requests")
        source = request_source({**spec, "uri": sagemaker_input_uri(uri, f"slot {slot}")})
        request_data_spec = {
            "uri": source.source_uri,
            "window": spec["window"],
            "lag": spec["lag"],
            "partition_duration": spec["partition_duration"],
            "partition": source.partition,
            "debug_data_json_pointer": debug_data_pointer.path,
            "request_time_json_pointer": JsonPointer(spec["request_time_json_pointer"]).path,
            **(
                {"assignment_key_json_pointer": JsonPointer(spec["assignment_key_json_pointer"]).path}
                if "assignment_key_json_pointer" in spec
                else {}
            ),
        }
        interval = duration(raw["evaluation_interval"])
        if interval <= timedelta(0) or not interval.total_seconds().is_integer():
            raise ValueError(f"Slot {slot} evaluation_interval must be positive whole seconds")
        override = raw["sagemaker_training_job_definition"]
        if not isinstance(override, dict):
            raise ValueError(f"Slot {slot} must declare a job-definition object")
        validate_scheduled_job_definition(override)
        require_s3_uri(raw["history_prefix"])
        evaluation = raw["evaluation"]
        _, functions, _ = resolve_evaluation(evaluation)
        if any(declaration.project == "algorithm" for declaration in functions):
            raise ValueError(
                "Slot evaluation metrics require named evaluation.projects; the policy belongs to the slot"
            )
        return cls(request_data_spec, raw["history_prefix"], interval, override, evaluation)

    def history_uri(self, boundary: datetime) -> str:
        """Reusable HTTP-exported EMS history for this evaluation period."""
        return join_s3_uri(self.history_prefix, target_partition(boundary), "history.json")


@dataclass(frozen=True)
class SlotEvaluationConfig:
    report_prefix: str
    slots: dict[str, SlotEvaluationSlot]

    @classmethod
    def parse(cls, raw: Any, *, data_environment: str, control_prefix: str) -> "SlotEvaluationConfig":
        _exact_object(raw, {"report_prefix", "slots"}, context="schedule.slot_evaluation")
        report_prefix = raw["report_prefix"]
        if s3_prefixes_overlap(report_prefix, control_prefix):
            raise ValueError("Slot evaluation results must be separate from schedule control")
        slot_values = raw["slots"]
        if not isinstance(slot_values, dict) or not slot_values:
            raise ValueError("schedule.slot_evaluation.slots must name at least one slot")
        return cls(
            report_prefix,
            {
                name: SlotEvaluationSlot.parse(name, value, data_environment=data_environment)
                for name, value in slot_values.items()
            },
        )

    def report_uri(self, slot: str, boundary: datetime) -> str:
        return join_s3_uri(self.report_prefix, f"slot={slot}", target_partition(boundary), "report.json")


@dataclass(frozen=True)
class SlotEvaluationTarget:
    slot: str
    evaluation_cutoff_time: datetime
    request_data_spec: dict[str, str]
    history_uri: str
    report_uri: str
    domain_model_jar_s3_uris: tuple[str, ...]
    evaluation: dict[str, Any]
    python_project_sources: dict[str, str] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "slot": self.slot,
            "evaluation_cutoff_time": self.evaluation_cutoff_time.isoformat(),
            "request_data_spec": self.request_data_spec,
            "history_uri": self.history_uri,
            "report_uri": self.report_uri,
            "domain_model_jar_s3_uris": list(self.domain_model_jar_s3_uris),
            "evaluation": self.evaluation,
            "python_project_sources": self.python_project_sources,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "SlotEvaluationTarget":
        return cls(
            value["slot"],
            instant(value["evaluation_cutoff_time"]),
            value["request_data_spec"],
            value["history_uri"],
            value["report_uri"],
            tuple(value["domain_model_jar_s3_uris"]),
            value["evaluation"],
            value["python_project_sources"],
        )

    def request_window(self):
        return select_source_window(request_source(self.request_data_spec), self.evaluation_cutoff_time)


def exists(s3, uri: str) -> bool:
    bucket, key = require_s3_uri(uri)
    try:
        s3.head_object(Bucket=bucket, Key=key)
    except ClientError as error:
        if is_s3_not_found(error):
            return False
        raise
    return True


def latest_report_for_slot(s3, config: SlotEvaluationConfig, slot: str) -> dict[str, Any] | None:
    root = join_s3_uri(config.report_prefix, f"slot={slot}") + "/"
    bucket, prefix = require_s3_uri(root)
    labels = sorted(
        (
            item["Prefix"][len(prefix) :].rstrip("/")
            for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix, Delimiter="/")
            for item in page.get("CommonPrefixes", [])
        ),
        reverse=True,  # fixed-width UTC labels sort chronologically
    )
    for label in labels:
        uri = join_s3_uri(root, label, "report.json")
        report_bucket, key = require_s3_uri(uri)
        try:
            body = s3.get_object(Bucket=report_bucket, Key=key)["Body"]
        except ClientError as error:
            if is_s3_not_found(error):
                continue
            raise
        with body:
            report = json.load(body)
        return {
            "evaluation_cutoff_time": report["target"]["evaluation_cutoff_time"],
            "report_uri": uri,
            "sagemaker_job_name": report["sagemaker_job_name"],
            "coverage": {
                field: report["coverage"][field]
                for field in (
                    "input_record_count",
                    "selected_record_count",
                    "skipped_record_count",
                    "retained_example_count",
                )
            },
        }
    return None
