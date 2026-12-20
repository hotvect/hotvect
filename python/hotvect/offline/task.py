from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DirectAlgorithmSource:
    algorithm_jar_path: Path
    algorithm_definition_arg: str
    parameter_path: Path | None = None
    domain_model_jars: tuple[Path, ...] = ()


@dataclass(frozen=True)
class FixedCompositionSource:
    composition_path: Path
    domain_model_jars: tuple[Path, ...] = ()
    root: DirectAlgorithmSource | None = None
    parameter_store: str | None = None


@dataclass(frozen=True)
class OutcomeEvaluation:
    generator: FixedCompositionSource
    reward_function: str
    format: str = "parquet"
    output_directory: Path | None = None

    def __post_init__(self):
        if self.format not in {"parquet", "tfrecord"} or not self.reward_function.strip():
            raise ValueError("Outcome evaluation requires a reward factory and parquet or tfrecord format")


@dataclass(frozen=True)
class EmsSnapshotSource:
    root_slot: str
    state_path: Path
    assignment_key_json_pointer: str
    domain_model_jars: tuple[Path, ...] = ()
    root: DirectAlgorithmSource | None = None


@dataclass(frozen=True)
class EmsHistorySource:
    root_slot: str
    history_path: Path
    request_time_json_pointer: str
    domain_model_jars: tuple[Path, ...] = ()
    debug_data_json_pointer: str = ""
    assignment_key_json_pointer: str | None = None
    root: DirectAlgorithmSource | None = None
    composition_path: Path | None = None
    parameter_store: str | None = None


OfflineAlgorithmSource = DirectAlgorithmSource | FixedCompositionSource | EmsSnapshotSource | EmsHistorySource


def build_offline_algorithm_source_args(source: OfflineAlgorithmSource) -> list[str]:
    """Serialize the common source selection used by one-shot tasks and pipelines."""
    if isinstance(source, FixedCompositionSource):
        args = ["--composition", str(source.composition_path)]
    elif isinstance(source, EmsSnapshotSource):
        args = [
            "--ems-slot",
            source.root_slot,
            "--ems-state",
            str(source.state_path),
            "--assignment-key-json-pointer",
            source.assignment_key_json_pointer,
        ]
    elif isinstance(source, EmsHistorySource):
        args = [
            "--ems-slot",
            source.root_slot,
            "--ems-history",
            str(source.history_path),
            "--request-time-json-pointer",
            source.request_time_json_pointer,
            "--debug-data-json-pointer",
            source.debug_data_json_pointer,
        ]
        if source.assignment_key_json_pointer is not None:
            args.extend(["--assignment-key-json-pointer", source.assignment_key_json_pointer])
    else:
        args = [
            "--algorithm-jar",
            str(source.algorithm_jar_path),
            "--algorithm-definition",
            source.algorithm_definition_arg,
        ]
    for jar in source.domain_model_jars:
        args.extend(["--domain-model-jar", str(jar)])
    if isinstance(source, (FixedCompositionSource, EmsSnapshotSource, EmsHistorySource)) and source.root is not None:
        args.extend(build_offline_algorithm_source_args(source.root))
        if source.root.parameter_path is not None:
            args.extend(["--parameters", str(source.root.parameter_path)])
    return args


@dataclass(frozen=True)
class OfflineTaskSpec:
    task: str
    metadata_path: Path
    algorithm_source: OfflineAlgorithmSource
    generation_request_path: Path | None = None
    source_path: Path | str | None = None
    dest_path: Path | None = None
    source_dest_mappings_path: Path | None = None
    dest_schema_description_path: Path | None = None
    samples: int | None = None
    sample_pool_size: int | None = None
    max_threads: int | None = None
    ordered: bool = False
    unordered: bool = False
    require_unordered_output: bool = False
    writer_num_shards: int | None = None
    include_feature_store_responses: bool = False
    target_rps: float | None = None
    target_throughput_fraction: float | None = None
    workload_mode: str | None = None
    log_features: bool = False
    predictions_path: Path | None = None
    outcomes_path: Path | None = None
    reward_function: str | None = None
    reward_jar: Path | None = None


