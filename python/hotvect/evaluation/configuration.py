"""Resolve the algorithm's metric declarations before executing any evaluation."""

import hashlib
import json
import re
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from hotvect import __version__
from hotvect.evaluation.evaluation import standard_metric_names
from hotvect.python_project_sources import project_relative_path, validate_project_source

# These names belong to result/report metadata rather than evaluation metrics.
RESERVED_METRIC_NAMES = {
    "online",
    "evaluation_policy",
    "missing_reward",
    "skipped",
    "python_project",
    "python_projects",
    "algorithm_id",
    "test_date",
    "algorithm_definition",
    "algorithm_override",
    "parameter_version",
    "hyperparameter_version",
    "version",
    "dependencies",
    "max_memory_usage",
    "mean_throughput",
    "mean",
    "p50",
    "p75",
    "p95",
    "p99",
    "p999",
    "timing_info_sec",
    "benchmark_specification",
    "cache_usage",
    "section_sources",
    "source_parameter_uri",
    "source_result_file",
    "source_result_uri",
    "source_sagemaker_job_name",
}


def validate_metric_name(name: str) -> None:
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_@-]*", name) or name in RESERVED_METRIC_NAMES:
        raise ValueError(f"Invalid or reserved evaluation metric name: {name!r}")


class EvaluatorDeclaration(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    function: str
    project: str = "algorithm"
    arguments: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True

    @field_validator("function")
    @classmethod
    def validate_function(cls, reference: str) -> str:
        filename, _, symbol = reference.partition(":")
        if project_relative_path(filename).suffix != ".py" or not symbol.isidentifier():
            raise ValueError(f"Invalid evaluator function {reference!r}, expected 'project/relative/file.py:function'")
        return reference


def _resolve_functions(entries: object, projects: dict) -> list[EvaluatorDeclaration]:
    if not isinstance(entries, list):
        raise ValueError("evaluation.functions must be a list of function references or declarations")

    functions = []
    for entry in entries:
        declaration = EvaluatorDeclaration.model_validate({"function": entry} if isinstance(entry, str) else entry)
        if declaration.project != "algorithm" and declaration.project not in projects:
            raise ValueError(
                f"Evaluator {declaration.function} refers to an undeclared project: {declaration.project!r}"
            )
        if declaration.enabled:
            functions.append(declaration)
    return functions


def resolve_evaluation(config: dict) -> tuple[set[str], list[EvaluatorDeclaration], dict]:
    if not isinstance(config, dict) or set(config) - {
        "include_defaults",
        "default_arguments",
        "metrics",
        "functions",
        "projects",
    }:
        raise ValueError("evaluation accepts include_defaults, default_arguments, metrics, functions and projects")
    include_defaults = config.get("include_defaults", True)
    if type(include_defaults) is not bool:
        raise ValueError("evaluation.include_defaults must be a boolean")
    arguments = config.get("default_arguments", {})
    if not isinstance(arguments, dict) or set(arguments) - {
        "ks",
        "diversity_ks",
        "mean_reward_ks",
        "missing_reward_policy",
    }:
        raise ValueError(
            "evaluation.default_arguments accepts ks, diversity_ks, mean_reward_ks and missing_reward_policy"
        )
    defaults = standard_metric_names(
        arguments.get("ks"), arguments.get("diversity_ks"), arguments.get("mean_reward_ks")
    )
    selected = set(defaults) if include_defaults else set()
    projects = config.get("projects", {})
    if not isinstance(projects, dict):
        raise ValueError("evaluation.projects must be an object keyed by project name")
    for name, source in projects.items():
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", name) or name == "algorithm":
            raise ValueError(f"Invalid project name {name!r}; algorithm is reserved for the bundled project")
        validate_project_source(source)
    declarations = config.get("metrics", {})
    if not isinstance(declarations, dict):
        raise ValueError("evaluation.metrics must be an object keyed by metric name")
    for name, declaration in declarations.items():
        validate_metric_name(name)
        if name not in defaults and not re.fullmatch(r"mean_reward_at_[1-9][0-9]*", name):
            raise ValueError(f"Unknown built-in metric {name!r}; register custom functions in evaluation.functions")
        if not isinstance(declaration, dict) or set(declaration) - {"enabled"}:
            raise ValueError(
                f"Built-in metric {name} accepts only enabled; register custom functions in evaluation.functions"
            )
        enabled = declaration.get("enabled", True)
        if type(enabled) is not bool:
            raise ValueError(f"Metric {name}.enabled must be a boolean")
        if enabled:
            selected.add(name)
        else:
            selected.discard(name)
    return selected, _resolve_functions(config.get("functions", []), projects), arguments


def evaluation_definition_sha256(
    selected: set[str], custom: dict[str, EvaluatorDeclaration], arguments: dict, projects: dict
) -> str:
    """Identify the effective metrics and their implementations, independently of the candidate."""
    definition = {
        "standard": (
            {
                "metrics": sorted(selected),
                "missing_reward_policy": arguments.get("missing_reward_policy", "error"),
                "hotvect_version": __version__,
            }
            if selected
            else {}
        ),
        "custom": {
            name: {
                "function": declaration.function,
                "arguments": declaration.arguments,
                "project_sha256": projects[declaration.project]["project_sha256"],
            }
            for name, declaration in custom.items()
        },
    }
    return hashlib.sha256(
        json.dumps(definition, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
