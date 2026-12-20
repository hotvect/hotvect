import copy
import json
import logging
import os
import re
import shutil
import sys
import tempfile
import time
import zipfile
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from functools import reduce
from pathlib import Path
from typing import Any, NamedTuple, cast

import boto3
import psutil
from botocore.exceptions import ClientError
from jinja2 import Environment, StrictUndefined

import hotvect.hotvectjar
from hotvect.algorithm_definition_overrides import (
    apply_algorithm_definition_override,
    build_algorithm_override_metadata,
    merge_algorithm_definition_override_fragments,
    normalize_training_definition,
    validate_algorithm_override_metadata,
)
from hotvect.benchmark_contract import BENCHMARK_CONTRACT_KEY, build_benchmark_contract
from hotvect.dto import AlgorithmDefinition, PredictionDataSpec, StateAlgorithmDefinition, TrainableAlgorithmDefinition
from hotvect.evaluation import runner as evaluation_runner
from hotvect.jvm_args import normalize_runtime_jvm_args
from hotvect.offline.task import (
    EmsHistorySource,
    EmsSnapshotSource,
    FixedCompositionSource,
    OfflineTaskSpec,
    OutcomeEvaluation,
    build_offline_algorithm_source_args,
    build_offline_task_main_args,
)
from hotvect.parameter_store import make_parameter_id
from hotvect.s3_utils import download_s3_file, require_s3_uri
from hotvect.source_uri import file_path, resolved_source_uri, sagemaker_input_uri, table_name
from hotvect.utils import (
    ALGORITHM_DEFINITION_FILENAME,
    ALGORITHM_DEPENDENCIES_FILENAME,
    AlgorithmDefinitionProvider,
    as_locally_available_content,
    assert_s3_directory_uri_empty,
    clean_dir,
    copy_or_link,
    dt_directory_date,
    generate_runid,
    read_algorithm_definition_from_jar,
    read_json,
    resolve_path_within_base,
    select_algorithm_definition_provider,
    store_file,
    stream_output,
    to_local_paths,
    to_zip_archive,
    trydelete,
    validate_generation_entry_points,
    verify_algorithm_hyperparameter_version,
    verify_algorithm_name,
    verify_algorithm_version,
)

logger = logging.getLogger(__name__)

_HV_LOG_FILENAME = "hv.log"
_HV_ALL_LOG_FILENAME = "hv.all.log"
_HV_LOG_FORMAT = "%(asctime)s:%(levelname)s:%(name)s:%(funcName)s:%(message)s"
_HV_LOG_HANDLER_KIND_ATTR = "_hotvect_log_kind"
_HV_LOG_HANDLER_KIND_PIPELINE = "pipeline"
_HV_LOG_HANDLER_KIND_COMBINED = "combined"
_ALGORITHM_DEPENDENCY_REFERENCE = re.compile(r"^([\w-]+)(?:@([\w.-]+))?$")
_EMS_SLOT_NAME = re.compile(r"^[a-z0-9-]+$")
GENERATE_STATE_METADATA_FILENAME = "generate-state-metadata.json"
_TEMPLATES = Environment(undefined=StrictUndefined)


EVALUATION_FUNCTIONS = evaluation_runner.EVALUATION_FUNCTIONS

VALID_RUN_TARGETS = ("parameters", "predict", "evaluate", "encode-cache")


def _parse_major_version(version: Any) -> int | None:
    if not isinstance(version, str):
        return None
    match = re.match(r"^\s*(\d+)(?:[.\-_]|$)", version)
    if not match:
        return None
    return int(match.group(1))


def _training_container_hotvect_major(training_container: Any) -> int | None:
    if not isinstance(training_container, str) or ":" not in training_container:
        return None
    return _parse_major_version(training_container.rsplit(":", 1)[1])


def _algorithm_hotvect_major(algorithm_definition: Mapping[str, Any]) -> int | None:
    hotvect_major = _parse_major_version(algorithm_definition.get("hotvect_version"))
    if hotvect_major is not None:
        return hotvect_major
    return _training_container_hotvect_major(algorithm_definition.get("training_container"))


def _uses_legacy_model_parameter_path(algorithm_definition: Mapping[str, Any]) -> bool:
    major = _algorithm_hotvect_major(algorithm_definition)
    return major is not None and major <= 9


def _normalize_run_target(target: str) -> str:
    if target not in VALID_RUN_TARGETS:
        raise ValueError(f"Invalid run target: {target!r}. Expected one of {VALID_RUN_TARGETS}.")
    return target


ENCODE_PARTITION_STARTED_MARKER = "_STARTED"
ENCODE_PARTITION_SUCCESS_MARKER = "_SUCCESS"


class AlgorithmPipelineContext(NamedTuple):
    # Algorithm jar; None when only its published definitions are inspected (algorithm_definitions)
    algorithm_jar_path: Path | None

    # Output locations
    data_base_path: Path
    metadata_base_path: Path
    output_base_path: Path

    # Parameter sources
    # Optional for backward compatibility with older `hv` entrypoints; when omitted, state sources are read from `data_base_path`.
    state_source_base_path: Path | None = None

    # Execution parameters
    jvm_options: list[str] | None = None
    max_threads: int | None = None
    queue_length: int | None = None
    read_queue_length: int | None = None
    write_queue_length: int | None = None
    batch_size: int | None = None
    additional_jar_files: list[Path] | None = None
    benchmark_contract: dict[str, Any] | None = None
    partition_cache_base_paths: dict[str, Path] | None = None
    training_execution: Any | None = None
    shared_algorithm_jars: dict[str, Path] | None = None
    # Inspection without JARs: the definitions published for this algorithm (its own and its private dependencies'),
    # and for each shared dependency those published for it, keyed by algorithm name.
    algorithm_definitions: Mapping[str, AlgorithmDefinition] | None = None
    shared_algorithm_definitions: dict[str, Mapping[str, AlgorithmDefinition]] | None = None
    python_project_sources: dict[str, str] | None = None
    input_data_channels: dict[str, Path] | None = None
    # Existing offline source; each scoring invocation binds its current pipeline root.
    algorithm_source: FixedCompositionSource | EmsSnapshotSource | EmsHistorySource | None = None
    outcome_evaluation: OutcomeEvaluation | None = None


@dataclass(frozen=True)
class DataDependency:
    algorithm_name: str
    algorithm_version: str
    data_prefix: str
    data_dates: set[date | datetime]
    data_type: str  # e.g., 'train', 'test', or 'state'
    additional_properties: dict[str, Any] = field(default_factory=dict)
    partition: str = "dt=%Y-%m-%d"