_OUTCOME_TASKS = {"generate-outcome", "apply-reward"}
_TASKS_WITH_DEST = {"apply-reward", "encode", "predict", "audit", "generate-state"}
_TASKS_WITH_SOURCE = {"generate-outcome", "encode", "predict", "audit", "performance-test", "generate-state"}
_TASKS_WITH_PARAMETERS = {"generate-outcome", "encode", "predict", "audit", "performance-test"}
_TASKS_WITH_SAMPLES = {"encode", "predict", "audit", "performance-test"}
_TASKS_WITH_MAX_THREADS = {"encode", "predict", "audit", "performance-test"}
_TASKS_WITH_COMPOSED_RUNTIME = {"predict", "performance-test"}
_TASKS_WITH_FIXED_COMPOSITION = _TASKS_WITH_COMPOSED_RUNTIME | {"encode", "audit"} | _OUTCOME_TASKS


def validate_offline_task_inputs(
    *,
    task: str,
    source_path: Path | None,
    dest_path: Path | None,
    source_dest_mappings_path: Path | None,
) -> None:
    if source_dest_mappings_path is not None and task != "encode":
        raise ValueError("--source-dest-mappings is only supported for encode")
    if source_dest_mappings_path is not None and (source_path is not None or dest_path is not None):
        raise ValueError("--source-dest-mappings cannot be combined with --source-path or --dest-path")


def resolve_composed_algorithm_source(
    *,
    composition_path: Path | None,
    ems_slot: str | None,
    ems_state_path: Path | None,
    assignment_key_json_pointer: str | None,
    domain_model_jars: tuple[Path, ...],
    ems_history_path: Path | None = None,
    request_time_json_pointer: str | None = None,
    debug_data_json_pointer: str = "",
    parameter_store: str | None = None,
) -> FixedCompositionSource | EmsSnapshotSource | EmsHistorySource | None:
    if ems_history_path is not None:
        if not ems_slot or request_time_json_pointer is None:
            raise ValueError("--ems-history requires --ems-slot and --request-time-json-pointer")
        if ems_state_path is not None:
            raise ValueError("--ems-history cannot be combined with --ems-state")
        return EmsHistorySource(
            ems_slot,
            ems_history_path,
            request_time_json_pointer,
            domain_model_jars,
            debug_data_json_pointer,
            assignment_key_json_pointer,
            composition_path=composition_path,
            parameter_store=parameter_store,
        )

    if composition_path is not None:
        if ems_slot is not None:
            raise ValueError("--composition and --ems-slot are mutually exclusive")
        if ems_state_path is not None or assignment_key_json_pointer is not None:
            raise ValueError("--composition cannot be combined with EMS composition options")
        return FixedCompositionSource(composition_path, domain_model_jars, parameter_store=parameter_store)

    if ems_slot is not None:
        if ems_state_path is None:
            raise ValueError("--ems-state is required with --ems-slot")
        if assignment_key_json_pointer is None:
            raise ValueError("--assignment-key-json-pointer is required with --ems-slot")
        if not assignment_key_json_pointer.startswith("/"):
            raise ValueError("--assignment-key-json-pointer must be an RFC 6901 JSON Pointer")
        return EmsSnapshotSource(
            ems_slot,
            ems_state_path,
            assignment_key_json_pointer,
            domain_model_jars,
        )

    if ems_state_path is not None or assignment_key_json_pointer is not None:
        raise ValueError("--ems-state and --assignment-key-json-pointer require a composed source")
    return None


def resolve_offline_algorithm_source(
    *,
    task: str,
    algorithm_jar_path: Path | None,
    algorithm_definition_arg: str | None,
    parameter_path: Path | None,
    composition_path: Path | None,
    ems_slot: str | None,
    ems_state_path: Path | None,
    assignment_key_json_pointer: str | None,
    domain_model_jars: tuple[Path, ...],
    algorithm_override_used: bool = False,
    ems_history_path: Path | None = None,
    request_time_json_pointer: str | None = None,
    debug_data_json_pointer: str = "",
    parameter_store: str | None = None,
) -> OfflineAlgorithmSource:
    if parameter_store is not None and composition_path is None:
        raise ValueError("--parameter-store requires --composition to identify the offline algorithm artifacts")
    if ems_history_path is not None:
        if task not in _TASKS_WITH_COMPOSED_RUNTIME:
            raise ValueError("--ems-history supports predict and candidate performance-test")
        if task == "performance-test" and assignment_key_json_pointer is None:
            raise ValueError("EMS performance-test requires --assignment-key-json-pointer")
        source = resolve_composed_algorithm_source(
            composition_path=composition_path,
            ems_slot=ems_slot,
            ems_state_path=ems_state_path,
            assignment_key_json_pointer=assignment_key_json_pointer,
            domain_model_jars=domain_model_jars,
            ems_history_path=ems_history_path,
            request_time_json_pointer=request_time_json_pointer,
            debug_data_json_pointer=debug_data_json_pointer,
            parameter_store=parameter_store,
        )
        if algorithm_jar_path is not None or algorithm_definition_arg is not None:
            if algorithm_jar_path is None or algorithm_definition_arg is None:
                raise ValueError("A candidate requires --algorithm-jar and --algorithm-name")
            from dataclasses import replace

            return replace(
                source, root=DirectAlgorithmSource(algorithm_jar_path, algorithm_definition_arg, parameter_path)
            )
        if task == "performance-test":
            raise ValueError("--ems-history performance-test requires an explicit candidate algorithm")
        if composition_path is not None:
            raise ValueError("Dependency overrides with --ems-history require an explicit candidate algorithm")
        if parameter_path is not None or algorithm_override_used:
            raise ValueError("Candidate parameters and overrides require --algorithm-jar and --algorithm-name")
        return source
    composed = resolve_composed_algorithm_source(
        composition_path=composition_path,
        ems_slot=ems_slot,
        ems_state_path=ems_state_path,
        assignment_key_json_pointer=assignment_key_json_pointer,
        domain_model_jars=domain_model_jars,
        parameter_store=parameter_store,
    )
    if composed is not None:
        fixed = isinstance(composed, FixedCompositionSource)
        option = "--composition" if fixed else "--ems-slot"
        if task not in (_TASKS_WITH_FIXED_COMPOSITION if fixed else _TASKS_WITH_COMPOSED_RUNTIME):
            label = "Fixed composition" if fixed else "EMS composition"
            tasks = "predict, performance-test, encode and audit" if fixed else "predict and performance-test"
            raise ValueError(f"{label} is supported only for {tasks}")
        if algorithm_jar_path is not None or algorithm_definition_arg is not None or algorithm_override_used:
            raise ValueError(
                f"{option} cannot be combined with --algorithm-jar, --algorithm-name, or --algorithm-override"
            )
        if parameter_path is not None:
            reason = (
                "it selects parameters in its composition document"
                if fixed
                else "EMS composition obtains parameters from EMS"
            )
            raise ValueError(f"{option} cannot be combined with --parameter-path; {reason}")
        return composed

    if algorithm_jar_path is None:
        raise ValueError("--algorithm-jar is required")
    if algorithm_definition_arg is None:
        raise ValueError("--algorithm-name is required")
    if domain_model_jars and task not in _TASKS_WITH_FIXED_COMPOSITION:
        raise ValueError("--domain-model-jar is supported only for predict and performance-test or encode and audit")
    return DirectAlgorithmSource(
        algorithm_jar_path,
        algorithm_definition_arg,
        parameter_path,
        domain_model_jars,
    )