class AlgorithmPipeline:
    def __init__(
        self,
        algorithm_pipeline_context: AlgorithmPipelineContext,
        algorithm_definition: str | dict[str, Any] | AlgorithmDefinition | tuple[str, dict[str, Any]],
        training_cutoff_time: date | datetime,
        evaluation_func: Callable[[str], dict[str, Any]] | None,
        hyperparameter_version: str | None = None,
        parameter_version: str | None = None,
        clean_output_after_run: bool = False,
        encode_test_data: bool = False,
        execute_audit: bool = False,
        execute_performance_test: bool = True,
        run_target: str = "evaluate",
        data_environment: str = "production",
        ran_at: str | None = None,
        algorithm_override_metadata: dict[str, Any] | None = None,
        encode_partition_dates_by_algorithm: dict[str, list[date]] | None = None,
    ):
        self.clean_output_after_run = clean_output_after_run
        self.encode_test_data = encode_test_data
        self.execute_audit = execute_audit
        self.execute_performance_test = execute_performance_test
        self.run_target = _normalize_run_target(run_target)
        self.data_environment = str(data_environment or "production")
        self.algorithm_override_metadata = copy.deepcopy(algorithm_override_metadata)
        self.encode_partition_dates_by_algorithm = (
            {
                algorithm_name: list(partition_dates)
                for algorithm_name, partition_dates in encode_partition_dates_by_algorithm.items()
            }
            if encode_partition_dates_by_algorithm is not None
            else None
        )

        # Context
        self.algorithm_pipeline_context = algorithm_pipeline_context
        self._prepared_offline_sources = {}

        # Algorithm definition
        self.algorithm_definition_override: dict[str, Any] | None = None
        self.committed_algorithm_definition: AlgorithmDefinition | None = None
        self.algorithm_definition: AlgorithmDefinition
        self.hyper_parameter_version: str | None
        if isinstance(algorithm_definition, str):
            self.algorithm_name = verify_algorithm_name(algorithm_definition)
            self.algorithm_definition = self._published_definition()
            if self.algorithm_definition["algorithm_name"] != self.algorithm_name:
                raise ValueError(
                    f"Algorithm name {self.algorithm_name} does not match the name in the algorithm definition {algorithm_definition}"
                )
            self.algorithm_version = verify_algorithm_version(self.algorithm_definition["algorithm_version"])
            self.committed_algorithm_definition = copy.deepcopy(self.algorithm_definition)
            self.hyper_parameter_version = (
                "" if not hyperparameter_version else verify_algorithm_hyperparameter_version(hyperparameter_version)
            )
        elif isinstance(algorithm_definition, dict):
            self.algorithm_name = verify_algorithm_name(algorithm_definition["algorithm_name"])
            self.algorithm_definition = cast(AlgorithmDefinition, copy.deepcopy(algorithm_definition))
            self.committed_algorithm_definition = copy.deepcopy(self.algorithm_definition)
            self.algorithm_version = verify_algorithm_version(self.algorithm_definition["algorithm_version"])
            if hyperparameter_version and "hyperparameter_version" in self.algorithm_definition.keys():
                self.hyper_parameter_version = (
                    f"{self.algorithm_definition['hyperparameter_version']}-{hyperparameter_version}"
                )
            else:
                self.hyper_parameter_version = self.algorithm_definition.get(
                    "hyperparameter_version", hyperparameter_version
                )
        else:
            # Algorithm has algorithm definition override
            algorithm_name, algorithm_definition_override = algorithm_definition
            self.algorithm_definition_override = (
                copy.deepcopy(algorithm_definition_override) if algorithm_definition_override is not None else None
            )
            self.algorithm_name = verify_algorithm_name(algorithm_name)
            algo_def = self._published_definition()
            self.algorithm_definition = algo_def
            if self.algorithm_definition["algorithm_name"] != self.algorithm_name:
                raise ValueError(
                    f"Algorithm name {self.algorithm_name} does not match the name in the algorithm definition {algorithm_definition}"
                )
            self.algorithm_version = verify_algorithm_version(self.algorithm_definition["algorithm_version"])
            self.committed_algorithm_definition = copy.deepcopy(algo_def)
            self.algorithm_definition = apply_algorithm_definition_override(
                algo_def,
                algorithm_definition_override,
                offline=True,
            )
            if hyperparameter_version and "hyperparameter_version" in self.algorithm_definition.keys():
                self.hyper_parameter_version = (
                    f"{self.algorithm_definition['hyperparameter_version']}-{hyperparameter_version}"
                )
            else:
                self.hyper_parameter_version = self.algorithm_definition.get(
                    "hyperparameter_version", hyperparameter_version
                )

        self.encode_partition_dates = (
            None
            if self.encode_partition_dates_by_algorithm is None
            else list(self.encode_partition_dates_by_algorithm.get(self.algorithm_name, []))
        )

        self.algorithm_definition = normalize_training_definition(self.algorithm_definition)
        definition: Mapping[str, Any] = self.algorithm_definition
        try:
            validate_generation_entry_points(self.algorithm_definition)
        except ValueError as failure:
            raise ValueError(f"Algorithm {self.algorithm_name} {failure}") from failure
        self.algorithm_is_state = bool(self.algorithm_definition.get("snapshot_generator_factory_classname"))
        preserve_partitions = self.algorithm_definition.get("preserve_training_data_partitions", False)
        if not isinstance(preserve_partitions, bool):
            raise ValueError("preserve_training_data_partitions must be a boolean")
        if preserve_partitions and "window" not in self.algorithm_definition.get("train_data_spec", {}):
            raise ValueError("preserve_training_data_partitions requires a windowed train_data_spec")

        self._validate_runtime_target(self.run_target)
        if self.algorithm_is_state:
            # If an algorithm is a state, it cannot have any of these
            prohibited = {
                "vectorizer_factory_classname",
                "transformer_factory_classname",
                "reward_function_factory_classname",
                "encoder_factory_classname",
                "train_data_prefix",
                "train_data_spec",
                "test_data_prefix",
                "test_data_spec",
                "number_of_training_days",
                "training_lag_days",
                "training",
            }
            if any(x in self.algorithm_definition for x in prohibited):
                raise ValueError(
                    f"Algorithm {self.algorithm_name} is a state and cannot declare {prohibited} "
                    "because those fields have no effect."
                )

        if "training" in definition:
            from hotvect.python_project_sources import validate_project_source

            training = definition["training"]
            if not isinstance(training, dict) or set(training) - {"command", "project"}:
                raise ValueError("training accepts command and project")
            if "command" in training and (not isinstance(training["command"], str) or not training["command"].strip()):
                raise ValueError("training.command must be a nonempty command template")
            if "project" in training:
                if "command" not in training:
                    raise ValueError("training.project requires training.command")
                validate_project_source(training["project"])

        # Execution parameters
        if isinstance(training_cutoff_time, datetime):
            if training_cutoff_time.tzinfo is None:
                raise ValueError("training_cutoff_time must be a date or a timezone-aware timestamp")
            self.training_cutoff_time = training_cutoff_time.astimezone(timezone.utc)
        else:
            self.training_cutoff_time = datetime.combine(training_cutoff_time, datetime.min.time(), tzinfo=timezone.utc)
        self.input_generation = None
        self._inputs_prepared = False
        self.training_lag_days = definition.get("training_lag_days", 1)
        if not isinstance(self.training_lag_days, int):
            raise ValueError("training_lag_days must be an integer")
        self.training_lag = timedelta(days=self.training_lag_days)

        # Parameter version and runtime
        nowtime = datetime.now(timezone.utc)
        self.ran_at: str = ran_at or nowtime.isoformat()
        # Default parameter identity follows the run's logical data date.
        if parameter_version:
            self.parameter_version = parameter_version
        else:
            self.parameter_version = make_parameter_id(self.training_cutoff_time, generate_runid())

        self.evaluation_function, self._evaluation_arguments = evaluation_runner.resolve_legacy_evaluation(
            self.algorithm_definition, evaluation_func
        )
        dependency_evaluation_function = self.evaluation_function
        if "evaluation" in self.algorithm_definition:
            from hotvect.evaluation.configuration import resolve_evaluation

            resolve_evaluation(self.algorithm_definition["evaluation"])
            self.evaluation_function = self._evaluate_declared_metrics

        # Prepare dependency pipelines
        cache_inherited_parameters: dict[str, Any] = {}
        cache_base_dir = _recursive_get(
            self.algorithm_definition,
            ["hotvect_execution_parameters", "cache_base_dir"],
        )
        if cache_base_dir:
            cache_inherited_parameters["cache_base_dir"] = cache_base_dir
        cache_override = _recursive_get(self.algorithm_definition, ["hotvect_execution_parameters", "cache"])
        if cache_override is not None:
            cache_inherited_parameters["cache"] = cache_override
        cache_scope = _recursive_get(self.algorithm_definition, ["hotvect_execution_parameters", "cache_scope"])
        if cache_scope is not None:
            cache_inherited_parameters["cache_scope"] = cache_scope
        cache_refresh = _recursive_get(self.algorithm_definition, ["hotvect_execution_parameters", "cache_refresh"])
        if cache_refresh is not None:
            cache_inherited_parameters["cache_refresh"] = cache_refresh
        execution_parameters = self.algorithm_definition.get("hotvect_execution_parameters", {})
        encode_parameters = execution_parameters.get("encode") if isinstance(execution_parameters, dict) else None
        if isinstance(encode_parameters, dict) and "cache" in encode_parameters:
            cache_inherited_parameters.setdefault("encode", {})["cache"] = encode_parameters["cache"]

        self.dependency_pipelines: dict[str, AlgorithmPipeline] = {}
        self.shared_dependencies: set[str] = set()

        def dependency_pipeline(
            algorithm_name: str, algorithm_definition_override: dict[str, Any]
        ) -> AlgorithmPipeline:
            if cache_inherited_parameters:
                inherited_def = {"hotvect_execution_parameters": cache_inherited_parameters}
                algorithm_definition_override = merge_algorithm_definition_override_fragments(
                    inherited_def,
                    algorithm_definition_override,
                    offline=True,
                )
            child = AlgorithmPipeline(
                algorithm_pipeline_context=self.algorithm_pipeline_context._replace(outcome_evaluation=None),
                algorithm_definition=(algorithm_name, algorithm_definition_override),
                training_cutoff_time=self.training_cutoff_time,
                hyperparameter_version=self.hyper_parameter_version,
                parameter_version=self.parameter_version,
                evaluation_func=dependency_evaluation_function,
                execute_performance_test=self.execute_performance_test,
                encode_test_data=encode_test_data,
                execute_audit=execute_audit,
                run_target="parameters",
                data_environment=self.data_environment,
                encode_partition_dates_by_algorithm=self.encode_partition_dates_by_algorithm,
            )

            definition = child.algorithm_definition
            if "patch_generator_factory_classname" in definition or "patch_interval" in definition.get(
                "parameter_updates", {}
            ):
                raise ValueError(
                    f"Private dependency {self.algorithm_name}/{algorithm_name} requires complete snapshots; "
                    "patch generation and patch_interval require shared scope"
                )
            return child

        dependencies = self.algorithm_definition.get("dependencies")
        if dependencies is not None:
            if isinstance(dependencies, list):
                # Dependencies are specified as names, so no algorithm definition overrides
                declared_dependency_names = set()
                normalized_dependency_names = []
                for algorithm_reference in dependencies:
                    if not isinstance(algorithm_reference, str):
                        raise ValueError(f"Dependency entries must be strings but found {algorithm_reference!r}")
                    match = _ALGORITHM_DEPENDENCY_REFERENCE.fullmatch(algorithm_reference)
                    if match is None:
                        raise ValueError(
                            f"Dependency {algorithm_reference} must match " f"{_ALGORITHM_DEPENDENCY_REFERENCE.pattern}"
                        )
                    algorithm_name, algorithm_version = match.groups()
                    verify_algorithm_name(algorithm_name)
                    if algorithm_version is not None:
                        verify_algorithm_version(algorithm_version)
                    if algorithm_name in declared_dependency_names:
                        raise ValueError(f"Dependency {algorithm_name} is declared more than once")
                    declared_dependency_names.add(algorithm_name)
                    if algorithm_name == self.algorithm_name:
                        raise ValueError(
                            f"Invalid algorithm definition: '{self.algorithm_name}' cannot list itself in "
                            "'dependencies'."
                        )
                    normalized_dependency_names.append(algorithm_name)
                for algorithm_name in normalized_dependency_names:
                    self.dependency_pipelines[algorithm_name] = dependency_pipeline(algorithm_name, {})
            elif isinstance(dependencies, dict):
                parsed_dependencies = []
                dependency_references_by_name = {}
                for algorithm_reference, algo_def_override in dependencies.items():
                    if not isinstance(algorithm_reference, str):
                        raise ValueError(f"Dependency references must be strings but found {algorithm_reference!r}")
                    if not isinstance(algo_def_override, dict):
                        raise ValueError(f"Dependency declaration for {algorithm_reference} must be a JSON object")
                    match = _ALGORITHM_DEPENDENCY_REFERENCE.fullmatch(algorithm_reference)
                    if match is None:
                        raise ValueError(
                            f"Dependency {algorithm_reference} must match " f"{_ALGORITHM_DEPENDENCY_REFERENCE.pattern}"
                        )
                    algorithm_name, algorithm_version = match.groups()
                    verify_algorithm_name(algorithm_name)
                    if algorithm_version is not None:
                        verify_algorithm_version(algorithm_version)
                    if algorithm_name == self.algorithm_name:
                        raise ValueError(
                            f"Invalid algorithm definition/override: 'dependencies' contains '{self.algorithm_name}'. "
                            "Self-dependency overrides are not supported. "
                            "Move those fields to the top-level override, or apply the override file to the parent "
                            "algorithm (where this algorithm is a true dependency)."
                        )

                    previous_reference = dependency_references_by_name.get(algorithm_name)
                    if previous_reference is not None:
                        raise ValueError(
                            f"Dependencies {previous_reference} and {algorithm_reference} resolve to the same "
                            f"logical dependency name {algorithm_name}"
                        )
                    dependency_references_by_name[algorithm_name] = algorithm_reference
                    parsed_dependencies.append(
                        (
                            algorithm_reference,
                            algo_def_override,
                            algorithm_name,
                            algorithm_version,
                        )
                    )

                for (
                    algorithm_reference,
                    algo_def_override,
                    algorithm_name,
                    algorithm_version,
                ) in parsed_dependencies:
                    if "scope" not in algo_def_override:
                        self.dependency_pipelines[algorithm_name] = dependency_pipeline(
                            algorithm_name, algo_def_override
                        )
                        continue

                    scope = algo_def_override["scope"]
                    if not isinstance(scope, str):
                        raise ValueError(f"Dependency {algorithm_name} scope must be the string shared or slot")
                    if scope == "private":
                        raise ValueError(
                            f"Dependency {algorithm_name} must not declare scope: private; private is the default"
                        )
                    if scope == "slot":
                        if set(algo_def_override) - {"scope", "optional"}:
                            raise ValueError(
                                f"Slot-backed dependency {algorithm_name} must contain only scope: slot"
                                " and optionally optional: true|false"
                            )
                        if not isinstance(algo_def_override.get("optional", False), bool):
                            raise ValueError(f"Slot-backed dependency {algorithm_name} optional must be a boolean")
                        if algorithm_version is not None:
                            raise ValueError(
                                f"Slot-backed dependency {algorithm_name} must not declare an algorithm version"
                            )
                        if _EMS_SLOT_NAME.fullmatch(algorithm_name) is None:
                            raise ValueError(
                                f"Slot-backed dependency {algorithm_name} must match {_EMS_SLOT_NAME.pattern}"
                            )
                        continue
                    if scope != "shared":
                        raise ValueError(
                            f"Dependency {algorithm_name} scope must be shared or slot with no other fields"
                        )
                    if algorithm_version is None:
                        raise ValueError(f"Shared dependency requires an exact algorithm version: {algorithm_name}")
                    if algo_def_override.keys() - {"scope"}:
                        raise ValueError(
                            f"Shared dependency cannot override the child definition: {algorithm_reference}"
                        )
                    context = self.algorithm_pipeline_context
                    bindings = (
                        context.shared_algorithm_jars
                        if context.algorithm_definitions is None
                        else context.shared_algorithm_definitions
                    )
                    if isinstance(context.algorithm_source, (FixedCompositionSource, EmsHistorySource)) and (
                        bindings is None or algorithm_reference not in bindings
                    ):
                        # The explicit composition or historical environment supplies these shared dependencies.
                        continue
                    if bindings is None or algorithm_reference not in bindings:
                        raise ValueError(
                            f"Shared dependency requires an independent artifact binding: {algorithm_reference}"
                        )
                    self.shared_dependencies.add(algorithm_name)
                    child = AlgorithmPipeline(
                        algorithm_pipeline_context=context._replace(
                            outcome_evaluation=None,
                            **(
                                {"algorithm_jar_path": bindings[algorithm_reference]}
                                if context.algorithm_definitions is None
                                else {"algorithm_definitions": bindings[algorithm_reference]}
                            ),
                        ),
                        algorithm_definition=algorithm_name,
                        training_cutoff_time=self.training_cutoff_time,
                        parameter_version=self.parameter_version,
                        evaluation_func=dependency_evaluation_function,
                        execute_performance_test=self.execute_performance_test,
                        data_environment=self.data_environment,
                    )
                    if child.algorithm_id_slug() != algorithm_reference:
                        raise ValueError(f"Shared artifact identity differs from declaration: {algorithm_reference}")
                    self.dependency_pipelines[algorithm_name] = child
            else:
                raise ValueError(f"dependencies must be an array or object but found {type(dependencies).__name__}")
        # One pipeline invocation owns one parameter source. Its dependencies write into the
        # same namespaced tree, so there is nothing to assemble after their stages complete.
        self._parameter_source_algorithms: set[str] = {self.algorithm_name}
        # Packages already built during this run. clean() wipes output_path(), which is where the
        # packages live, so the presence of the file on disk is the invalidation.
        self._materialized_parameter_packages: set[str] = set()
        self._set_parameter_source_root(f"{self.output_path()}.parameters", owns_root=True)
        self._validate_algorithm_source()
        logger.info(f"Initialized: {self.__dict__}")
        self.available_parameter_cache_path = None

    def _validate_algorithm_source(self) -> None:
        source = self.algorithm_pipeline_context.algorithm_source
        if source is None:
            return
        if not isinstance(source, (FixedCompositionSource, EmsSnapshotSource, EmsHistorySource)):
            raise TypeError("algorithm_source must be a fixed composition, EMS snapshot or EMS history")
        if source.root is not None:
            raise ValueError("The training pipeline selects its own root; algorithm_source.root must be unset")
        if self.algorithm_pipeline_context.additional_jar_files:
            raise ValueError(
                "Use algorithm_source.domain_model_jars for shared domain classes and declare "
                "algorithm artifacts in the source document"
            )
        if self._reachable_dependencies("slot"):
            if self.algorithm_is_state:
                raise ValueError("Composed sources do not support slot-dependent state generation")
            if isinstance(source, (EmsSnapshotSource, EmsHistorySource)) and (
                self.should_train() or self.execute_audit
            ):
                raise ValueError("EMS sources do not support slot-dependent encoding or audit; use a fixed composition")
        from hotvect.training.execution import shared_pipeline_roots

        if isinstance(source, EmsHistorySource) and (self.should_train() or self.execute_audit):
            prepared = {child.algorithm_id_slug() for child in shared_pipeline_roots(self)}
            if source.composition_path is not None:
                prepared.update(json.loads(source.composition_path.read_text())["algorithms"])
            if self._reachable_dependencies("shared") - prepared:
                raise ValueError(
                    "Shared-dependent encoding or audit requires parameter-store preparation or a fixed composition; EMS history supplies scoring dependencies"
                )
        if isinstance(source, EmsSnapshotSource) and any(shared_pipeline_roots(self)):
            raise ValueError(
                "EMS sources select shared parameters from their snapshot; independently prepared "
                "shared parameters require a fixed composition"
            )

    def _reachable_dependencies(self, scope: str) -> set[str]:
        dependencies = self.algorithm_definition.get("dependencies", {})
        names = (
            {name for name, declaration in dependencies.items() if declaration.get("scope") == scope}
            if isinstance(dependencies, dict)
            else set()
        )
        for child in self.dependency_pipelines.values():
            names.update(child._reachable_dependencies(scope))
        return names

    def hyperparameter_slug(self) -> str:
        ret = self.algorithm_id_slug()
        if self.hyper_parameter_version:
            return f"{ret}-{self.hyper_parameter_version}"
        else:
            return ret

    def _cache_refresh_enabled(self) -> bool:
        value = _recursive_get(self.algorithm_definition, ["hotvect_execution_parameters", "cache_refresh"], False)
        if not isinstance(value, bool):
            raise ValueError("Invalid cache_refresh value. Use true or false.")
        if not value:
            return False
        if not _recursive_get(self.algorithm_definition, ["hotvect_execution_parameters", "cache_base_dir"]):
            raise ValueError("cache_refresh requires effective cache_base_dir.")
        if self._root_cache_override() != "run" or "partition" in self._encode_cache_modes():
            raise ValueError(
                "cache_refresh requires effective cache mode 'run'. Partition cache refresh is not supported."
            )
        return True

    def _cache_scope(self) -> str:
        value = _recursive_get(self.algorithm_definition, ["hotvect_execution_parameters", "cache_scope"], "hyperparam")
        if value is None:
            return "hyperparam"
        value = str(value)
        allowed = {"major", "minor", "patch", "hyperparam"}
        if value not in allowed:
            raise ValueError(f"Invalid cache_scope: {value}. Allowed: {sorted(allowed)}")
        return value

    @staticmethod
    def _semver_from_algorithm_version(version: str) -> tuple[int, int, int] | None:
        match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)(?:[-+._].*)?", version)
        if not match:
            return None
        return int(match.group(1)), int(match.group(2)), int(match.group(3))

    def _cache_algorithm_version(self) -> str:
        scope = self._cache_scope()
        if scope == "hyperparam":
            # Hyperparam scope keeps the original algorithm version string. The hyperparameter version (if any)
            # is appended separately via _cache_algorithm_key().
            return self.algorithm_version

        parsed = self._semver_from_algorithm_version(self.algorithm_version)
        if not parsed:
            if scope == "patch":
                return self.algorithm_version
            raise ValueError(
                f"cache_scope={scope} requires a semver-like algorithm_version (X.Y.Z); got {self.algorithm_version}"
            )
        major, minor, patch = parsed
        if scope == "major":
            return str(major)
        if scope == "minor":
            return f"{major}.{minor}"
        if scope == "patch":
            return f"{major}.{minor}.{patch}"
        raise ValueError(f"Unexpected cache_scope: {scope}")

    def _cache_algorithm_key(self) -> str:
        base = f"{self.algorithm_name}@{self._cache_algorithm_version()}"
        scope = self._cache_scope()
        if scope == "hyperparam" and self.hyper_parameter_version:
            return f"{base}-{self.hyper_parameter_version}"
        return base

    def _cache_algorithm_root(self) -> str | None:
        cache_base_dir = self._effective_cache_base_dir()
        if not cache_base_dir:
            return None
        return os.path.join(cache_base_dir, self._cache_algorithm_key())

    def _effective_cache_base_dir(self) -> str | None:
        return _recursive_get(self.algorithm_definition, ["hotvect_execution_parameters", "cache_base_dir"])

    def _root_cache_override(self) -> bool | str | None:
        cache_override = _recursive_get(self.algorithm_definition, ["hotvect_execution_parameters", "cache"])
        if cache_override is None or cache_override is True or cache_override is False:
            return cache_override
        if isinstance(cache_override, str) and cache_override in {"run", "partition"}:
            return cache_override
        raise ValueError("Invalid cache value. Use true, false, 'run', or 'partition'.")

    def _task_cache_override(self, task_paths: list[str]) -> tuple[bool | str | None, bool]:
        task_cache_override = _recursive_get(
            self.algorithm_definition, ["hotvect_execution_parameters", *task_paths, "cache"]
        )
        if task_cache_override is not None:
            return task_cache_override, True
        return self._root_cache_override(), False

    def _encode_cache_modes(self) -> set[str]:
        cache_override, _ = self._task_cache_override(["encode"])
        cache_base_dir = self._effective_cache_base_dir()
        if cache_override is False:
            return set()
        if cache_override is True:
            return {"run"}
        if cache_override == "run":
            return {"run"}
        if cache_override == "partition":
            return {"partition"}
        if cache_override is not None and not isinstance(cache_override, str):
            raise ValueError("Invalid encode.cache value. Use true, false, 'run', 'partition', or an explicit path.")
        if cache_override is None:
            if not cache_base_dir:
                return set()
            return {"run"}
        return {"run"}

    def _encode_partition_cache_enabled(self) -> bool:
        if self.algorithm_pipeline_context.training_execution is not None or self._generation() is not None:
            return False
        return "partition" in self._encode_cache_modes()

    def _uses_prebuilt_parameters(self) -> bool:
        execution = self.algorithm_pipeline_context.training_execution
        if execution is not None:
            return execution.reuses(self)
        return bool(
            _recursive_get(
                self.algorithm_definition,
                ["hotvect_execution_parameters", "with_parameter"],
            )
        )

    def _uses_encode_partition_cache(self) -> bool:
        return (
            self._encode_partition_cache_enabled()
            and not self._uses_prebuilt_parameters()
            and self.should_train()
            and bool(cast(TrainableAlgorithmDefinition, self.algorithm_definition).get("number_of_training_days", 0))
        )

    def _should_encode_with_partition_cache(self) -> bool:
        if not self._encode_partition_cache_enabled():
            return False
        if self._uses_prebuilt_parameters():
            return False
        if not self.should_train():
            return False
        if self._uses_encode_partition_cache():
            return True
        cache_override, _ = self._task_cache_override(["encode"])
        if cache_override == "partition":
            raise ValueError("Encode partition cache requires date-windowed training with number_of_training_days.")
        return False

    def _encode_run_cache_enabled(self) -> bool:
        if self.algorithm_pipeline_context.training_execution is not None:
            return False
        return "run" in self._encode_cache_modes()

    def algorithm_id_slug(self) -> str:
        return f"{self.algorithm_name}@{self.algorithm_version}"

    def algorithm_jar_path(self) -> Path | None:
        return self.algorithm_pipeline_context.algorithm_jar_path

    def _published_definition(self) -> AlgorithmDefinition:
        context = self.algorithm_pipeline_context
        if context.algorithm_definitions is None:
            return read_algorithm_definition_from_jar(
                algorithm_name=self.algorithm_name,
                algorithm_jar_path=self.algorithm_jar_path(),
                additional_jars=context.additional_jar_files or [],
            )
        if self.algorithm_name not in context.algorithm_definitions:
            raise ValueError(f"Published definitions omit {self.algorithm_name}")
        return normalize_training_definition(context.algorithm_definitions[self.algorithm_name])

    @property
    def data_date(self) -> date:
        return self.training_cutoff_time.date()

    def _training_dates_for_training_cutoff_time(self, training_cutoff_time: date) -> list[date]:
        if isinstance(training_cutoff_time, datetime):
            training_cutoff_time = training_cutoff_time.date()
        definition: Mapping[str, Any] = self.algorithm_definition
        num_of_training_days = definition.get("number_of_training_days", 0)
        return [training_cutoff_time - self.training_lag - timedelta(days=x) for x in range(num_of_training_days)]

    def _training_dates(self):
        return self._training_dates_for_training_cutoff_time(self.data_date)

    def _encode_partition_dates(self) -> list[date]:
        if self.encode_partition_dates is not None:
            return sorted(self.encode_partition_dates)
        return sorted(self._training_dates())

    def _get_train_data_prefix(self):
        definition = cast(TrainableAlgorithmDefinition, self.algorithm_definition)
        spec = definition.get("train_data_spec", {})
        data_prefix = spec.get("data_prefix") or ("train" if "uri" in spec else None)
        if not data_prefix:
            data_prefix = definition.get("train_data_prefix")
        return data_prefix

    def _get_test_data_prefix(self):
        definition = cast(TrainableAlgorithmDefinition, self.algorithm_definition)
        spec = definition.get("test_data_spec", {})
        data_prefix = spec.get("data_prefix") or ("test" if "uri" in spec else None)
        if not data_prefix:
            data_prefix = definition.get("test_data_prefix")
        return data_prefix

    def _get_prediction_spec(self) -> PredictionDataSpec | None:
        definition = cast(TrainableAlgorithmDefinition, self.algorithm_definition)
        prediction_spec = definition.get("prediction_spec")
        if prediction_spec is None:
            return None
        if not isinstance(prediction_spec, dict):
            raise ValueError(
                f"prediction_spec must be a dict when present, got {type(prediction_spec)} for {self.algorithm_name}"
            )
        return prediction_spec

    def _require_prediction_spec(self) -> PredictionDataSpec:
        prediction_spec = self._get_prediction_spec()
        if prediction_spec is None:
            raise ValueError(
                f"target=predict requires prediction_spec in the algorithm definition for {self.algorithm_name}"
            )
        return prediction_spec

    def _get_prediction_data_prefix(self) -> str | None:
        prediction_spec = self._get_prediction_spec()
        if not prediction_spec:
            return None
        data_prefix = prediction_spec.get("data_prefix", "prediction" if "uri" in prediction_spec else None)
        if data_prefix is not None and not isinstance(data_prefix, str):
            raise ValueError(
                f"prediction_spec.data_prefix must be a string, got {type(data_prefix)} for {self.algorithm_name}"
            )
        return data_prefix

    def _prediction_source(self):
        from hotvect.training.sources import parse_input_source

        return parse_input_source("prediction", self._require_prediction_spec(), self.data_environment)

    def _prediction_window(self):
        from hotvect.training.sources import select_source_window

        return select_source_window(self._prediction_source(), self.training_cutoff_time)

    def prediction_data_paths(self) -> list[str]:
        from hotvect.training.execution import input_window_paths

        return input_window_paths(
            self._prediction_window(),
            Path(self.algorithm_pipeline_context.data_base_path)
            / (self._prediction_source().data_prefix or "prediction"),
            self.algorithm_pipeline_context.input_data_channels,
        )

    def _prediction_output_uri_spec(self) -> Any:
        prediction_spec = self._require_prediction_spec()
        if "output_uri" in prediction_spec:
            return prediction_spec["output_uri"]
        raise ValueError(f"prediction_spec.output_uri is required for target=predict on {self.algorithm_name}")

    def _prediction_template_context(self) -> dict[str, Any]:
        return {
            "algorithm_name": self.algorithm_name,
            "algorithm_version": self.algorithm_version,
            "hyperparameter_slug": self.hyperparameter_slug(),
            "parameter_version": self.parameter_version,
            "training_cutoff_time": self._effective_training_cutoff_time(),
            "data_environment": self.data_environment,
            "ran_at": self.ran_at,
        }

    def prediction_output_uri(self) -> str:
        output_uri_spec = self._prediction_output_uri_spec()
        if isinstance(output_uri_spec, dict):
            if self.data_environment not in output_uri_spec:
                raise ValueError(
                    f"Environment {self.data_environment!r} not found in prediction_spec.output_uri for "
                    f"{self.algorithm_name}. Available environments: {sorted(output_uri_spec.keys())}"
                )
            output_uri_template = output_uri_spec[self.data_environment]
        else:
            output_uri_template = output_uri_spec

        if not isinstance(output_uri_template, str) or not output_uri_template.strip():
            raise ValueError(f"prediction_spec.output_uri must resolve to a non-empty string for {self.algorithm_name}")

        output_uri = _TEMPLATES.from_string(output_uri_template).render(self._prediction_template_context()).strip()
        if not output_uri:
            raise ValueError(f"prediction_spec.output_uri rendered to an empty string for {self.algorithm_name}")
        return output_uri

    def _daily_data_root(self, input_name: str, data_prefix: str | None) -> str:
        context = self.algorithm_pipeline_context
        spec = self.algorithm_definition.get(f"{input_name}_data_spec", {})
        if "uri" in spec:
            uri = resolved_source_uri(spec, self.data_environment, input_name)
            if uri.startswith("table:"):
                raise ValueError(f"Input {input_name} requires a Spark table reader: {uri}")
            if context.input_data_channels is not None:
                sagemaker_input_uri(uri, input_name)
                mount = context.input_data_channels.get(uri)
                if mount is None:
                    raise ValueError(f"SageMaker input {input_name} is not mounted: {uri}")
                return str(mount)
            if uri.startswith("file:"):
                return str(file_path(uri))
        return os.path.join(context.data_base_path, data_prefix or input_name)

    def training_data_paths(self):
        from hotvect.training.execution import generation_data_paths

        generation = self._generation()
        if generation is not None:
            return generation_data_paths(self, generation, "train")
        return to_local_paths(
            self._daily_data_root("train", self._get_train_data_prefix()),
            self._training_dates(),
        )

    def _test_dates(self):
        return [self.data_date]

    def test_data_paths(self) -> list[str]:
        from hotvect.training.execution import generation_data_paths

        generation = self._generation()
        if generation is not None:
            return generation_data_paths(self, generation, "test")
        testing_dates = self._test_dates()
        # For convenience, when test data is not available, it returns an empty list rather than failing
        root_dir = self._daily_data_root("test", self._get_test_data_prefix())
        if not os.path.isdir(root_dir):
            # It is legal to specify empty test data
            # However, to avoid this being a mistake, code requires that at least the root dir exists
            raise ValueError(
                f"The specified directory for test data does not exist: {os.path.abspath(root_dir)}. "
                "Existing test data path is required, even if test is meant to be skipped "
                "(to avoid it being skipped by mistake)"
            )
        return to_local_paths(
            root_dir,
            testing_dates,
            fail_if_unavailable=self.algorithm_pipeline_context.training_execution is not None,
        )

    def data_dependencies(self, *, target: str | None = None, include_children: bool = True) -> list[DataDependency]:
        ret = []
        definition: Mapping[str, Any] = self.algorithm_definition
        execution = self.algorithm_pipeline_context.training_execution
        if execution is not None and target is None:
            target = execution.target(self)
        effective_target = self._resolve_run_target(evaluate=True, target=target)
        uses_prebuilt_parameters = self._uses_prebuilt_parameters()
        generation = self._generation()
        if generation is not None:
            from hotvect.training.sources import definition_sources

            sources = definition_sources(self.algorithm_definition, self.data_environment)
            for name, window in generation.inputs.items():
                held_out = not self.algorithm_is_state and name == "test"
                if (
                    not window.partitions
                    or (held_out and effective_target != "evaluate")
                    or (not held_out and uses_prebuilt_parameters)
                ):
                    continue
                source = sources[name]
                ret.append(
                    DataDependency(
                        self.algorithm_name,
                        self.algorithm_version,
                        source.data_prefix,
                        {partition.label for partition in window.partitions},
                        "state" if self.algorithm_is_state else name,
                        {"uri": window.source_uri},
                        partition=source.partition,
                    )
                )
            if not uses_prebuilt_parameters:
                for name, uri in generation.static_inputs.items():
                    spec = definition["source_data"][name]
                    ret.append(
                        DataDependency(
                            self.algorithm_name,
                            self.algorithm_version,
                            spec.get("data_prefix", name),
                            set(),
                            "state",
                            {"uri": uri},
                        )
                    )
            if include_children and not uses_prebuilt_parameters:
                for child in self.dependency_pipelines.values():
                    ret.extend(
                        child.data_dependencies(
                            target=self._target_for_dependency(child, parent_target=effective_target)
                        )
                    )
            if effective_target == "predict":
                ret.append(self._prediction_data_dependency())
            return ret
        no_encode_cache_assignment = (
            effective_target == "encode-cache"
            and self.encode_partition_dates is not None
            and not self.encode_partition_dates
        )

        def extract_additional_properties(data_spec):
            if not data_spec:
                return {}
            main_keys = ["data_prefix", "number_of_days", "lag_days", "output_uri"]
            return {k: v for k, v in data_spec.items() if k not in main_keys}

        # Add train data dependency if present
        train_data_prefix = self._get_train_data_prefix()
        if train_data_prefix and not no_encode_cache_assignment and not uses_prebuilt_parameters:
            ret.append(
                DataDependency(
                    algorithm_name=self.algorithm_name,
                    algorithm_version=self.algorithm_version,
                    data_prefix=train_data_prefix,
                    data_dates=set(self._training_dates()),
                    data_type="train",
                    additional_properties=extract_additional_properties(definition.get("train_data_spec")),
                )
            )

        if effective_target == "evaluate":
            test_data_prefix = self._get_test_data_prefix()
            if test_data_prefix:
                ret.append(
                    DataDependency(
                        algorithm_name=self.algorithm_name,
                        algorithm_version=self.algorithm_version,
                        data_prefix=test_data_prefix,
                        data_dates=set(self._test_dates()),
                        data_type="test",
                        additional_properties=extract_additional_properties(definition.get("test_data_spec")),
                    )
                )
        elif effective_target == "predict":
            ret.append(self._prediction_data_dependency())

        # When a prebuilt parameter package is pinned, state generation is skipped and raw source_data
        # channels should not be auto-attached for SageMaker submission.
        if not uses_prebuilt_parameters and not no_encode_cache_assignment:
            # Add state data dependencies
            source_data = definition.get("source_data", {})
            for source_prefix_name, per_source_config in source_data.items():
                data_prefix = per_source_config.get("data_prefix", source_prefix_name)
                number_of_days = per_source_config.get("number_of_days", None)
                lag_days = per_source_config.get("lag_days", None)

                # Validate: both must be present or both must be absent
                if (number_of_days is None) != (lag_days is None):
                    raise ValueError(
                        f"Invalid source data config for '{data_prefix}': "
                        f"number_of_days and lag_days must both be present or both be absent. "
                        f"Got number_of_days={number_of_days}, lag_days={lag_days}"
                    )

                # For non-partitioned data, use empty set for dates
                if number_of_days is None and lag_days is None:
                    dates = set()
                else:
                    start_date = self.data_date - timedelta(days=lag_days)
                    dates = {start_date - timedelta(days=n) for n in range(number_of_days)}

                ret.append(
                    DataDependency(
                        algorithm_name=self.algorithm_name,
                        algorithm_version=self.algorithm_version,
                        data_prefix=data_prefix,
                        data_dates=dates,
                        data_type="state",
                        additional_properties=extract_additional_properties(per_source_config),
                    )
                )

        # Include dependencies from dependency pipelines
        if include_children and not uses_prebuilt_parameters:
            for dependency in self.dependency_pipelines.values():
                dependency_target = self._target_for_dependency(dependency, parent_target=effective_target)
                ret.extend(dependency.data_dependencies(target=dependency_target))
        return ret

    def _prediction_data_dependency(self):
        source = self._prediction_source()
        window = self._prediction_window()
        return DataDependency(
            self.algorithm_name,
            self.algorithm_version,
            source.data_prefix,
            {partition.label for partition in window.partitions},
            "prediction",
            {"uri": source.source_uri},
            partition=source.partition,
        )

    def _effective_training_cutoff_time(self):
        generation = self._generation()
        return generation.training_cutoff_time if generation is not None else self.training_cutoff_time

    def _generation(self):
        execution = self.algorithm_pipeline_context.training_execution
        if execution is not None:
            return execution.generation(self)
        if not self._inputs_prepared:
            from hotvect.training.execution import input_generations, package_training_paths, walk_pipeline
            from hotvect.training.sources import CommittedInputs

            generations = input_generations(
                self,
                self.training_cutoff_time,
                CommittedInputs(None, data_environment=self.data_environment),
                training_paths=package_training_paths(self),
            )
            for path, node in walk_pipeline(self):
                node.input_generation = generations.get(path)
                node._inputs_prepared = True
        return self.input_generation

    def state_source_data(self, source_name: str) -> dict:
        """One `sources` entry of the snapshot generation request."""
        definition = cast(StateAlgorithmDefinition, self.algorithm_definition)
        source_config = definition["source_data"][source_name]
        from hotvect.training.execution import generation_source_data

        generation = self._generation()
        if generation is not None and source_name in generation.inputs:
            return generation_source_data(self, generation, source_name)
        uri = self._source_data_uri(source_name)
        if uri and uri.startswith("table:"):
            return {"table": table_name(uri)}
        data_prefix = source_config.get("data_prefix", source_name)
        number_of_days = source_config.get("number_of_days", None)
        lag_days = source_config.get("lag_days", None)

        # Validate: both must be present or both must be absent
        if (number_of_days is None) != (lag_days is None):
            raise ValueError(
                f"Invalid source data config for '{data_prefix}': "
                f"number_of_days and lag_days must both be present or both be absent. "
                f"Got number_of_days={number_of_days}, lag_days={lag_days}"
            )

        root_dir = self._source_data_root(source_name, uri)

        if number_of_days is None and lag_days is None:
            return {"root": root_dir}

        # A daily dt= directory covers that UTC day, like any start-labelled partition.
        start_date = self.data_date - timedelta(days=lag_days)
        dates = [start_date - timedelta(days=n) for n in range(number_of_days)]
        return {
            "root": root_dir,
            "partition_duration": "P1D",
            "partitions": [
                {
                    "path": path,
                    "start": datetime.combine(
                        dt_directory_date(path), datetime.min.time(), tzinfo=timezone.utc
                    ).isoformat(),
                }
                for path in to_local_paths(root_dir, dates, fail_if_unavailable=True)
            ],
        }

    def _source_data_uri(self, source_name: str) -> str | None:
        generation = self._generation()
        if generation is not None:
            return generation.static_inputs[source_name]
        source_config = self.algorithm_definition["source_data"][source_name]
        if "uri" not in source_config:
            return None
        return resolved_source_uri(source_config, self.data_environment, source_name)

    def _source_data_root(self, source_name: str, uri: str | None) -> str:
        """Local directory of a source_data input that is not read through a committed window."""
        context = self.algorithm_pipeline_context
        data_prefix = self.algorithm_definition["source_data"][source_name].get("data_prefix", source_name)
        if uri and uri.startswith("file:"):
            root_dir = str(file_path(uri))
        elif uri and context.input_data_channels is not None:
            root_dir = str(context.input_data_channels[uri])
        else:
            base_dir = (
                context.state_source_base_path or context.data_base_path
                if self.algorithm_is_state
                else context.data_base_path
            )
            root_dir = os.path.join(base_dir, data_prefix)
        if not os.path.isdir(root_dir):
            raise ValueError(
                f"Source data {data_prefix} does not exist: {os.path.abspath(root_dir)}. Source data cannot be absent"
            )
        return root_dir

    def _source_data_paths(self) -> dict[str, str]:
        """Local directories of a trainable algorithm's source_data, keyed by input name."""
        paths = {}
        for name in self.algorithm_definition.get("source_data", {}):
            uri = self._source_data_uri(name)
            if uri and uri.startswith("table:"):
                raise ValueError(f"Input {name} requires a Spark table reader: {uri}")
            paths[name] = self._source_data_root(name, uri)
        return paths

    def state_output_path(self) -> str:
        definition = cast(StateAlgorithmDefinition, self.algorithm_definition)
        state_output_filename = definition.get("state_output_filename", None)
        if state_output_filename is None:
            return self._algorithm_parameter_source_path()
        if not isinstance(state_output_filename, str):
            raise ValueError("state_output_filename must be a relative path string")
        return str(resolve_path_within_base(self._algorithm_parameter_source_path(), state_output_filename))

    def metadata_path(self) -> str:
        return os.path.join(
            self.algorithm_pipeline_context.metadata_base_path,
            self.hyperparameter_slug(),
            self.parameter_version,
        )

    def output_path(self) -> str:
        return os.path.join(
            self.algorithm_pipeline_context.output_base_path,
            self.hyperparameter_slug(),
            self.parameter_version,
        )

    def cache_path(self) -> str:
        return os.path.join(self.output_path(), "cache")

    def encoded_data_file_path(self) -> str:
        """Returns the encoded data directory path."""
        return os.path.join(self.output_path(), "encoded")

    def encoded_schema_description_file_path(self) -> str:
        return os.path.join(self._algorithm_parameter_source_path(), "encoded-schema-description")

    def encoded_test_data_file_path(self) -> str:
        return os.path.join(self.output_path(), "test-encoded")

    def parameter_file_path(self) -> str:
        parameter_source_path = self._algorithm_parameter_source_path()
        if _uses_legacy_model_parameter_path(self.algorithm_definition):
            return parameter_source_path
        return os.path.join(parameter_source_path, "model_parameter")

    def test_result_file_path(self) -> str:
        return os.path.join(self.output_path(), "prediction")

    def prediction_result_staging_path(self) -> str:
        return os.path.join(self.output_path(), "predict-output-staging")

    def audit_data_file_path(self) -> str:
        return os.path.join(self.output_path(), "audit")

    def predict_parameter_file_path(self) -> str:
        generation = self._generation()
        filename = (
            f"{self.parameter_version}-{generation.artifact_type}.zip"
            if generation is not None
            else f"{self.hyperparameter_slug()}@{self.parameter_version}.parameters.zip"
        )
        return os.path.join(self.output_path(), filename)

    def parameter_source_path(self) -> str:
        return self._parameter_source_root

    def encode_parameter_file_path(self) -> str:
        return os.path.join(
            self.output_path(),
            f"{self.hyperparameter_slug()}@{self.parameter_version}.encode.parameters.zip",
        )

    def _set_parameter_source_root(self, parameter_source_root: str, *, owns_root: bool) -> None:
        self._parameter_source_root = parameter_source_root
        self._owns_parameter_source_root = owns_root
        for name, dependency_pipeline in self.dependency_pipelines.items():
            if name in self.shared_dependencies:
                dependency_pipeline._set_parameter_source_root(
                    f"{dependency_pipeline.output_path()}.parameters", owns_root=True
                )
            else:
                dependency_pipeline._set_parameter_source_root(parameter_source_root, owns_root=False)

    def _algorithm_parameter_source_path(self) -> str:
        return os.path.join(self.parameter_source_path(), self.algorithm_name)

    def _algorithm_parameter_metadata_path(self) -> str:
        return os.path.join(self._algorithm_parameter_source_path(), "algorithm-parameters.json")

    def _algorithm_parameter_definition_path(self) -> str:
        return os.path.join(self._algorithm_parameter_source_path(), ALGORITHM_DEFINITION_FILENAME)

    def _generate_state_metadata_parameter_path(self) -> str:
        return os.path.join(self._algorithm_parameter_source_path(), GENERATE_STATE_METADATA_FILENAME)

    def _write_algorithm_definition(self) -> str:
        """Write algorithm definition so that Java can read it"""
        algorithm_definition_path = os.path.join(self.metadata_path(), ALGORITHM_DEFINITION_FILENAME)
        trydelete(algorithm_definition_path)
        with open(algorithm_definition_path, "w") as fp:
            json.dump(self.algorithm_definition, fp)
        # Dependencies carry their own versions, so record which directories they actually use.
        algorithm_dependencies_path = os.path.join(self.metadata_path(), ALGORITHM_DEPENDENCIES_FILENAME)
        trydelete(algorithm_dependencies_path)
        with open(algorithm_dependencies_path, "w") as fp:
            json.dump(
                {
                    name: {
                        "artifact_slug": pipeline.hyperparameter_slug(),
                        "parameter_id": pipeline.parameter_version,
                        "is_state": pipeline.algorithm_is_state,
                    }
                    for name, pipeline in self.dependency_pipelines.items()
                },
                fp,
            )
        return algorithm_definition_path

    def _write_data(self, data: dict[str, Any] | AlgorithmDefinition, dest_file_name: str) -> str:
        """Write algorithm definition so that Java can read it"""
        dest = dest_file_name  # Use path as-is (callers provide full path)
        os.makedirs(os.path.dirname(dest), exist_ok=True)  # Ensure parent dirs exist
        trydelete(dest)
        with open(dest, "w") as fp:
            json.dump(data, fp)
        return dest

    def clean(self) -> None:
        self._parameter_source_algorithms = {self.algorithm_name}
        for file in [
            self.encoded_data_file_path(),
            self.test_result_file_path(),
            self.prediction_result_staging_path(),
        ]:
            trydelete(file)
        for directory in [
            self.metadata_path(),
            self.output_path(),
        ]:
            clean_dir(directory)
        if self._owns_parameter_source_root:
            clean_dir(self.parameter_source_path())
        logger.info("Cleaned output and metadata")

    @contextmanager
    def _pipe_python_logs_to_metadata_dir(self):
        """
        Pipe Python logs to files under this pipeline's metadata directory.

        Spec:
        - Always write logs for this pipeline run to `metadata_path()/hv.log`.
        - Dependency runs must not mix/duplicate into parent `hv.log` (only the active pipeline's `hv.log` handler is
          attached at a time).
        - The outermost pipeline run also writes a live combined log to `metadata_path()/hv.all.log`.
        """
        metadata_dir = Path(self.metadata_path())
        metadata_dir.mkdir(parents=True, exist_ok=True)
        log_path = metadata_dir / _HV_LOG_FILENAME

        root_logger = logging.getLogger()
        formatter = logging.Formatter(_HV_LOG_FORMAT)

        suspended_pipeline_handlers = []
        for existing_handler in list(root_logger.handlers):
            if getattr(existing_handler, _HV_LOG_HANDLER_KIND_ATTR, None) == _HV_LOG_HANDLER_KIND_PIPELINE:
                root_logger.removeHandler(existing_handler)
                suspended_pipeline_handlers.append(existing_handler)

        combined_handler = None
        combined_log_path = None
        owns_combined_handler = False
        for existing_handler in root_logger.handlers:
            if getattr(existing_handler, _HV_LOG_HANDLER_KIND_ATTR, None) == _HV_LOG_HANDLER_KIND_COMBINED:
                combined_handler = existing_handler
                break
        if combined_handler is None:
            combined_log_path = metadata_dir / _HV_ALL_LOG_FILENAME
            combined_handler = logging.FileHandler(combined_log_path, mode="a", encoding="utf-8")
            combined_handler.setLevel(logging.INFO)
            combined_handler.setFormatter(formatter)
            setattr(combined_handler, _HV_LOG_HANDLER_KIND_ATTR, _HV_LOG_HANDLER_KIND_COMBINED)
            root_logger.addHandler(combined_handler)
            owns_combined_handler = True

        pipeline_handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
        pipeline_handler.setLevel(logging.INFO)
        pipeline_handler.setFormatter(formatter)
        setattr(pipeline_handler, _HV_LOG_HANDLER_KIND_ATTR, _HV_LOG_HANDLER_KIND_PIPELINE)
        root_logger.addHandler(pipeline_handler)
        try:
            logger.info("Python logs: %s", log_path)
            if owns_combined_handler:
                logger.info("Combined Python logs: %s", combined_log_path)
            logger.info("======== BEGIN PIPELINE (%s) ========", self.hyperparameter_slug())
            logger.info("parameter_version=%s", self.parameter_version)
            logger.info("metadata_path=%s", metadata_dir)
            logger.info("=====================================")
            yield log_path
        finally:
            try:
                logger.info("========= END PIPELINE (%s) =========", self.hyperparameter_slug())
                logger.info("=====================================")
            except Exception:
                # Logging should not prevent handler cleanup.
                pass

            try:
                root_logger.removeHandler(pipeline_handler)
            finally:
                pipeline_handler.close()

            for suspended_handler in suspended_pipeline_handlers:
                root_logger.addHandler(suspended_handler)

            if owns_combined_handler:
                try:
                    root_logger.removeHandler(combined_handler)
                finally:
                    combined_handler.close()

    def _stream_output_to_stage_log(
        self,
        *,
        stage: str,
        cmd: list[str],
        cwd: str | None = None,
        env: dict[str, str] | None = None,
    ) -> None:
        metadata_dir = self._stage_metadata_dir(stage)
        stdout_stderr_log_path = os.path.join(metadata_dir, "stdout-stderr.log")
        with open(stdout_stderr_log_path, "a", encoding="utf-8") as fp:

            def _display(chunk: str) -> None:
                sys.stdout.write(chunk)
                sys.stdout.flush()
                fp.write(chunk)
                fp.flush()

            env = os.environ.copy() if env is None else env
            env.setdefault("HOTVECT_PYTHON_EXECUTABLE", sys.executable)
            stream_output(cmd, _display, env=env, cwd=cwd)

    def run_all(
        self,
        clean: bool = False,
        evaluate: bool = True,
        target: str | None = None,
        materialize_parameter_package: bool | None = None,
        _reuse_parameter_source: bool = False,
    ) -> dict[str, Any]:
        execution = self.algorithm_pipeline_context.training_execution
        if execution is not None:
            execution.prepare()
            _reuse_parameter_source = _reuse_parameter_source or execution.reuse_produced(self)
        if execution is None:
            from hotvect.training.execution import walk_pipeline

            for _, node in walk_pipeline(self):
                if node.shared_dependencies:
                    raise ValueError(
                        "Shared dependencies require a parameter store and independent publications; use --parameter-store"
                    )
        elif target is None:
            target = execution.target(self)
        self._generation()
        start_time = time.time()
        execution_target = self._resolve_run_target(evaluate=evaluate, target=target)
        self._validate_runtime_target(execution_target)
        if materialize_parameter_package is None:
            materialize_parameter_package = execution_target == "parameters" or (
                execution_target == "evaluate" and bool(self.algorithm_is_state)
            )
        algorithm_override_metadata = validate_algorithm_override_metadata(self.algorithm_override_metadata)
        self.run_target = execution_target
        result: dict[str, Any] = {
            "algorithm_id": self.hyperparameter_slug(),
            "parameter_version": self.parameter_version,
            # Keep the historical result key, but use this node's cutoff (a child may lag its parent).
            "test_data_time": self._effective_training_cutoff_time().isoformat(),
            "ran_at": self.ran_at,
            "run_target": execution_target,
            "algorithm_definition": self.algorithm_definition,
            "algorithm_override": build_algorithm_override_metadata(
                self.algorithm_definition_override,
                **algorithm_override_metadata,
            ),
            "timing_info_sec": {},
        }
        if execution_target == "predict":
            prediction_spec = self._require_prediction_spec()
            result["prediction_spec"] = prediction_spec
            result["prediction_input_window"] = self._prediction_window().to_dict()
            result["prediction_output_uri"] = self.prediction_output_uri()
        if execution_target == "encode-cache" and self.encode_partition_dates:
            result["encode_partition_dates"] = [x.isoformat() for x in self._encode_partition_dates()]

        self.clean_output_after_run = clean

        self.clean()
        clean_dir(self.cache_path())
        logger.info(f"Cleaned output files for: {self.algorithm_name}")
        logger.info("Running %s with target=%s", self.algorithm_name, execution_target)

        with self._pipe_python_logs_to_metadata_dir():
            # Write algorithm definition so that training scripts etc. can read it
            self._write_algorithm_definition()

            no_encode_cache_assignment = (
                execution_target == "encode-cache"
                and self.encode_partition_dates is not None
                and not self.encode_partition_dates
            )
            available_predict_parameter_cache_path = (
                None
                if no_encode_cache_assignment or _reuse_parameter_source or execution is not None
                else self.available_predict_parameter_cache_path()
            )
            predict_parameters_prepared = _reuse_parameter_source
            encode_parameters_prepared = False
            if execution is not None and execution.binding(self) is not None:
                result["package_predict_params"] = execution.import_binding(self)
                predict_parameters_prepared = True
            elif _reuse_parameter_source:
                result["package_predict_params"] = {
                    "source": self.parameter_source_path(),
                    "package": None,
                    "type": "predict",
                    "skipped": "Because ancestor parameters were available",
                }
            elif execution_target != "encode-cache" and available_predict_parameter_cache_path:
                self._step_predict_parameter(result, materialize_parameter_package=materialize_parameter_package)
                predict_parameters_prepared = True
            elif (
                not no_encode_cache_assignment
                and not self.algorithm_is_state
                and self.should_train()
                and self.available_encode_parameter_cache_path()
            ):
                # Import the whole cached subtree before any child can regenerate its artifacts.
                self._step_encode_parameter(result)
                encode_parameters_prepared = True

            # Prepare dependencies
            deps_time = time.time()
            with_parameter_cache_path = _recursive_get(
                self.algorithm_definition, ["hotvect_execution_parameters", "with_parameter"]
            )
            if execution is not None and execution.binding(self) is not None:
                result["dependencies"] = {"skipped": "The published parameter includes the complete dependency graph"}
            elif with_parameter_cache_path and self.dependency_pipelines:
                logger.info(
                    f'"with_parameter" is specified for {self.algorithm_name}; skipping dependency preparation for: '
                    f"{sorted(self.dependency_pipelines.keys())}. "
                    f"Assuming dependency artifacts are bundled in the provided parameter package: {with_parameter_cache_path}"
                )
                result["dependencies"] = {"skipped": "Because with_parameter was specified"}
            elif self.dependency_pipelines:
                result["dependencies"] = {}
                logger.info(f"Preparing dependencies for: {self.algorithm_name}")
                for algorithm_name, pipeline in self.dependency_pipelines.items():
                    logger.info(f"Preparing dependency: {algorithm_name} for {self.algorithm_name}")
                    dependency_target = self._target_for_dependency(pipeline, parent_target=execution_target)
                    dependency_result = pipeline.run_all(
                        clean=self.clean_output_after_run,
                        target=dependency_target,
                        materialize_parameter_package=False,
                        _reuse_parameter_source=predict_parameters_prepared or encode_parameters_prepared,
                    )
                    result["dependencies"][algorithm_name] = dependency_result
                logger.info(f"Prepared all dependencies: {self.dependency_pipelines.keys()} for {self.algorithm_name}")
            result["timing_info_sec"]["prepare_dependencies"] = time.time() - deps_time

            if not predict_parameters_prepared or execution_target == "encode-cache":
                if no_encode_cache_assignment:
                    reason = "Because no encode partition dates were assigned"
                    result["package_encode_params"] = {"skipped": reason}
                    result["encode"] = {"skipped": reason}
                    result["train"] = {"skipped": reason}
                    result["timing_info_sec"]["encode_parameter"] = 0.0
                    result["timing_info_sec"]["encode"] = 0.0
                    result["timing_info_sec"]["train"] = 0.0
                elif self.algorithm_is_state:
                    # State algorithms: generate state but skip encode parameter packaging
                    logger.info(f"Algorithm {self.algorithm_name} is a state. Generating it")
                    encode_parameter_times = time.time()
                    self.generate_states()
                    result["package_encode_params"] = {"skipped": "State algorithms don't need encode parameters"}
                    result["timing_info_sec"]["encode_parameter"] = time.time() - encode_parameter_times
                elif self.should_train():
                    # Algorithms with training: full pipeline, or encode-cache prewarm target.
                    if not encode_parameters_prepared and not _reuse_parameter_source:
                        self._step_encode_parameter(result)
                    self._step_encode(result)
                    if execution_target == "encode-cache":
                        result["train"] = {"skipped": "Because target was encode-cache"}
                        result["timing_info_sec"]["train"] = 0.0
                    else:
                        self._step_train(result)
                else:
                    # Algorithms without training and not state: skip encode parameters
                    logger.info(f"Algorithm {self.algorithm_name} does not have a training step")
                    result["package_encode_params"] = {"skipped": "No training step"}
            else:
                logger.info(
                    "Reusing prepared predict parameters for %s, skipping encode and train",
                    self.algorithm_name,
                )

            if execution_target == "encode-cache":
                result["package_predict_params"] = {"skipped": "Because target was encode-cache"}
                result["timing_info_sec"]["predict_parameter"] = 0.0
                self._skip_stages(
                    result,
                    ["predict", "evaluate", "performance_test", "encode_test", "audit"],
                    "Because target was encode-cache",
                )
                if clean:
                    logger.info(f"Cleaning output dir for {self.algorithm_name}")
                    self.clean_output()
                    logger.info(f"Cleaned output dir for {self.algorithm_name}")

                result["timing_info_sec"]["total_time"] = time.time() - start_time
                self._write_data(result, os.path.join(self.metadata_path(), "result.json"))
                logger.info(f"Completed {self.algorithm_name}: {self.__dict__}")
                return result

            if not predict_parameters_prepared:
                self._step_predict_parameter(result, materialize_parameter_package=materialize_parameter_package)

            inference_stages = ["predict", "evaluate", "performance_test", "encode_test", "audit"]
            if self.algorithm_is_state:
                logger.info(f"Algorithm {self.algorithm_name} is a state. There are no evaluation steps")
                self._restore_generate_state_metadata()
                self._skip_stages(result, inference_stages, "This algorithm is a state")
            elif execution_target == "parameters":
                if _recursive_get(self.algorithm_definition, ["hotvect_execution_parameters", "with_parameter"]):
                    logger.info(
                        f'"with_parameter" is specified for {self.algorithm_name}, skipping all steps {inference_stages}'
                    )
                    self._skip_stages(result, inference_stages, "Because with_parameter was specified")
                else:
                    logger.info("Target is parameters for %s, skipping inference stages", self.algorithm_name)
                    self._skip_stages(result, inference_stages, "Because target was parameters")
            else:
                inference_data_paths = (
                    self.prediction_data_paths() if execution_target == "predict" else self.test_data_paths()
                )
                if len(inference_data_paths) > 0:
                    logger.info(
                        "We have valid %s data for %s",
                        "prediction" if execution_target == "predict" else "test",
                        self.algorithm_name,
                    )
                    self._step_predict(result, execution_target)
                    if execution_target == "predict":
                        self._skip_stages(
                            result,
                            ["evaluate", "performance_test", "encode_test", "audit"],
                            "Because target was predict",
                        )
                    else:
                        self._step_evaluate(result, True)
                        if self.execute_performance_test:
                            self._step_performance_test(result, True)
                            self._record_benchmark_contract(result, inference_data_paths)
                        else:
                            result["performance_test"] = {
                                "skipped": "Because execute_performance_test=False was specified"
                            }
                            result["timing_info_sec"]["performance_test"] = 0.0
                            logger.info(
                                "Performance-test skipped: %s because execute_performance_test=False was specified",
                                self.algorithm_name,
                            )
                        self._step_encode_test_data(result)
                        self._step_execute_audit(result)
                else:
                    if execution is not None and self._get_test_data_prefix():
                        raise ValueError(f"Cannot finalize {self.algorithm_name}: required evaluation data is missing")
                    logger.info(
                        "No %s data available, skipping tasks %s for: %s",
                        "prediction" if execution_target == "predict" else "test",
                        inference_stages,
                        self.algorithm_name,
                    )
                    self._skip_stages(
                        result,
                        inference_stages,
                        (
                            "Because no prediction data was available"
                            if execution_target == "predict"
                            else "Because no test data was available"
                        ),
                    )

            if execution is not None:
                execution.complete(self, result)

            if clean:
                logger.info(f"Cleaning output dir for {self.algorithm_name}")
                self.clean_output()
                logger.info(f"Cleaned output dir for {self.algorithm_name}")

            result["timing_info_sec"]["total_time"] = time.time() - start_time
            if execution is not None and execution.paths[id(self)] == execution.plan.root:
                result["published_parameters"] = execution.published_results()
            self._write_data(result, os.path.join(self.metadata_path(), "result.json"))
            logger.info(f"Completed {self.algorithm_name}: {self.__dict__}")
            return result

    def _target_when_used_as_dependency(self) -> str:
        for stage in ["predict", "evaluate", "performance-test"]:
            if (
                _recursive_get(
                    self.algorithm_definition,
                    ["hotvect_execution_parameters", stage, "enabled"],
                    None,
                )
                is True
            ):
                return "evaluate"
        return "parameters"

    def _target_for_dependency(
        self,
        dependency: "AlgorithmPipeline",
        *,
        parent_target: str | None = None,
    ) -> str:
        execution = self.algorithm_pipeline_context.training_execution
        if execution is not None:
            return execution.target(dependency)
        if (parent_target or self.run_target) == "encode-cache" and not dependency.algorithm_is_state:
            return "encode-cache"
        training_image_major_version = _training_container_hotvect_major(
            self.algorithm_definition.get("training_container")
        )
        if training_image_major_version is not None and training_image_major_version < 10:
            return "evaluate"
        return dependency._target_when_used_as_dependency()

    def _resolve_run_target(self, *, evaluate: bool, target: str | None) -> str:
        if target is not None:
            return _normalize_run_target(target)
        if not evaluate:
            return "parameters"
        return _normalize_run_target(self.run_target)

    def _validate_runtime_target(self, target: str) -> None:
        if target not in {"parameters", "evaluate"} and not self.algorithm_definition.get(
            "algorithm_factory_classname"
        ):
            raise ValueError(
                f"Algorithm {self.algorithm_name} requires algorithm_factory_classname for target {target!r}. "
                "Generator-only definitions support 'parameters' and 'evaluate' without inference stages."
            )

    @staticmethod
    def _skip_stages(result: dict[str, Any], stages: list[str], reason: str) -> None:
        for stage in stages:
            result[stage] = {"skipped": reason}
            result["timing_info_sec"][stage] = 0.0

    def _step_execute_audit(self, result):
        if self.execute_audit:
            logger.info(f"Auditing: {self.algorithm_name}")
            audit_times = time.time()
            result["audit"] = self.audit()
            result["timing_info_sec"]["audit"] = time.time() - audit_times
            logger.info(f"Audited: {self.algorithm_name}")
        else:
            logger.info(f"Audit skipped: {self.algorithm_name} because execute_audit=False was specified")
            result["audit"] = {"skipped": "Because execute_audit=False was specified"}

    def _step_encode_test_data(self, result):
        if self.encode_test_data:
            logger.info(f"Encoding test data for: {self.algorithm_name}")
            encode_test_times = time.time()
            result["encode_test"] = self.encode_test()
            result["timing_info_sec"]["encode_test"] = time.time() - encode_test_times
            logger.info(f"Encoded test data for: {self.algorithm_name}")
        else:
            result["encode_test"] = {"skipped": "Because encode_test_data=False was specified"}
            logger.info(
                f"Encoding test data skipped: {self.algorithm_name} because encode_test_data=False was specified"
            )

    def _step_performance_test(self, result: dict[str, Any], evaluate: bool):
        perftest_times = time.time()
        result["performance_test"] = self.performance_test(evaluate)
        result["timing_info_sec"]["performance_test"] = time.time() - perftest_times

    def _record_benchmark_contract(self, result: dict[str, Any], source_paths: list[str]) -> None:
        performance_metadata = result.get("performance_test")
        if not isinstance(performance_metadata, dict) or "skipped" in performance_metadata:
            return
        result[BENCHMARK_CONTRACT_KEY] = self._build_benchmark_contract(performance_metadata, source_paths)

    def _build_benchmark_contract(
        self, performance_metadata: dict[str, Any], source_paths: list[str]
    ) -> dict[str, Any]:
        context_contract = None
        pipeline_context = getattr(self, "algorithm_pipeline_context", None)
        if pipeline_context is not None:
            context_contract = getattr(pipeline_context, "benchmark_contract", None)
        if context_contract is not None and not isinstance(context_contract, dict):
            context_contract = None

        parameter_path = self.parameter_source_path()

        output_prefixes: dict[str, Any] = {}
        try:
            output_prefixes["metadata"] = self.metadata_path()
        except Exception:
            logger.debug("Could not resolve metadata path for benchmark contract", exc_info=True)
        try:
            output_prefixes["output"] = self.output_path()
        except Exception:
            logger.debug("Could not resolve output path for benchmark contract", exc_info=True)
        try:
            output_prefixes["performance_metadata"] = self._stage_metadata_dir("performance-test")
        except Exception:
            logger.debug("Could not resolve performance metadata path for benchmark contract", exc_info=True)

        return build_benchmark_contract(
            base_contract=context_contract,
            parameter_path=parameter_path,
            source_paths=source_paths,
            samples=performance_metadata.get("samples", performance_metadata.get("requested_samples")),
            sample_pool_size=performance_metadata.get(
                "sample_pool_size", performance_metadata.get("requested_sample_pool_size")
            ),
            target_rps=performance_metadata.get("target_rps", performance_metadata.get("requested_target_rps")),
            target_throughput_fraction=performance_metadata.get("requested_target_throughput_fraction"),
            max_threads=performance_metadata.get("max_threads"),
            workload_mode=performance_metadata.get(
                "workload_mode", performance_metadata.get("requested_workload_mode")
            ),
            execution_command=performance_metadata.get("execution_command"),
            output_prefixes=output_prefixes,
        )

    def _step_evaluate(self, result: dict[str, Any], evaluate: bool):
        evaluate_times = time.time()
        result["evaluate"] = self.evaluate(evaluate)
        result["timing_info_sec"]["evaluate"] = time.time() - evaluate_times

    def _step_predict(self, result: dict[str, Any], execution_target: str):
        predict_times = time.time()
        result["predict"] = self.predict(evaluate=(execution_target == "evaluate"), target=execution_target)
        result["timing_info_sec"]["predict"] = time.time() - predict_times

    def _step_predict_parameter(self, result, *, materialize_parameter_package: bool):
        package_times = time.time()
        result["package_predict_params"] = self.package_predict_parameters(
            materialize_parameter_package=materialize_parameter_package
        )
        result["timing_info_sec"]["package_predict_params"] = time.time() - package_times

    def _step_train(self, result):
        train_times = time.time()
        result["train"] = self.train()
        result["timing_info_sec"]["train"] = time.time() - train_times

    def _step_encode(self, result):
        encode_times = time.time()
        result["encode"] = self.encode()
        result["timing_info_sec"]["encode"] = time.time() - encode_times

    def _step_encode_parameter(self, result):
        encode_parameter_times = time.time()
        if self.algorithm_is_state:
            logger.info(f"Algorithm {self.algorithm_name} is a state. Generating it")
            self.generate_states()
        result["package_encode_params"] = self.package_encode_parameters()
        result["timing_info_sec"]["encode_parameter"] = time.time() - encode_parameter_times

    def _stage_metadata_dir(self, stage: str) -> str:
        return os.path.join(self.metadata_path(), stage)

    def _stage_metadata_file(self, stage: str) -> str:
        return os.path.join(self._stage_metadata_dir(stage), "metadata.json")

    def _restore_generate_state_metadata(self) -> None:
        """Materialize the generate-state report carried with the state, also when the state was reused."""
        source = self._generate_state_metadata_parameter_path()
        # Older parameters and state caches, and state_output_filename state caches, lack the report.
        # hotvect_state_dependency_metadata rejects such dependencies.
        if os.path.isfile(source):
            os.makedirs(self._stage_metadata_dir("generate-state"), exist_ok=True)
            shutil.copy2(source, self._stage_metadata_file("generate-state"))

    @staticmethod
    def _task_name_to_offline_util_subcommand(task_name: str) -> str | None:
        # hotvect-offline-util uses picocli subcommands (encode, predict, audit, generate-state, performance-test, ...).
        # Keep task_name as-is for JVM arg lookup (it is used to read hotvect_execution_parameters.<task>.jvm_args),
        # and translate only for CLI invocation.
        return {
            "encode": "encode",
            "predict": "predict",
            "audit": "audit",
            "performance-test": "performance-test",
            "generate-state": "generate-state",
            "generate-snapshot": "generate-snapshot",
            "generate-patch": "generate-patch",
        }.get(task_name)

    def _base_command(self, task_name: str, metadata_location: str, max_threads: int = -1) -> list[str]:
        from hotvect.training.execution import shared_pipeline_roots

        independent = list(shared_pipeline_roots(self))
        ret = [
            "java",
            "-cp",
            f"{hotvect.hotvectjar.HOTVECT_JAR_PATH}",
        ]
        resolved_jvm_args = normalize_runtime_jvm_args(
            _get_jvm_args(
                self.algorithm_definition,
                "generate-state" if task_name in {"generate-snapshot", "generate-patch"} else task_name,
                self.algorithm_pipeline_context.jvm_options,
            )
        )
        ret.extend(resolved_jvm_args)
        subcommand = self._task_name_to_offline_util_subcommand(task_name)
        source = self.algorithm_pipeline_context.algorithm_source
        if independent and not (isinstance(source, EmsHistorySource) and subcommand in {"predict", "performance-test"}):
            if subcommand not in {"encode", "audit", "predict", "performance-test"}:
                raise ValueError(f"{subcommand} does not support fixed shared dependency compositions")
            source = FixedCompositionSource(
                Path(self._write_fixed_composition(subcommand)),
                source.domain_model_jars
                if source
                else tuple(self.algorithm_pipeline_context.additional_jar_files or []),
            )
        if (
            isinstance(source, EmsHistorySource)
            and source.composition_path is not None
            and subcommand in {"encode", "audit"}
        ):
            source = FixedCompositionSource(
                source.composition_path, source.domain_model_jars, parameter_store=source.parameter_store
            )
        composed = source is not None and (
            subcommand in {"predict", "performance-test"}
            or (subcommand in {"encode", "audit"} and isinstance(source, FixedCompositionSource))
        )
        ret.extend(
            [
                "com.hotvect.offlineutils.commandline.Main",
                *([subcommand] if subcommand else []),
                "--algorithm-jar",
                f"{self.algorithm_jar_path()}",
                "--algorithm-definition",
                self._write_algorithm_definition(),
                "--metadata-path",
                metadata_location,
            ]
        )
        if composed:
            if isinstance(source, (FixedCompositionSource, EmsHistorySource)) and not (
                independent and isinstance(source, FixedCompositionSource)
            ):
                from hotvect.offline.parameter_history import prepare_source

                if isinstance(source, EmsHistorySource) and source.composition_path is not None:
                    encoding_source = FixedCompositionSource(
                        source.composition_path, source.domain_model_jars, parameter_store=source.parameter_store
                    )
                    if encoding_source in self._prepared_offline_sources:
                        source = replace(
                            source,
                            composition_path=self._prepared_offline_sources[encoding_source].composition_path,
                            parameter_store=None,
                        )
                if source not in self._prepared_offline_sources:
                    self._prepared_offline_sources[source] = prepare_source(
                        source,
                        destination=Path(self.metadata_path())
                        / f"prepared-source-{len(self._prepared_offline_sources)}.json",
                    )
                source = self._prepared_offline_sources[source]
            ret.extend(build_offline_algorithm_source_args(source))
            ret.extend(
                [
                    "--parameters",
                    (
                        self.parameter_source_path()
                        if subcommand in {"encode", "audit"}
                        else self.materialize_predict_parameter_package()
                    ),
                ]
            )
        elif self.algorithm_pipeline_context.additional_jar_files:
            ret.extend(
                [
                    "--additional-jars",
                    ",".join(str(x) for x in self.algorithm_pipeline_context.additional_jar_files),
                ]
            )
        if source is not None and not composed and subcommand in {"encode", "audit"}:
            ret.extend(["--parameters", self.parameter_source_path()])
        # Execution options are subcommand-specific in picocli. (E.g., generate-state does not accept max-threads.)
        supports_execution_options = subcommand in {"encode", "predict", "audit", "performance-test"}
        if supports_execution_options:
            if max_threads >= 1:
                # Caller wants to override max threads parameter
                ret.extend(["--max-threads", str(max_threads)])
            elif self.algorithm_pipeline_context.max_threads:
                # No overrides at method level, but we have a base level config
                ret.extend(["--max-threads", str(self.algorithm_pipeline_context.max_threads)])
            # Using base config even if max threads was overriden isn't ideal, but use case for method
            # level override is performance test, in which case there should be no changes needed to
            # batch size, and queue length should merely be bigger than necessary which shouldn't be a
            # problem
            if self.algorithm_pipeline_context.queue_length:
                ret.extend(["--queue-length", str(self.algorithm_pipeline_context.queue_length)])
            if self.algorithm_pipeline_context.read_queue_length:
                ret.extend(["--read-queue-length", str(self.algorithm_pipeline_context.read_queue_length)])
            if self.algorithm_pipeline_context.write_queue_length:
                ret.extend(["--write-queue-length", str(self.algorithm_pipeline_context.write_queue_length)])
            if self.algorithm_pipeline_context.batch_size:
                ret.extend(["--batch-size", str(self.algorithm_pipeline_context.batch_size)])
        return ret

    def _write_fixed_composition(self, task: str) -> str:
        from hotvect.training.execution import shared_pipeline_roots

        self.validate_shared_composition()
        algorithms = {}
        workload = _recursive_get(
            self.algorithm_definition, ["hotvect_execution_parameters", "performance-test", "workload_mode"]
        )
        use_history = task != "performance-test" or str(workload).strip().lower() == "batch"

        def include(node):
            identity = node.algorithm_id_slug()
            parameter_path = Path(node.parameter_source_path())
            if node is not self and "patch_interval" in node.algorithm_definition.get("parameter_updates", {}):
                execution = self.algorithm_pipeline_context.training_execution
                if execution is None:
                    raise ValueError("Historical shared dependencies require a parameter store")
                parameter_path = (
                    execution.replay_snapshot(node, self) if use_history else execution.selected_parameter(node, self)
                )
            selected = {
                "jar_uri": Path(node.algorithm_jar_path()).resolve().as_uri(),
                # Keep the conventional store layout of a FastFile-backed view;
                # resolving its symlinks would discard algorithm/version parents.
                "parameter": {"uri": parameter_path.absolute().as_uri()},
            }
            if identity in algorithms:
                if algorithms[identity] != selected:
                    raise ValueError(f"Conflicting fixed shared artifact for {identity}")
                return
            algorithms[identity] = selected
            for child in shared_pipeline_roots(node):
                include(child)

        include(self)
        source = self.algorithm_pipeline_context.algorithm_source
        document = (
            json.loads(source.composition_path.read_text())
            if isinstance(source, FixedCompositionSource)
            else {"algorithms": {}, "slot_bindings": {}}
        )
        # Explicit slot selections stay pinned; prepared shared children use this invocation's parameters.
        document["algorithms"].update(algorithms)
        document["root"] = self.algorithm_id_slug()
        document["root_definition"] = self.algorithm_definition
        return self._write_data(
            document,
            os.path.join(self.metadata_path(), "composition.json"),
        )

    def validate_shared_composition(self) -> None:
        from hotvect.training.execution import shared_pipeline_roots

        if not any(shared_pipeline_roots(self)):
            return
        if self.algorithm_is_state:
            raise ValueError("Fixed shared compositions do not support state generation")

    def _parameter_arguments(self) -> list[str]:
        from hotvect.training.execution import shared_pipeline_roots

        return (
            []
            if self.algorithm_pipeline_context.algorithm_source is not None or any(shared_pipeline_roots(self))
            else ["--parameters", self.parameter_source_path()]
        )

    def _resolve_cache_path(self, task_paths: list[str], cache_file_name=None) -> str | None:
        """
        Resolve the cache path for a given task.

        If 'cache_base_dir' is defined in 'hotvect_execution_parameters',
        caching is enabled by default for all tasks unless explicitly disabled.

        Parameters:
        - task_paths: List of task identifiers (e.g., ['encode']).
        - cache_file_name: Optional file name to append to the cache path.

        Returns:
        - The resolved cache path as a string if caching is enabled,
          or None if caching is disabled for the task.
        """
        # Existing cache keys do not prove exact child-artifact lineage. Planned
        # production must not consume or publish entries in those cache namespaces.
        if self.algorithm_pipeline_context.training_execution is not None or self._generation() is not None:
            return None
        # Retrieve the stage cache override, falling back to the root cache policy.
        cache_override, is_task_override = self._task_cache_override(task_paths)
        cache_base_dir = self._effective_cache_base_dir()
        if cache_override is not None and not isinstance(cache_override, (bool, str)):
            raise ValueError(f"Invalid {'.'.join(task_paths)}.cache value. Use true, false, or an explicit path.")

        # Determine caching behavior
        if task_paths == ["encode"] and not self._encode_run_cache_enabled():
            return None
        if task_paths == ["encode"] and cache_override in {True, "run"}:
            cache_override = True
        if not is_task_override and cache_override == "run":
            cache_override = True
        if not is_task_override and cache_override == "partition":
            return None
        if cache_override is False:
            # Caching is explicitly disabled for this task
            return None
        elif cache_override is True or (cache_override is None and cache_base_dir):
            # Use the default cache path
            if not cache_base_dir:
                raise ValueError(
                    "Caching is enabled but 'cache_base_dir' is not specified under 'hotvect_execution_parameters.cache_base_dir'."
                )
            template = os.path.join(
                cache_base_dir,
                self._cache_algorithm_key(),
                "runs",
                self.parameter_version,
                *task_paths,
            )
        elif isinstance(cache_override, str):
            # Use the specific cache path provided in 'cache' override
            template = cache_override
        else:
            # Caching is not enabled for this task
            return None

        # Render the cache path template
        cache_path = _TEMPLATES.from_string(template).render(
            hyperparameter_slug=self.hyperparameter_slug(),
            parameter_version=self.parameter_version,
        )

        # Append the cache file name if provided
        if cache_file_name:
            # If the user explicitly provided a cache path string override, it may already point to the final
            # file/directory. For example, docs show:
            #   hotvect_execution_parameters.train.cache = ".../predict-parameters.zip"
            # In that case, we should not append the file name again.
            normalized = cache_path[:-1] if cache_path.endswith("/") else cache_path
            if isinstance(cache_override, str) and os.path.basename(normalized) == cache_file_name:
                return cache_path
            return os.path.join(cache_path, cache_file_name)
        else:
            return cache_path

    def generate_states(self) -> dict:
        """Generate state files with directory-based caching"""
        definition = cast(StateAlgorithmDefinition, self.algorithm_definition)
        output_path = self.state_output_path()
        os.makedirs(os.path.dirname(output_path), exist_ok=True)
        state_output_filename = definition.get("state_output_filename")
        if state_output_filename is not None:
            logger.warning(
                "state_output_filename is deprecated and will be removed: %s writes its state to the "
                "algorithm's parameter-source directory unless it is set. Remove it from the definition.",
                self.algorithm_name,
            )
        state_dir_name = os.path.basename(
            state_output_filename if state_output_filename is not None else self.output_path()
        )
        state_cache_path = self._resolve_cache_path(["generate-state"], state_dir_name)

        def materialize_cached_state(available_cache_path: str) -> None:
            trydelete(output_path)
            if os.path.isdir(available_cache_path):
                shutil.copytree(available_cache_path, output_path)
            else:
                shutil.copy2(available_cache_path, output_path)

        # Handle S3 cache separately from local cache
        if state_cache_path and state_cache_path.startswith("s3://") and not self._cache_refresh_enabled():
            # S3 cache: download directly to output_path (no symlink needed)
            logger.info(f"Skipping state generation for {self.algorithm_name}, using S3 cache at {state_cache_path}")
            available_cache_path = as_locally_available_content(state_cache_path, os.path.dirname(output_path))
            if available_cache_path:
                materialize_cached_state(available_cache_path)
                return {
                    "source": state_cache_path,
                    "skipped": f"Used cache at: {state_cache_path}",
                }
        elif state_cache_path and not self._cache_refresh_enabled():
            # Local cache: check if exists and symlink to avoid copying
            available_cache_path = as_locally_available_content(state_cache_path, self.cache_path())
            if available_cache_path:
                logger.info(
                    f"Skipping state generation for {self.algorithm_name}, using local cache at {state_cache_path}"
                )
                materialize_cached_state(available_cache_path)
                return {
                    "source": state_cache_path,
                    "skipped": f"Used cache at: {state_cache_path}",
                }

        # Resolve the inputs and runner before replacing any previous local output.
        generation_request = self.state_generation_request(output_path)
        for name, source in generation_request["sources"].items():
            if "table" in source:
                raise ValueError(f"Input {name} requires the hotvect-spark JAR task to read table {source['table']}")
        stage = "generate-state"
        metadata_dir = self._stage_metadata_dir(stage)
        clean_dir(metadata_dir)
        trydelete(output_path)
        logger.info(f"Generating state for {self.algorithm_name} at {output_path}")
        request_path = Path(metadata_dir) / "generation-request.json"
        self._write_data(generation_request, request_path)
        kind = "patch" if "base_training_cutoff_time" in generation_request else "snapshot"
        cmd = self._base_command(f"generate-{kind}", metadata_dir)
        cmd.extend(["--request", str(request_path)])
        self._stream_output_to_stage_log(stage=stage, cmd=cmd)
        metadata = read_json(self._stage_metadata_file(stage))
        logger.info(f"Generated state for {self.algorithm_name} at {output_path}")
        # Carry the report with the state so cached and reused parameters can restore it.
        shutil.copy2(self._stage_metadata_file(stage), self._generate_state_metadata_parameter_path())

        if state_cache_path and "skipped" not in metadata.keys():
            # Store generated directory tree in cache
            logger.info(f"Storing state cache for {self.algorithm_name} at {state_cache_path}")
            store_file(output_path, state_cache_path)

        return metadata

    def state_generation_request(self, destination: str) -> dict:
        """Build the request consumed by both the file runner and the Spark JAR task."""
        generation = self._generation()
        kind = generation.artifact_type if generation else "snapshot"
        sources = {
            name: self.state_source_data(name)
            for name, spec in self.algorithm_definition["source_data"].items()
            if spec.get("read_by") in (None, kind)
        }
        return self._state_generation_request(sources, destination)

    def _state_generation_request(self, sources: dict[str, dict], destination: str) -> dict:
        """Explicit JVM generation inputs. Input provenance is recorded in the parameter metadata, not sent."""
        generation = self._generation()
        request = {
            "training_cutoff_time": self._effective_training_cutoff_time().isoformat(),
            "sources": sources,
            "destination_dir": destination,
        }
        if generation is not None and generation.artifact_type == "patch":
            request["base_training_cutoff_time"] = generation.base_training_cutoff_time.isoformat()
        return request

    def available_encode_parameter_cache_path(self) -> str | None:
        encoding_parameter_cache_path = self._resolve_cache_path(["generate-state"], "encoding-parameters.zip")
        return (
            None
            if self._cache_refresh_enabled()
            else as_locally_available_content(encoding_parameter_cache_path, self.cache_path())
        )

    def package_encode_parameters(self) -> dict:
        encoding_parameter_cache_path = self._resolve_cache_path(["generate-state"], "encoding-parameters.zip")
        available_encoding_parameter_cache_path = self.available_encode_parameter_cache_path()
        if available_encoding_parameter_cache_path:
            logger.info(
                "Using cached encode parameters for %s at %s",
                self.algorithm_name,
                available_encoding_parameter_cache_path,
            )
            return self._prepare_parameter_source_from_archive(
                is_encode=True,
                parameter_archive_path=available_encoding_parameter_cache_path,
            )

        materialize_package = encoding_parameter_cache_path is not None
        metadata = self._prepare_parameter_source(
            is_encode=True,
            package_path=self.encode_parameter_file_path() if materialize_package else None,
        )
        if materialize_package:
            self._materialize_parameter_package(is_encode=True)
            logger.info(f"Caching encoding parameters for {self.algorithm_name} at {encoding_parameter_cache_path}")
            store_file(self.encode_parameter_file_path(), encoding_parameter_cache_path)
        return metadata

    def _prepare_parameter_source(
        self,
        *,
        is_encode: bool,
        package_path: str | None,
    ) -> dict[str, Any]:
        parameter_source_path = self.parameter_source_path()
        Path(parameter_source_path).mkdir(parents=True, exist_ok=True)
        self._validate_parameter_source_artifacts(is_encode=is_encode)
        self._write_data(self.algorithm_definition, self._algorithm_parameter_definition_path())
        self._parameter_source_algorithms.add(self.algorithm_name)
        for name, dependency in self.dependency_pipelines.items():
            if name not in self.shared_dependencies:
                self._parameter_source_algorithms.update(dependency._parameter_source_algorithms)

        parameter_metadata_path = self._algorithm_parameter_metadata_path()
        parameter_metadata_name = os.path.join(self.algorithm_name, "algorithm-parameters.json")
        sources = [
            (source_path, package_name)
            for source_path, package_name in self._parameter_source_entries()
            if package_name != parameter_metadata_name
        ]

        generation = self._generation()
        algorithm_parameters = {
            "algorithm_name": self.algorithm_name,
            "algorithm_version": self.algorithm_version,
            "hyperparameter_version": self.hyper_parameter_version,
            "parameter_id": self.parameter_version,
            "ran_at": self.ran_at,
            "training_cutoff_time": (
                generation.training_cutoff_time.isoformat()
                if generation is not None
                else self.training_cutoff_time.isoformat()
            ),
            "algorithm_definition": self.algorithm_definition,
            "sources": sources,
            "source": parameter_source_path,
            "package": package_path,
            "type": "encode" if is_encode else "predict",
        }
        from hotvect.training.execution import shared_pipeline_roots, walk_pipeline
        from hotvect.training.policy import json_values_match

        shared_parameters = {}
        for shared in shared_pipeline_roots(self):
            for _, node in walk_pipeline(shared):
                metadata = read_json(node._algorithm_parameter_metadata_path())
                if node.algorithm_name in shared_parameters and not json_values_match(
                    shared_parameters[node.algorithm_name], metadata
                ):
                    raise ValueError(f"Conflicting shared parameter binding: {node.algorithm_name}")
                shared_parameters[node.algorithm_name] = metadata
        if shared_parameters:
            algorithm_parameters["shared_parameters"] = shared_parameters
        if generation is not None:
            algorithm_parameters.update(generation.to_dict())
        self._write_data(algorithm_parameters, parameter_metadata_path)

        return algorithm_parameters

    def _validate_parameter_source_artifacts(self, *, is_encode: bool) -> None:
        if self.algorithm_is_state:
            state_output_path = Path(self.state_output_path())
            if state_output_path.is_file():
                return
            if state_output_path.is_dir():
                metadata_paths = {
                    Path(self._algorithm_parameter_metadata_path()).resolve(),
                    Path(self._algorithm_parameter_definition_path()).resolve(),
                    Path(self._generate_state_metadata_parameter_path()).resolve(),
                }
                if any(path.resolve() not in metadata_paths for path in state_output_path.rglob("*") if path.is_file()):
                    return

            definition = cast(StateAlgorithmDefinition, self.algorithm_definition)
            if definition.get("state_output_filename") is not None:
                raise FileNotFoundError(
                    f"No state files found for {self.algorithm_name}. "
                    f"Expected configured state output path at {state_output_path} to be a file or directory."
                )
            raise FileNotFoundError(f"No files found in state directory for {self.algorithm_name}: {state_output_path}")

        if "command" not in self.algorithm_definition.get("training", {}) or is_encode:
            return

        parameter_path = Path(self.parameter_file_path())
        if _uses_legacy_model_parameter_path(self.algorithm_definition):
            parameter_path = parameter_path / "model.parameter"
        if not parameter_path.exists():
            raise FileNotFoundError(
                f"No parameter artifacts found for {self.algorithm_name}. Expected {parameter_path}."
            )

    def _prepare_parameter_source_from_archive(
        self,
        *,
        is_encode: bool,
        parameter_archive_path: str,
        namespaces: set[str] | None = None,
    ) -> dict[str, Any]:
        parameter_source_path = self.parameter_source_path()
        with zipfile.ZipFile(parameter_archive_path, "r") as archive:
            source_algorithms = self._validate_parameter_archive(archive)
            if namespaces is not None:
                if namespaces - source_algorithms:
                    raise ValueError("Parameter archive does not contain all planned namespaces")
                source_algorithms = namespaces
            if self._owns_parameter_source_root:
                clean_dir(parameter_source_path)
            else:
                Path(parameter_source_path).mkdir(parents=True, exist_ok=True)

            for archive_member in archive.infolist():
                if namespaces is not None and archive_member.filename.split("/", 1)[0] not in namespaces:
                    continue
                target_path = resolve_path_within_base(parameter_source_path, archive_member.filename)
                if archive_member.is_dir():
                    if target_path.exists() and not target_path.is_dir():
                        raise ValueError(
                            f"Conflicting parameter source entry: {archive_member.filename} "
                            f"from {target_path} and {parameter_archive_path}:{archive_member.filename}"
                        )
                    target_path.mkdir(parents=True, exist_ok=True)
                    continue

                if target_path.exists() or target_path.is_symlink():
                    if self._archive_member_matches(archive, archive_member, target_path):
                        continue
                    raise ValueError(
                        f"Conflicting parameter source entry: {archive_member.filename} "
                        f"from {target_path} and {parameter_archive_path}:{archive_member.filename}"
                    )

                target_path.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(archive_member, "r", force_zip64=True) as source, open(target_path, "wb") as target:
                    shutil.copyfileobj(source, target)

        self._parameter_source_algorithms = source_algorithms
        return {
            "sources": [parameter_archive_path],
            "source": parameter_source_path,
            "package": None,
            "type": "encode" if is_encode else "predict",
            "skipped": "Because cache was available",
        }

    def _validate_parameter_archive(self, archive: zipfile.ZipFile) -> set[str]:
        source_root = Path(self.parameter_source_path()).resolve()
        metadata_name = f"{self.algorithm_name}/algorithm-parameters.json"
        metadata_present = False
        source_algorithms: set[str] = set()
        for member in archive.infolist():
            try:
                target = resolve_path_within_base(source_root, member.filename)
            except ValueError as error:
                raise ValueError(
                    f"Invalid parameter archive entry {member.filename!r} in {archive.filename}: {error}"
                ) from error
            if member.is_dir():
                continue
            relative_parts = target.relative_to(source_root).parts
            if len(relative_parts) < 2:
                raise ValueError(
                    f"Invalid parameter archive entry {member.filename!r} in {archive.filename}: "
                    "files must be inside an algorithm directory"
                )
            source_algorithms.add(relative_parts[0])
            if member.filename == metadata_name:
                metadata_present = True
        if not metadata_present:
            raise ValueError(f"Parameter archive {archive.filename} does not contain required metadata {metadata_name}")
        return source_algorithms

    @staticmethod
    def _archive_member_matches(archive: zipfile.ZipFile, archive_member: zipfile.ZipInfo, target_path: Path) -> bool:
        if not target_path.is_file() or target_path.stat().st_size != archive_member.file_size:
            return False
        with archive.open(archive_member, "r", force_zip64=True) as source, open(target_path, "rb") as target:
            while source_chunk := source.read(1024 * 1024):
                if source_chunk != target.read(len(source_chunk)):
                    return False
        return True

    def _parameter_source_entries(self) -> list[tuple[str, str]]:
        parameter_source_path = self.parameter_source_path()
        if not os.path.isdir(parameter_source_path):
            raise FileNotFoundError(
                f"Parameter source does not exist for {self.algorithm_name}: {parameter_source_path}"
            )

        entries: list[tuple[str, str]] = []
        for algorithm_name in sorted(self._parameter_source_algorithms):
            algorithm_directory = os.path.join(parameter_source_path, algorithm_name)
            if not os.path.isdir(algorithm_directory):
                raise FileNotFoundError(
                    f"Parameter source {parameter_source_path} is missing algorithm directory {algorithm_name}"
                )
            for root, dirs, files in os.walk(algorithm_directory):
                dirs.sort()
                for filename in sorted(files):
                    source_path = os.path.join(root, filename)
                    package_name = os.path.relpath(source_path, parameter_source_path)
                    entries.append((source_path, package_name))
        return entries

    def _materialize_parameter_package(self, *, is_encode: bool) -> str:
        entries = self._parameter_source_entries()
        parameter_package_path = self.encode_parameter_file_path() if is_encode else self.predict_parameter_file_path()
        if parameter_package_path in self._materialized_parameter_packages and os.path.isfile(parameter_package_path):
            logger.info("Reusing parameter package for %s at %s", self.algorithm_name, parameter_package_path)
            return parameter_package_path
        parameter_metadata_path = self._algorithm_parameter_metadata_path()
        parameter_metadata = read_json(parameter_metadata_path)
        parameter_metadata["package"] = parameter_package_path
        with open(parameter_metadata_path, "w") as metadata_file:
            json.dump(parameter_metadata, metadata_file)

        Path(parameter_package_path).parent.mkdir(parents=True, exist_ok=True)
        trydelete(parameter_package_path)
        to_zip_archive(entries, parameter_package_path)
        self._materialized_parameter_packages.add(parameter_package_path)
        logger.info("Materialized parameter package for %s at %s", self.algorithm_name, parameter_package_path)
        return parameter_package_path

    def materialize_predict_parameter_package(self) -> str:
        return self._materialize_parameter_package(is_encode=False)

    def _resolve_encode_partition_cache_path(self, partition_date: date) -> str | None:
        if not self._encode_partition_cache_enabled():
            return None
        cache_root = self._cache_algorithm_root()
        if not cache_root:
            raise ValueError("Encode partition cache requires hotvect_execution_parameters.cache_base_dir")
        return os.path.join(cache_root, "partitions", "encode", f"dt={partition_date.isoformat()}")

    def _encode_partition_local_cache_dir(self, partition_date: date) -> str:
        return os.path.join(self.cache_path(), "partitions", "encode", f"dt={partition_date.isoformat()}")

    def _encode_partition_work_dir(self, partition_date: date) -> str:
        return os.path.join(self.cache_path(), "partition-work", "encode", f"dt={partition_date.isoformat()}")

    def _mounted_encode_partition_cache_path(self, partition_date: date) -> str | None:
        cache_root = self._cache_algorithm_root()
        if cache_root is None:
            return None
        cache_base_paths = self.algorithm_pipeline_context.partition_cache_base_paths or {}
        cache_base_path = cache_base_paths.get(cache_root)
        if cache_base_path is None:
            return None
        partition_path = Path(cache_base_path) / f"dt={partition_date.isoformat()}"
        return str(partition_path)

    @staticmethod
    def _has_encode_partition_success_marker(success_marker_path: str) -> bool:
        return os.path.isfile(success_marker_path)

    @staticmethod
    def _local_path_has_content(path: str) -> bool:
        if os.path.isfile(path):
            return os.path.getsize(path) > 0
        if not os.path.isdir(path):
            return False
        return any(
            os.path.getsize(os.path.join(root, filename)) > 0
            for root, _, filenames in os.walk(path)
            for filename in filenames
        )

    @staticmethod
    def _is_s3_not_found(error: ClientError) -> bool:
        return error.response.get("Error", {}).get("Code") in {"404", "NoSuchKey", "NotFound"}

    @staticmethod
    def _is_s3_precondition_failed(error: ClientError) -> bool:
        return error.response.get("Error", {}).get("Code") == "PreconditionFailed"

    @staticmethod
    def _s3_prefix_has_files(s3_prefix_uri: str, s3_client: Any) -> bool:
        bucket, prefix = require_s3_uri(s3_prefix_uri)
        prefix = prefix if prefix.endswith("/") else prefix + "/"
        response = s3_client.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1)
        return bool(response.get("Contents"))

    def _claim_encode_partition_cache_write(self, partition_cache_path: str) -> bool:
        started_cache_path = os.path.join(partition_cache_path, ENCODE_PARTITION_STARTED_MARKER)
        if partition_cache_path.startswith("s3://"):
            bucket, key = require_s3_uri(started_cache_path)
            try:
                boto3.client("s3").put_object(
                    Bucket=bucket,
                    Key=key,
                    Body=b"",
                    IfNoneMatch="*",
                )
            except ClientError as error:
                if self._is_s3_precondition_failed(error):
                    return False
                raise
            return True

        os.makedirs(partition_cache_path, exist_ok=True)
        try:
            with open(started_cache_path, "x", encoding="utf-8"):
                pass
        except FileExistsError:
            return False
        return True

    def _load_s3_encode_partition_cache(
        self,
        partition_date: date,
        partition_cache_path: str,
        local_cache_dir: str,
        source_paths: list[str],
    ) -> tuple[dict[str, Any] | None, bool]:
        s3_client = boto3.client("s3")
        success_cache_path = os.path.join(partition_cache_path, ENCODE_PARTITION_SUCCESS_MARKER)
        success_local_path = os.path.join(local_cache_dir, ENCODE_PARTITION_SUCCESS_MARKER)
        os.makedirs(os.path.dirname(success_local_path), exist_ok=True)
        try:
            download_s3_file(success_cache_path, Path(success_local_path), s3_client)
        except ClientError as error:
            if self._is_s3_not_found(error):
                has_content = self._s3_prefix_has_files(partition_cache_path, s3_client)
                if has_content:
                    logger.warning(
                        "Ignoring incomplete S3 encode partition cache for %s at %s; missing success marker. "
                        "This partition cache will not be overwritten.",
                        partition_date,
                        partition_cache_path,
                    )
                    return None, True
                logger.info("Encode partition cache miss for %s at %s", partition_date, partition_cache_path)
                return None, False
            raise

        encoded_cache_path = os.path.join(partition_cache_path, "encoded")
        schema_cache_path = os.path.join(partition_cache_path, "encoded-schema-description")
        encoded_local_path = as_locally_available_content(f"{encoded_cache_path.rstrip('/')}/", local_cache_dir)
        if encoded_local_path is None:
            raise FileNotFoundError(
                f"Published encode partition is missing its encoded directory: dt={partition_date.isoformat()}, "
                f"path={encoded_cache_path}"
            )

        schema_local_path = os.path.join(local_cache_dir, "encoded-schema-description")
        os.makedirs(os.path.dirname(schema_local_path), exist_ok=True)
        download_s3_file(schema_cache_path, Path(schema_local_path), s3_client)

        return {
            "dt": partition_date.isoformat(),
            "cache": "hit",
            "encoded_path": encoded_local_path,
            "schema_path": schema_local_path,
            "source_paths": source_paths,
        }, False

    def _do_encode(
        self,
        is_test: bool,
        source_paths: list[str] | None = None,
        encoded_data_location: str | None = None,
        schema_description_location: str | None = None,
        stage: str | None = None,
    ) -> dict[str, Any]:
        if "command" not in self.algorithm_definition.get("training", {}):
            logger.info(
                f"Skipping {'test' if is_test else 'train'} encoding for {self.algorithm_name} because no training command exists"
            )
            return {"skipped": "Skipped because there is no training command in the algorithm definition"}
        stage = stage or ("encode-test" if is_test else "encode")
        metadata_dir = self._stage_metadata_dir(stage)
        clean_dir(metadata_dir)
        encoded_data_location = encoded_data_location or (
            self.encoded_test_data_file_path() if is_test else self.encoded_data_file_path()
        )
        schema_description_location = schema_description_location or self.encoded_schema_description_file_path()
        trydelete(encoded_data_location)
        os.makedirs(os.path.dirname(schema_description_location), exist_ok=True)
        cmd = self._base_command("encode", metadata_dir)
        if is_test:
            # If it's test encoding, use ordered so that it's easier to figure out which encoded row
            # corresponds to which source data
            cmd.append("--ordered")
        source_paths = source_paths or (self.test_data_paths() if is_test else self.training_data_paths())
        cmd.extend(["--source", ",".join(source_paths)])
        cmd.extend(["--dest-schema-description", schema_description_location])
        cmd.extend(["--dest", encoded_data_location])
        cmd.extend(self._parameter_arguments())
        logger.info(
            f"Encoding {'test' if is_test else 'train'} data for {self.algorithm_name} to {encoded_data_location}"
        )
        self._stream_output_to_stage_log(stage=stage, cmd=cmd)
        logger.info(
            f"Encoded {'test' if is_test else 'train'} data for {self.algorithm_name} at {encoded_data_location}"
        )
        return read_json(self._stage_metadata_file(stage))

    def _do_encode_source_dest_mappings(
        self,
        mappings: list[dict[str, Any]],
        schema_description_location: str,
        stage: str,
    ) -> dict[str, Any]:
        metadata_dir = self._stage_metadata_dir(stage)
        clean_dir(metadata_dir)
        trydelete(schema_description_location)
        os.makedirs(os.path.dirname(schema_description_location), exist_ok=True)
        mappings_path = os.path.join(metadata_dir, "source-dest-mappings.json")
        Path(mappings_path).write_text(json.dumps(mappings, indent=2, sort_keys=True) + "\n", encoding="utf-8")

        cmd = self._base_command("encode", metadata_dir)
        cmd.extend(["--source-dest-mappings", mappings_path])
        cmd.extend(["--dest-schema-description", schema_description_location])
        cmd.extend(self._parameter_arguments())
        logger.info("Encoding %s training-data partition(s) in one process", len(mappings))
        self._stream_output_to_stage_log(stage=stage, cmd=cmd)
        return read_json(self._stage_metadata_file(stage))

    def _encode_preserving_training_partitions(self) -> dict[str, Any]:
        window = self._generation().inputs["train"]
        source_paths = self.training_data_paths()
        destination = Path(self.encoded_data_file_path())
        trydelete(str(destination))
        # Derive output names from the source layout, independent of local/SageMaker mount names.
        mappings = [
            {
                "sources": [source],
                "dest": str(destination / partition.data_uri[len(window.source_uri) :]),
            }
            for source, partition in zip(source_paths, window.partitions, strict=True)
        ]
        return self._do_encode_source_dest_mappings(
            mappings, self.encoded_schema_description_file_path(), stage="encode"
        )

    def _load_or_create_encode_partition(
        self,
        partition_date: date,
        source_paths: list[str],
    ) -> dict[str, Any]:
        partition_cache_path = self._resolve_encode_partition_cache_path(partition_date)
        local_cache_dir = self._encode_partition_local_cache_dir(partition_date)
        encoded_cache_path = os.path.join(partition_cache_path, "encoded")
        schema_cache_path = os.path.join(partition_cache_path, "encoded-schema-description")
        started_cache_path = os.path.join(partition_cache_path, ENCODE_PARTITION_STARTED_MARKER)
        success_cache_path = os.path.join(partition_cache_path, ENCODE_PARTITION_SUCCESS_MARKER)

        should_publish_partition_cache = True
        publish_blocked_reason = None

        mounted_partition_path = self._mounted_encode_partition_cache_path(partition_date)
        if mounted_partition_path:
            mounted_encoded_path = os.path.join(mounted_partition_path, "encoded")
            mounted_schema_path = os.path.join(mounted_partition_path, "encoded-schema-description")
            mounted_success_path = os.path.join(mounted_partition_path, ENCODE_PARTITION_SUCCESS_MARKER)
            if self._has_encode_partition_success_marker(mounted_success_path):
                if os.path.isdir(mounted_encoded_path) and os.path.isfile(mounted_schema_path):
                    return {
                        "dt": partition_date.isoformat(),
                        "cache": "hit",
                        "encoded_path": mounted_encoded_path,
                        "schema_path": mounted_schema_path,
                        "source_paths": source_paths,
                    }
                logger.info(
                    "Mounted encode partition cache for %s at %s is missing materialized content; "
                    "loading the published S3 partition instead",
                    partition_date,
                    mounted_partition_path,
                )
            else:
                logger.info(
                    "Ignoring mounted encode partition cache for %s at %s; missing success marker",
                    partition_date,
                    mounted_partition_path,
                )

        if partition_cache_path.startswith("s3://"):
            s3_partition, s3_partition_write_blocked = self._load_s3_encode_partition_cache(
                partition_date=partition_date,
                partition_cache_path=partition_cache_path,
                local_cache_dir=local_cache_dir,
                source_paths=source_paths,
            )
            if s3_partition:
                return s3_partition
            if s3_partition_write_blocked:
                should_publish_partition_cache = False
                publish_blocked_reason = "S3 partition cache is incomplete"

        if not partition_cache_path.startswith("s3://"):
            if self._has_encode_partition_success_marker(success_cache_path):
                return {
                    "dt": partition_date.isoformat(),
                    "cache": "hit",
                    "encoded_path": encoded_cache_path,
                    "schema_path": schema_cache_path,
                    "source_paths": source_paths,
                }
            if os.path.isfile(started_cache_path):
                logger.warning(
                    "Encode partition cache for %s at %s is already claimed and incomplete. "
                    "This partition cache will not be overwritten.",
                    partition_date,
                    partition_cache_path,
                )
                should_publish_partition_cache = False
                publish_blocked_reason = "Another writer already claimed the partition cache"
            elif self._local_path_has_content(partition_cache_path):
                logger.warning(
                    "Ignoring incomplete encode partition cache for %s at %s. "
                    "This partition cache will not be overwritten.",
                    partition_date,
                    partition_cache_path,
                )
                should_publish_partition_cache = False
                publish_blocked_reason = "Local partition cache is incomplete"

        if not should_publish_partition_cache and self.run_target == "encode-cache":
            return {
                "dt": partition_date.isoformat(),
                "cache": "blocked",
                "cache_path": partition_cache_path,
                "source_paths": source_paths,
                "reason": publish_blocked_reason or "Partition cache write is blocked",
            }

        work_dir = self._encode_partition_work_dir(partition_date)
        clean_dir(work_dir)
        return {
            "dt": partition_date.isoformat(),
            "cache": "pending",
            "cache_path": partition_cache_path,
            "encoded_cache_path": encoded_cache_path,
            "schema_cache_path": schema_cache_path,
            "success_cache_path": success_cache_path,
            "encoded_path": os.path.join(work_dir, "encoded"),
            "success_marker_path": os.path.join(work_dir, ENCODE_PARTITION_SUCCESS_MARKER),
            "source_paths": source_paths,
            "should_publish": should_publish_partition_cache,
            "publish_blocked_reason": publish_blocked_reason,
        }

    def _encode_pending_partitions(self, partitions: list[dict[str, Any]]) -> None:
        pending = [partition for partition in partitions if partition["cache"] == "pending"]
        if not pending:
            return

        schema_path = os.path.join(self.cache_path(), "partition-work", "encode", "encoded-schema-description")
        mappings = [
            {
                "sources": partition["source_paths"],
                "dest": partition["encoded_path"],
            }
            for partition in pending
        ]
        self._do_encode_source_dest_mappings(
            mappings=mappings,
            schema_description_location=schema_path,
            stage="encode-partitions",
        )
        if not self._local_path_has_content(schema_path):
            raise FileNotFoundError(f"Partition encode did not produce a non-empty schema description: {schema_path}")

        for partition in pending:
            encoded_path = partition["encoded_path"]
            if not self._local_path_has_content(encoded_path):
                raise FileNotFoundError(f"Encode partition did not produce non-empty encoded data: {encoded_path}")

        for partition in pending:
            encoded_path = partition["encoded_path"]
            should_publish = partition["should_publish"]
            if should_publish:
                should_publish = self._claim_encode_partition_cache_write(partition["cache_path"])
                if not should_publish:
                    partition["publish_blocked_reason"] = "Another writer already claimed the partition cache"
                    logger.warning(
                        "Skipping encode partition cache write for %s at %s because another writer already started it",
                        partition["dt"],
                        partition["cache_path"],
                    )

            if should_publish:
                Path(partition["success_marker_path"]).touch()
                store_file(encoded_path, partition["encoded_cache_path"])
                store_file(schema_path, partition["schema_cache_path"])
                store_file(partition["success_marker_path"], partition["success_cache_path"])
            elif self.run_target == "encode-cache":
                partition["cache"] = "blocked"
                partition["reason"] = partition["publish_blocked_reason"] or "Partition cache write is blocked"
                continue

            partition["cache"] = "miss"
            partition["schema_path"] = schema_path

    def _build_encode_partition_view(self, partitions: list[dict[str, Any]]) -> None:
        encoded_output_path = self.encoded_data_file_path()
        schema_output_path = self.encoded_schema_description_file_path()
        trydelete(encoded_output_path)
        os.makedirs(encoded_output_path, exist_ok=True)

        canonical_schema = None
        logger.info("Building encoded dataset view for %s partition(s) under %s", len(partitions), encoded_output_path)
        for partition in partitions:
            schema_path = Path(partition["schema_path"])
            schema = schema_path.read_bytes()
            if canonical_schema is None:
                trydelete(schema_output_path)
                os.makedirs(os.path.dirname(schema_output_path), exist_ok=True)
                copy_or_link(str(schema_path), schema_output_path)
                canonical_schema = schema
            elif schema != canonical_schema:
                raise ValueError(
                    f"Encoded schema mismatch for dt={partition['dt']}. "
                    f"Expected schema matching {schema_output_path}, got {schema_path}"
                )

            encoded_path = Path(partition["encoded_path"])
            if not encoded_path.is_dir():
                raise FileNotFoundError(f"Encode partition directory does not exist: {encoded_path}")
            partition_view_path = Path(encoded_output_path) / f"dt={partition['dt']}"
            copy_or_link(str(encoded_path), str(partition_view_path))

        logger.info("Built encoded dataset view with %s date partition(s)", len(partitions))

    def _encode_with_partition_cache(self) -> dict[str, Any]:
        training_dates = self._encode_partition_dates()
        if not training_dates:
            if self.run_target == "encode-cache" and self.encode_partition_dates is not None:
                return {
                    "partition_cache": True,
                    "partition_cache_hits": 0,
                    "partition_cache_misses": 0,
                    "partition_cache_blocked": 0,
                    "partitions": [],
                    "skipped": "No encode partition dates assigned",
                }
            raise ValueError("Encode partition cache requires at least one training date")

        root_dir = self._daily_data_root("train", self._get_train_data_prefix())
        if not os.path.isdir(root_dir):
            raise ValueError(f"The specified directory for training data does not exist: {os.path.abspath(root_dir)}")

        partitions = []
        for partition_date in training_dates:
            source_paths = to_local_paths(root_dir, [partition_date], fail_if_unavailable=True)
            partitions.append(
                self._load_or_create_encode_partition(
                    partition_date=partition_date,
                    source_paths=source_paths,
                )
            )

        self._encode_pending_partitions(partitions)
        if self.run_target != "encode-cache":
            self._build_encode_partition_view(partitions)
        return {
            "partition_cache": True,
            "partition_cache_hits": sum(1 for partition in partitions if partition["cache"] == "hit"),
            "partition_cache_misses": sum(1 for partition in partitions if partition["cache"] == "miss"),
            "partition_cache_blocked": sum(1 for partition in partitions if partition["cache"] == "blocked"),
            "partitions": [
                {
                    "dt": partition["dt"],
                    "cache": partition["cache"],
                    "source_paths": partition["source_paths"],
                    **({"cache_path": partition["cache_path"]} if "cache_path" in partition else {}),
                    **({"reason": partition["reason"]} if "reason" in partition else {}),
                }
                for partition in partitions
            ],
        }

    def should_train(self) -> bool:
        return "command" in self.algorithm_definition.get("training", {})

    def encode(self) -> dict[str, Any]:
        encode_cache_target = self.run_target == "encode-cache"
        encoded_filename = os.path.basename(self.encoded_data_file_path())
        encoded_schema_description_filename = os.path.basename(self.encoded_schema_description_file_path())
        encoded_cache_path = self._resolve_cache_path(["encode"], encoded_filename)
        encoded_schema_description_cache_path = self._resolve_cache_path(
            ["encode"], encoded_schema_description_filename
        )
        if encode_cache_target or not self._encode_run_cache_enabled() or self._cache_refresh_enabled():
            available_encoded_cache_path = None
            available_encoded_schema_description_cache_path = None
        else:
            available_encoded_cache_path = as_locally_available_content(encoded_cache_path, self.cache_path())
            available_encoded_schema_description_cache_path = as_locally_available_content(
                encoded_schema_description_cache_path, self.cache_path()
            )

        if available_encoded_cache_path and available_encoded_schema_description_cache_path:
            # We have cache for both encoded data and schema description
            logger.info(
                f"Skipping encoding for {self.algorithm_name} because cache was available at {available_encoded_cache_path}"
            )
            copy_or_link(available_encoded_cache_path, self.encoded_data_file_path())
            copy_or_link(available_encoded_schema_description_cache_path, self.encoded_schema_description_file_path())
            return {
                "sources": [available_encoded_cache_path, available_encoded_schema_description_cache_path],
                "skipped": "Because cache was available",
            }

        if self._should_encode_with_partition_cache():
            metadata = self._encode_with_partition_cache()
        elif self.should_train() and self.algorithm_definition.get("preserve_training_data_partitions", False):
            metadata = self._encode_preserving_training_partitions()
        else:
            metadata = self._do_encode(is_test=False)
        if (
            not encode_cache_target
            and encoded_cache_path
            and encoded_schema_description_cache_path
            and "skipped" not in metadata.keys()
        ):
            # Cache was not available, but there is a cache dir specified so we have to store our results there
            # Note that we only do this if we did encode, if we skipped encoding we don't have a result to store
            store_file(self.encoded_data_file_path(), encoded_cache_path)
            store_file(self.encoded_schema_description_file_path(), encoded_schema_description_cache_path)
        return metadata

    def encode_test(self) -> dict:
        return self._do_encode(is_test=True)

    def train(self) -> dict:
        if "command" not in self.algorithm_definition.get("training", {}):
            logger.info(f"Skipping training for {self.algorithm_name} because no training command exists")
            return {"skipped": "Because no training command exists for this algorithm"}
        parameter_cache_path = self._resolve_cache_path(["train"], "predict-parameters.zip")
        available_parameter_cache_path = (
            None
            if self._cache_refresh_enabled()
            else as_locally_available_content(parameter_cache_path, self.cache_path())
        )
        if available_parameter_cache_path:
            # We have cache, no need to train
            logger.info(
                f"Skipping training for {self.algorithm_name} because predict parameter cache is available at {available_parameter_cache_path}"
            )
            return {"skipped": f"Because cache was available in {available_parameter_cache_path}"}
        logger.info(f"Training: {self.algorithm_name}")
        stage = "train"
        metadata_dir = self._stage_metadata_dir(stage)
        clean_dir(metadata_dir)
        parameter_location = self.parameter_file_path()
        if not _uses_legacy_model_parameter_path(self.algorithm_definition):
            trydelete(parameter_location)
        os.makedirs(os.path.dirname(parameter_location), exist_ok=True)
        scratch_dir = os.path.join(self.output_path(), "train_scratch_dir")
        clean_dir(scratch_dir)
        if not os.path.isdir(self.encoded_data_file_path()):
            raise ValueError(
                f"Encoded directory does not exist! Expected directory here: {os.path.abspath(self.encoded_data_file_path())}"
            )
        definition = cast(TrainableAlgorithmDefinition, self.algorithm_definition)
        train_command_template = _TEMPLATES.from_string(definition["training"]["command"])
        project = self._prepare_python_project(stage)
        python_executable = str(project.python) if project else sys.executable

        def training_path(path):
            return os.path.abspath(path) if project else path

        train_command = train_command_template.render(
            algorithm_definition_path=training_path(os.path.join(self.metadata_path(), ALGORITHM_DEFINITION_FILENAME)),
            algorithm_jar_path=training_path(self.algorithm_jar_path()),
            encoded_data_file_path=training_path(self.encoded_data_file_path()),
            encoded_schema_description_file_path=training_path(self.encoded_schema_description_file_path()),
            parameter_output_path=training_path(parameter_location),
            scratch_dir=training_path(scratch_dir),
            python_executable=python_executable,
            python_project_path=str(project.path) if project else None,
            encode_parameter_path=training_path(self.parameter_source_path()),
            training_cutoff_time=self._effective_training_cutoff_time(),
            source_data_paths={name: training_path(path) for name, path in self._source_data_paths().items()},
        )
        # Note: Training uses shell=True to support complex command strings with pipes, redirects, etc.
        # We convert to list form for stream_output which requires list format
        if project:
            self._stream_output_to_stage_log(
                stage=stage,
                cmd=["/bin/bash", "-c", train_command],
                cwd=str(project.path),
                env=project.environment(),
            )
        else:
            self._stream_output_to_stage_log(stage=stage, cmd=["/bin/bash", "-c", train_command])
        logger.info(f"Training completed for {self.algorithm_name}")
        metadata = {"training_command": train_command}
        if project:
            metadata["python_project"] = project.metadata()
        with open(self._stage_metadata_file(stage), "w") as f:
            json.dump(metadata, f)
        return metadata

    def package_predict_parameters(self, *, materialize_parameter_package: bool = False) -> dict:
        original_parameter_cache_path = self.predict_parameter_cache_original_path()
        available_parameter_cache_path = self.available_predict_parameter_cache_path()
        if available_parameter_cache_path:
            logger.info(
                "Using cached predict parameters for %s at %s",
                self.algorithm_name,
                available_parameter_cache_path,
            )
            metadata = self._prepare_parameter_source_from_archive(
                is_encode=False,
                parameter_archive_path=available_parameter_cache_path,
            )
            if materialize_parameter_package:
                metadata["package"] = self.materialize_predict_parameter_package()
            return metadata

        materialize_for_cache = original_parameter_cache_path is not None
        should_materialize_package = materialize_parameter_package or materialize_for_cache
        metadata = self._prepare_parameter_source(
            is_encode=False,
            package_path=self.predict_parameter_file_path() if should_materialize_package else None,
        )
        if should_materialize_package:
            self.materialize_predict_parameter_package()
        if materialize_for_cache:
            logger.info(f"Caching predict parameters at {original_parameter_cache_path} for {self.algorithm_name}")
            store_file(self.predict_parameter_file_path(), original_parameter_cache_path)
        return metadata

    def _should_predict(self, evaluate: bool, target: str | None = None) -> bool:
        """Determine if prediction should run for the effective run target."""
        execution_target = self._resolve_run_target(evaluate=evaluate, target=target)
        if execution_target == "parameters":
            return False

        predict_enabled = _recursive_get(
            self.algorithm_definition, ["hotvect_execution_parameters", "predict", "enabled"], None
        )
        evaluate_enabled = _recursive_get(
            self.algorithm_definition, ["hotvect_execution_parameters", "evaluate", "enabled"], None
        )

        if execution_target == "predict":
            if predict_enabled is not None:
                return bool(predict_enabled)
            return True

        # Evaluate target still implies prediction when evaluation is enabled.
        if evaluate_enabled is True:
            return True
        if predict_enabled is not None:
            return predict_enabled
        return evaluate

    def predict(self, evaluate, target: str | None = None) -> dict:
        execution_target = self._resolve_run_target(evaluate=evaluate, target=target)
        if execution_target == "predict":
            source_paths = self.prediction_data_paths()
            score_location = self.prediction_result_staging_path()
            output_uri = self.prediction_output_uri()
        else:
            source_paths = self.test_data_paths()
            score_location = self.test_result_file_path()
            output_uri = None

        if not self._should_predict(evaluate, target=execution_target):
            logger.info(f"Prediction is disabled for {self.algorithm_name}")
            return {"skipped": "Because prediction is disabled"}

        logger.info(f"Generating predictions: {self.algorithm_name}")
        stage = "predict"
        metadata_dir = self._stage_metadata_dir(stage)
        clean_dir(metadata_dir)
        trydelete(score_location)
        cmd = self._base_command("predict", metadata_dir)
        cmd.extend(["--source", ",".join(source_paths)])
        cmd.extend(["--dest", score_location])
        cmd.extend(self._parameter_arguments())
        self._stream_output_to_stage_log(stage=stage, cmd=cmd)
        if output_uri:
            if not (
                not output_uri.startswith("s3://") and os.path.abspath(output_uri) == os.path.abspath(score_location)
            ):
                if output_uri.startswith("s3://"):
                    assert_s3_directory_uri_empty(output_uri)
                store_file(score_location, output_uri)
        logger.info(f"Generated predictions for {self.algorithm_name}")
        metadata = read_json(self._stage_metadata_file(stage))
        metadata["prediction_input_kind"] = "prediction_spec" if execution_target == "predict" else "test_data_spec"
        metadata["prediction_source_paths"] = source_paths
        metadata["prediction_local_output_path"] = score_location
        if output_uri:
            metadata["prediction_output_uri"] = output_uri
        with open(self._stage_metadata_file(stage), "w") as f:
            json.dump(metadata, f)
        return metadata

    def _should_evaluate(self, evaluate: bool) -> bool:
        """Determine if evaluation should run."""
        evaluate_enabled = _recursive_get(
            self.algorithm_definition, ["hotvect_execution_parameters", "evaluate", "enabled"], evaluate
        )
        return evaluate_enabled

    def algorithm_definition_provider(self) -> AlgorithmDefinitionProvider:
        jars = [self.algorithm_jar_path(), *(self.algorithm_pipeline_context.additional_jar_files or [])]
        return select_algorithm_definition_provider(self.algorithm_name, jars)

    def _prepare_python_project(self, stage: str):
        from functools import partial

        from hotvect.python_project import prepare_external_python_project, prepare_python_project

        cache = Path(self.algorithm_pipeline_context.output_base_path) / ".python-projects"
        run = partial(self._stream_output_to_stage_log, stage=stage)
        if stage == "train" and "project" in self.algorithm_definition.get("training", {}):
            source = self.algorithm_definition["training"]["project"]
            bindings = self.algorithm_pipeline_context.python_project_sources
            return prepare_external_python_project(source if bindings is None else bindings[source], cache, run)

        return prepare_python_project(self.algorithm_definition_provider().path, cache, run)

    def _evaluate_declared_metrics(self, prediction_path: str) -> dict:
        from functools import partial

        from hotvect.evaluation.execution import evaluate_predictions

        return evaluate_predictions(
            prediction_path,
            config=self.algorithm_definition["evaluation"],
            metadata_dir=Path(self._stage_metadata_dir("evaluate")).resolve(),
            cache=Path(self.algorithm_pipeline_context.output_base_path) / ".python-projects",
            prepare_algorithm_project=partial(self._prepare_python_project, "evaluate"),
            run=partial(self._stream_output_to_stage_log, stage="evaluate"),
            project_sources=self.algorithm_pipeline_context.python_project_sources,
        )

    def _score_with_generated_outcomes(self, selection: OutcomeEvaluation, prediction: str) -> tuple[str, dict]:
        from hotvect.offline.parameter_history import prepare_source

        # The pipeline cleans its normal output directory at the start of each run.
        parent = selection.output_directory or (
            self.algorithm_pipeline_context.output_base_path
            / "outcome-evaluation"
            / self.hyperparameter_slug()
            / self.parameter_version
        )
        parent.mkdir(parents=True, exist_ok=True)
        run = Path(tempfile.mkdtemp(dir=parent.resolve(), prefix="run-"))
        source = prepare_source(selection.generator, destination=run / "generator-composition.json")
        generation = OfflineTaskSpec(
            task="generate-outcome",
            metadata_path=run / "generation",
            algorithm_source=source,
            source_path=json.dumps(self.test_data_paths()),
            predictions_path=Path(prediction),
            outcomes_path=run / f"outcomes.{selection.format}",
        )
        prediction_jar = self.algorithm_definition_provider().path
        factory_entry = selection.reward_function.replace(".", "/") + ".class"
        with zipfile.ZipFile(prediction_jar) as jar:
            reward_jar = prediction_jar if factory_entry in jar.namelist() else None
        scoring = OfflineTaskSpec(
            task="apply-reward",
            metadata_path=run / "scoring",
            algorithm_source=source,
            predictions_path=generation.predictions_path,
            outcomes_path=generation.outcomes_path,
            dest_path=run / "predictions",
            reward_function=selection.reward_function,
            reward_jar=reward_jar,
        )
        jvm_args = normalize_runtime_jvm_args(self.algorithm_pipeline_context.jvm_options)
        java = ["java", *jvm_args, "-cp", str(hotvect.hotvectjar.HOTVECT_JAR_PATH)]
        for task in (generation, scoring):
            self._stream_output_to_stage_log(stage="evaluate", cmd=[*java, *build_offline_task_main_args(task)])
        return str(scoring.dest_path), read_json(str(scoring.metadata_path / "metadata.json"))

    def evaluate(self, evaluate: bool) -> dict:
        # Check if prediction will run (evaluation requires prediction)
        if not self._should_predict(evaluate):
            logger.info(f"Evaluation won't run because prediction is disabled for {self.algorithm_name}")
            return {"skipped": "Because prediction is disabled"}

        if not self._should_evaluate(evaluate):
            logger.info(f"Evaluation is disabled for {self.algorithm_name}")
            return {"skipped": "Because evaluation is disabled"}
        stage = "evaluate"
        metadata_dir = self._stage_metadata_dir(stage)
        clean_dir(metadata_dir)
        logger.info(
            f"Evaluating {self.algorithm_name} with {self.evaluation_function.__name__} using {self.test_result_file_path()}"
        )
        prediction = self.test_result_file_path()
        selection = self.algorithm_pipeline_context.outcome_evaluation
        provenance = None
        if selection is not None:
            prediction, provenance = self._score_with_generated_outcomes(selection, prediction)
        meta_data = self.evaluation_function(prediction, **self._evaluation_arguments)
        if provenance is not None:
            meta_data.setdefault("evaluation_policy", {})["outcome_generation"] = {
                "generator": provenance["generator"],
                "reward_function": provenance["reward_function"],
            }
            meta_data["outcome_artifacts"] = {"outcomes": provenance["outcomes"], "predictions": prediction}
        logger.info(
            f"Evaluated {self.algorithm_name} with {self.evaluation_function.__name__}, results at {self._stage_metadata_file(stage)}"
        )
        with open(self._stage_metadata_file(stage), "w") as f:
            json.dump(meta_data, f)
        return meta_data

    def performance_test(self, evaluate: bool) -> dict:
        if not _recursive_get(
            self.algorithm_definition, ["hotvect_execution_parameters", "performance-test", "enabled"], evaluate
        ):
            logger.info(f"Performance test is disabled for {self.algorithm_name}")
            return {"skipped": "Because performance test is disabled"}
        stage = "performance-test"
        metadata_dir = self._stage_metadata_dir(stage)
        clean_dir(metadata_dir)
        samples = _recursive_get(
            self.algorithm_definition, ["hotvect_execution_parameters", "performance-test", "samples"]
        )
        sample_pool_size = _recursive_get(
            self.algorithm_definition, ["hotvect_execution_parameters", "performance-test", "sample_pool_size"]
        )
        target_rps = _recursive_get(
            self.algorithm_definition, ["hotvect_execution_parameters", "performance-test", "target_rps"]
        )
        target_throughput_fraction = _recursive_get(
            self.algorithm_definition,
            ["hotvect_execution_parameters", "performance-test", "target_throughput_fraction"],
        )
        workload_mode = _recursive_get(
            self.algorithm_definition,
            ["hotvect_execution_parameters", "performance-test", "workload_mode"],
        )
        available_number_of_cores = psutil.cpu_count(logical=False)
        if available_number_of_cores is None:
            available_number_of_cores = psutil.cpu_count(logical=True) or 1
        if available_number_of_cores >= 4:
            appropriate_thread_num_for_performance_test = 2
        else:
            appropriate_thread_num_for_performance_test = 1
        logger.info(
            f"Performance testing {self.algorithm_name} with {appropriate_thread_num_for_performance_test} threads"
        )
        cmd = self._base_command(
            "performance-test", metadata_dir, max_threads=appropriate_thread_num_for_performance_test
        )
        cmd.extend(["--source", ",".join(self.test_data_paths())])
        cmd.extend(self._parameter_arguments())
        if samples is not None:
            cmd.extend(["--samples", str(int(samples))])
        if sample_pool_size is not None:
            cmd.extend(["--sample-pool-size", str(int(sample_pool_size))])
        if target_rps is not None:
            cmd.extend(["--target-rps", str(float(target_rps))])
        if target_throughput_fraction is not None:
            cmd.extend(["--target-throughput-fraction", str(float(target_throughput_fraction))])
        if workload_mode is not None:
            cmd.extend(["--workload-mode", str(workload_mode)])
        execution_command = list(cmd)
        self._stream_output_to_stage_log(stage=stage, cmd=cmd)
        logger.info(f"Performance tested {self.algorithm_name}")
        ret = read_json(self._stage_metadata_file(stage))
        if isinstance(ret, dict):
            ret.setdefault("max_threads", appropriate_thread_num_for_performance_test)
            ret.setdefault("execution_command", execution_command)
        if samples is not None and isinstance(ret, dict):
            ret.setdefault("requested_samples", int(samples))
        if sample_pool_size is not None and isinstance(ret, dict):
            ret.setdefault("requested_sample_pool_size", int(sample_pool_size))
        if target_rps is not None and isinstance(ret, dict):
            ret.setdefault("requested_target_rps", float(target_rps))
        if target_throughput_fraction is not None and isinstance(ret, dict):
            ret.setdefault("requested_target_throughput_fraction", float(target_throughput_fraction))
        if workload_mode is not None and isinstance(ret, dict):
            ret.setdefault("requested_workload_mode", str(workload_mode))
        return ret

    def clean_output(self) -> None:
        # TODO decide what to do here
        trydelete(self.encoded_data_file_path())
        # trydelete(self.parameter_file_path())
        trydelete(self.test_result_file_path())
        trydelete(self.prediction_result_staging_path())
        # trydelete(self.output_path())

    def audit(self) -> dict[str, Any]:
        if not self._should_predict(False):
            return {"skipped": "Because prediction is disabled"}
        if "command" not in self.algorithm_definition.get("training", {}):
            return {"skipped": "Because you cannot audit algorithms that do not encode (train)"}
        stage = "audit"
        metadata_dir = self._stage_metadata_dir(stage)
        clean_dir(metadata_dir)
        audit_data_location = self.audit_data_file_path()
        trydelete(audit_data_location)
        cmd = self._base_command("audit", metadata_dir)
        cmd.extend(self._parameter_arguments())
        cmd.extend(["--source", ",".join(self.test_data_paths())])
        cmd.extend(["--dest", audit_data_location])
        self._stream_output_to_stage_log(stage=stage, cmd=cmd)
        return read_json(self._stage_metadata_file(stage))

    def predict_parameter_cache_original_path(self) -> str:
        parameter_cache_path = _recursive_get(
            self.algorithm_definition, ["hotvect_execution_parameters"] + ["with_parameter"]
        )
        if not parameter_cache_path:
            parameter_cache_path = self._resolve_cache_path(["train"], "predict-parameters.zip")
        return parameter_cache_path

    def available_predict_parameter_cache_path(self) -> str | None:
        if self.available_parameter_cache_path:
            return self.available_parameter_cache_path
        parameter_cache_path = _recursive_get(
            self.algorithm_definition, ["hotvect_execution_parameters"] + ["with_parameter"]
        )
        if parameter_cache_path:
            # If "with_parameter" is used, the cache path must be already available
            available_parameter_cache_path = as_locally_available_content(parameter_cache_path, self.cache_path())
            if not available_parameter_cache_path:
                raise ValueError(
                    f'"with_parameter" option was used, but the specified parameter {parameter_cache_path} was not available'
                )
        else:
            parameter_cache_path = self._resolve_cache_path(["train"], "predict-parameters.zip")
            if self._cache_refresh_enabled():
                available_parameter_cache_path = None
            else:
                available_parameter_cache_path = as_locally_available_content(parameter_cache_path, self.cache_path())
        self.available_parameter_cache_path = available_parameter_cache_path
        return available_parameter_cache_path


def _get_jvm_args(
    algorithm_definition: Mapping[str, Any], task_name: str, jvm_args: list[str] | None
) -> list[str] | None:
    execution_parameters = algorithm_definition.get("hotvect_execution_parameters", {})

    # See if there is a task specific override
    task_specific_jvm_args = None
    if isinstance(execution_parameters, dict):
        task_parameters = execution_parameters.get(task_name)
        if isinstance(task_parameters, dict) and task_parameters.get("jvm_args", None):
            task_specific_jvm_args = task_parameters["jvm_args"]

    # Try to get the value without the task name
    global_jvm_args = execution_parameters.get("jvm_args", None) if isinstance(execution_parameters, dict) else None
    # Store the JVM arguments in a list
    jvm_args_list = [task_specific_jvm_args, global_jvm_args, jvm_args]
    # Iterate over the list and return the first non-falsy value
    for arg_set in jvm_args_list:
        if arg_set:
            for arg in arg_set:
                if "-cp" in arg or "-classpath" in arg:
                    raise ValueError("You cannot modify the classpath through override")
            return arg_set


def _recursive_get(dx: Mapping[str, Any], keys: list[str], default: Any = None):
    def get_with_default(d, key):
        return d.get(key, default) if isinstance(d, dict) else default

    try:
        return reduce(get_with_default, keys, dx)
    except TypeError:
        return default