def build_offline_task_main_args(spec: OfflineTaskSpec) -> list[str]:
    validate_offline_task_inputs(
        task=spec.task,
        source_path=spec.source_path,
        dest_path=spec.dest_path,
        source_dest_mappings_path=spec.source_dest_mappings_path,
    )
    mappings_mode = spec.task == "encode" and spec.source_dest_mappings_path is not None

    if isinstance(spec.algorithm_source, FixedCompositionSource):
        if spec.task not in _TASKS_WITH_FIXED_COMPOSITION:
            raise ValueError("Fixed composition is supported only for predict, performance-test, encode and audit")
    if isinstance(spec.algorithm_source, EmsSnapshotSource):
        if spec.task not in _TASKS_WITH_COMPOSED_RUNTIME:
            raise ValueError("Composed algorithm sources are supported only for predict and performance-test")
    if isinstance(spec.algorithm_source, EmsHistorySource):
        if spec.task != "predict" and not (spec.task == "performance-test" and spec.algorithm_source.root is not None):
            raise ValueError("EMS history supports predict and candidate performance-test")
        if spec.task == "performance-test" and spec.algorithm_source.assignment_key_json_pointer is None:
            raise ValueError("EMS performance-test requires --assignment-key-json-pointer")
    if (
        isinstance(spec.algorithm_source, DirectAlgorithmSource)
        and spec.algorithm_source.domain_model_jars
        and spec.task not in _TASKS_WITH_FIXED_COMPOSITION
    ):
        raise ValueError("--domain-model-jar is supported only for predict and performance-test or encode and audit")

    args = [
        "com.hotvect.offlineutils.commandline.Main",
        spec.task,
        *build_offline_algorithm_source_args(spec.algorithm_source),
    ]
    args.extend(["--metadata-path", str(spec.metadata_path)])

    if spec.task in _OUTCOME_TASKS:
        if not spec.predictions_path or not spec.outcomes_path:
            raise ValueError(f"{spec.task} requires predictions_path and outcomes_path")
        args.extend(["--predictions", str(spec.predictions_path), "--outcomes", str(spec.outcomes_path)])
        if spec.task == "generate-outcome":
            if spec.source_path is None:
                raise ValueError("generate-outcome requires the original test source_path")
            if spec.reward_function is not None or spec.reward_jar is not None or spec.dest_path is not None:
                raise ValueError("Reward selection and the scored destination belong to apply-reward")
        else:
            if not spec.reward_function or spec.source_path is not None:
                raise ValueError("apply-reward requires a reward_function and reads saved outcomes")
            args.extend(["--reward-function", spec.reward_function])
            if spec.reward_jar is not None:
                args.extend(["--reward-jar", str(spec.reward_jar)])

    if spec.task in {"generate-snapshot", "generate-patch"}:
        if spec.generation_request_path is None:
            raise ValueError(f"{spec.task} requires generation_request_path")
        if spec.source_path is not None or spec.dest_path is not None:
            raise ValueError(f"{spec.task} source and destination belong in its generation request")
        args.extend(["--request", str(spec.generation_request_path)])
    elif spec.generation_request_path is not None:
        raise ValueError("generation_request_path is only supported for generate-snapshot or generate-patch")

    if spec.task in _TASKS_WITH_DEST and not mappings_mode:
        if spec.dest_path is None:
            raise ValueError(f"Task {spec.task} requires dest_path")
        args.extend(["--dest", str(spec.dest_path)])

    if spec.max_threads is not None and spec.max_threads > 0 and spec.task in _TASKS_WITH_MAX_THREADS:
        args.extend(["--max-threads", str(spec.max_threads)])

    if spec.source_path is not None and spec.task in _TASKS_WITH_SOURCE:
        args.extend(["--source", str(spec.source_path)])

    if mappings_mode:
        args.extend(["--source-dest-mappings", str(spec.source_dest_mappings_path)])

    if spec.ordered:
        args.append("--ordered")

    if spec.unordered:
        args.append("--unordered")

    if spec.require_unordered_output:
        args.append("--require-unordered-output")

    if spec.writer_num_shards is not None and spec.task in {"encode", "predict", "audit"}:
        args.extend(["--writer-num-shards", str(spec.writer_num_shards)])

    if spec.task == "encode":
        if spec.dest_schema_description_path is None:
            raise ValueError("Task encode requires dest_schema_description_path")
        args.extend(["--dest-schema-description", str(spec.dest_schema_description_path)])

    if (
        isinstance(spec.algorithm_source, DirectAlgorithmSource)
        and spec.algorithm_source.parameter_path is not None
        and spec.task in _TASKS_WITH_PARAMETERS
    ):
        args.extend(["--parameters", str(spec.algorithm_source.parameter_path)])

    if spec.samples is not None and spec.task in _TASKS_WITH_SAMPLES:
        args.extend(["--samples", str(spec.samples)])

    if spec.sample_pool_size is not None and spec.task == "performance-test":
        args.extend(["--sample-pool-size", str(spec.sample_pool_size)])

    if spec.task == "performance-test" and spec.target_rps is not None:
        args.extend(["--target-rps", str(spec.target_rps)])

    if spec.task == "performance-test" and spec.target_throughput_fraction is not None:
        args.extend(["--target-throughput-fraction", str(spec.target_throughput_fraction)])

    if spec.task == "performance-test" and spec.workload_mode is not None:
        args.extend(["--workload-mode", str(spec.workload_mode)])

    if spec.task == "predict" and spec.log_features:
        args.append("--log-features")

    if spec.task in {"predict", "audit"} and spec.include_feature_store_responses:
        args.append("--include-feature-store-responses")

    return args
