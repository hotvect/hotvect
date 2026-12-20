"""Offline JVM tasks and evaluation commands."""

import argparse
import json
import logging
import sys
from dataclasses import replace
from pathlib import Path

from hotvect.algorithm_definition_overrides import serialize_effective_algorithm_definition
from hotvect.cli import common, sagemaker
from hotvect.cli.common import BaseCommand
from hotvect.jvm_args import normalize_runtime_jvm_args
from hotvect.offline.task import (
    DirectAlgorithmSource,
    EmsHistorySource,
    EmsSnapshotSource,
    FixedCompositionSource,
    OfflineAlgorithmSource,
    OfflineTaskSpec,
    build_offline_task_main_args,
    resolve_offline_algorithm_source,
    validate_offline_task_inputs,
)
from hotvect.sagemaker.contracts import resolve_evaluate_source_path

logger = logging.getLogger(__name__)


class JavaCommand(BaseCommand):
    """Base class for commands that execute Java with hotvect JAR."""

    def supports_passthrough_args(self) -> bool:
        return True

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add common Java command arguments."""
        parser.add_argument("--algorithm-jar", help="Path to the JAR file containing the algorithm implementation")
        parser.add_argument(
            "--algorithm-name", type=common._parse_algorithm_name, help="Name of the algorithm to execute"
        )
        parser.add_argument(
            "--algorithm-override",
            help=(
                f"{common._ALGORITHM_OVERRIDE_HELP} "
                "When set, hv loads the base algorithm definition from the JAR, merges overrides, "
                "writes a complete effective definition to --metadata-path/effective_algorithm_definition.json, and passes that "
                "JSON file to Java."
            ),
        )
        parser.add_argument(
            "--metadata-path",
            help="Directory where metadata.json and log files will be written (optional, auto-generated if not specified)",
        )

        if self.get_name() in {"generate-snapshot", "generate-patch"}:
            self.add_command_arguments(parser)
            return

        if self.get_name() in {"generate-outcome", "apply-reward"}:
            self.add_command_arguments(parser)
            return

        # Add source-path with default settings, subclasses can override
        source_required, source_help = self.get_source_path_config()
        parser.add_argument(
            "--source-path",
            required=False,
            help=source_help + (" (required for local execution)" if source_required else ""),
        )

        parser.add_argument(
            "--dest-path",
            help="Path where the operation results will be saved (optional, auto-generated if not specified)",
        )
        if self.get_name() == "generate-state":
            self.add_command_arguments(parser)
            return
        parser.add_argument(
            "--parameter-path",
            help=(
                "Path to the parameter source directory or ZIP package (optional for encode, predict, and "
                "performance-test; required for direct-source audit on SageMaker)"
            ),
        )
        parser.add_argument(
            "--dest-schema-path",
            help="Path where the feature schema description will be saved (optional, used in encoding operations)",
        )
        parser.add_argument(
            "--samples",
            type=int,
            help="Number of samples to process, useful for testing with smaller datasets (optional)",
        )
        parser.add_argument(
            "--max-threads",
            type=int,
            default=None,
            help=(
                "Max worker threads for Hotvect Java execution. "
                "For performance-test, if omitted hv defaults to 2 threads on machines with >=4 physical cores "
                "(else 1); pass an explicit value to override, or 0 to let the JAR decide. (optional)"
            ),
        )
        sagemaker.add_sagemaker_args(
            parser,
            job_prefix_required_with_config=False,
            training_image_help="Training image URI (AlgorithmSpecification.TrainingImage)",
            include_source_s3_uri=True,
            include_parameter_s3_uri=True,
            include_parallel_args=True,
        )
        parser.add_argument(
            "--parameter-store",
            help="file:// directory or s3:// prefix supplying feature history for a composition (default: Hotvect config)",
        )
        # Add command-specific arguments
        self.add_command_arguments(parser)

    def _resolve_java_algorithm_definition_arg(self, args: argparse.Namespace, effective_definition=None) -> str:
        """
        Return the value to pass to Java's `--algorithm-definition`.

        - Without `--algorithm-override`: use the algorithm name so Java reads the definition from the algorithm JAR.
        - With `--algorithm-override`: write a complete "effective" algorithm definition JSON file and pass its path.
        """
        if not getattr(args, "algorithm_override", None):
            return args.algorithm_name
        if effective_definition is None:
            effective_definition = common._load_effective_algorithm_definition(
                str(args.algorithm_jar), args.algorithm_name, args.algorithm_override
            )
        effective_def = serialize_effective_algorithm_definition(effective_definition)

        metadata_dir = Path(args.metadata_path)
        effective_def_path = metadata_dir / "effective_algorithm_definition.json"
        effective_def_path.parent.mkdir(parents=True, exist_ok=True)
        with open(effective_def_path, "w", encoding="utf-8") as f:
            json.dump(effective_def, f, indent=2, sort_keys=True)
            f.write("\n")

        logger.info("Wrote effective algorithm definition to: %s", effective_def_path)
        return str(effective_def_path)

    def get_source_path_config(self):
        """Return (required, help_text) for --source-path argument. Override in subclasses."""
        return False, "Path to the input data source for the operation (optional for some commands)"

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Override to add command-specific arguments."""
        pass

    def execute(self, args: argparse.Namespace) -> None:
        """Execute Java command with common logic."""
        command_name = self.get_name()
        parallel_requested = getattr(args, "job_parallelism", 1) > 1
        verify_requested = bool(getattr(args, "verify", False))

        if command_name in {"predict", "audit", "encode"}:
            common.validate_output_ordering_flags(args)
        if verify_requested:
            if not getattr(args, "sagemaker", False):
                raise ValueError("--verify requires --sagemaker")
            if getattr(args, "no_wait", False):
                raise ValueError("--no-wait cannot be combined with --verify")
            if command_name not in {"audit", "predict", "encode"}:
                raise ValueError(f"--verify is not supported for '{command_name}'")
            sagemaker._verify_parallel_one_shot_sagemaker_job(command_name=command_name, args=args)
            return

        algorithm_source = resolve_offline_algorithm_source(
            task=command_name,
            algorithm_jar_path=Path(args.algorithm_jar) if getattr(args, "algorithm_jar", None) else None,
            algorithm_definition_arg=getattr(args, "algorithm_name", None),
            parameter_path=Path(args.parameter_path) if getattr(args, "parameter_path", None) else None,
            composition_path=Path(args.composition) if getattr(args, "composition", None) else None,
            ems_slot=getattr(args, "ems_slot", None),
            ems_state_path=Path(args.ems_state) if getattr(args, "ems_state", None) else None,
            assignment_key_json_pointer=getattr(args, "assignment_key_json_pointer", None),
            domain_model_jars=tuple(Path(path) for path in getattr(args, "domain_model_jar", [])),
            algorithm_override_used=bool(getattr(args, "algorithm_override", None)),
            ems_history_path=Path(args.ems_history) if getattr(args, "ems_history", None) else None,
            request_time_json_pointer=getattr(args, "request_time_json_pointer", None),
            debug_data_json_pointer=getattr(args, "debug_data_json_pointer", ""),
            parameter_store=getattr(args, "parameter_store", None),
        )
        ems_mode = isinstance(algorithm_source, (EmsSnapshotSource, EmsHistorySource))
        fixed_composition_mode = isinstance(algorithm_source, FixedCompositionSource)
        source_dest_mappings = getattr(args, "source_dest_mappings", None)
        validate_offline_task_inputs(
            task=command_name,
            source_path=Path(args.source_path) if getattr(args, "source_path", None) else None,
            dest_path=Path(args.dest_path) if getattr(args, "dest_path", None) else None,
            source_dest_mappings_path=Path(source_dest_mappings) if source_dest_mappings else None,
        )
        if source_dest_mappings:
            if getattr(args, "sagemaker", False):
                raise ValueError("--source-dest-mappings is only supported for local encode execution")
        if getattr(args, "no_wait", False) and not getattr(args, "sagemaker", False):
            raise ValueError("--no-wait is only supported with --sagemaker")
        if getattr(args, "compression", "none") != "none":
            if command_name == "encode":
                raise ValueError("--compression is not supported for encode")
            if command_name not in {"predict", "audit"}:
                raise ValueError("--compression is only supported for predict and audit")
            if not parallel_requested:
                raise ValueError("--compression is only supported for parallel one-shot SageMaker runs")
        if parallel_requested:
            if not getattr(args, "sagemaker", False):
                raise ValueError("--job-parallelism is only supported with --sagemaker")
            if command_name not in {"audit", "predict", "encode"}:
                raise ValueError(f"--job-parallelism is not supported for '{command_name}'")
            if command_name in {"predict", "audit", "encode"} and getattr(args, "ordered", False):
                raise ValueError("--ordered is not supported together with --job-parallelism")
            sagemaker._run_parallel_one_shot_sagemaker_job(
                task=command_name,
                task_kind_short=command_name,
                command_name=command_name,
                args=args,
                algorithm_source=algorithm_source,
            )
            return
        # SageMaker mode: submit one-shot job and return immediately.
        if getattr(args, "sagemaker", False):
            if command_name not in {"audit", "predict", "encode", "performance-test"}:
                raise ValueError(f"--sagemaker is not supported for '{command_name}'")
            task = command_name
            kind_short = "perf" if command_name == "performance-test" else command_name
            if task == "performance-test":
                task = "performance-test"
                kind_short = "perf"
            if (
                task == "audit"
                and isinstance(algorithm_source, DirectAlgorithmSource)
                and not (algorithm_source.parameter_path is not None or getattr(args, "parameter_s3_uri", None))
            ):
                raise ValueError("audit requires --parameter-path or --parameter-s3-uri in --sagemaker mode")
            sagemaker._submit_one_shot_sagemaker_job(
                task=task,
                task_kind_short=kind_short,
                args=args,
                algorithm_source=algorithm_source,
            )
            if getattr(args, "no_wait", False):
                logger.info(
                    "--no-wait was set. Single-job SageMaker one-shot runs already return after submission, so no "
                    "additional waiting or finalization is performed."
                )
            return

        # Set default paths if not provided
        run_name = (
            args.ems_slot
            if ems_mode
            else Path(args.composition).stem
            if fixed_composition_mode
            else args.algorithm_name
        )
        if not getattr(args, "metadata_path", None):
            metadata_dir = f"{run_name}.{command_name}.metadata"
            logger.info(f"Metadata path not provided. Using default directory: {metadata_dir}")
            args.metadata_path = metadata_dir
        if str(args.metadata_path).endswith(".json"):
            print(
                "Error: --metadata-path now expects a directory, not a .json file. Example: --metadata-path myrun.metadata",
                file=sys.stderr,
            )
            sys.exit(2)
        Path(args.metadata_path).mkdir(parents=True, exist_ok=True)
        common._enable_file_logging(Path(args.metadata_path))

        needs_dest_path = command_name in {
            "apply-reward",
            "encode",
            "predict",
            "audit",
            "generate-state",
        }
        if needs_dest_path and not source_dest_mappings and not getattr(args, "dest_path", None):
            dest_path = f"{run_name}.{command_name}.output"
            logger.info(f"Destination path not provided. Using default: {dest_path}")
            args.dest_path = dest_path

        if command_name == "encode" and not getattr(args, "dest_schema_path", None):
            dest_schema_path = f"{run_name}.{command_name}.output.schema"
            logger.info(f"Destination schema path not provided. Using default: {dest_schema_path}")
            args.dest_schema_path = dest_schema_path

        source_required, _ = self.get_source_path_config()
        if source_required and not source_dest_mappings and not getattr(args, "source_path", None):
            raise ValueError("--source-path is required for local execution")

        # Get JVM args that were passed after the command
        jvm_args = getattr(args, "_jvm_args", [])

        self.run_java_command(args, jvm_args, algorithm_source)

    def run_java_command(
        self,
        args: argparse.Namespace,
        jvm_args: list[str],
        algorithm_source: OfflineAlgorithmSource,
        *,
        effective_definition=None,
    ) -> None:
        """Run the Java command."""

        cmd = ["java"]
        normalized_jvm_args = normalize_runtime_jvm_args(jvm_args)
        cmd.extend(normalized_jvm_args)
        if "-cp" not in normalized_jvm_args:
            cmd.extend(["-cp", str(common._hotvectjar_module().HOTVECT_JAR_PATH)])

        subcommand = self.get_name()
        if isinstance(algorithm_source, (FixedCompositionSource, EmsHistorySource)):
            from hotvect.offline.parameter_history import prepare_source

            algorithm_source = prepare_source(
                algorithm_source,
                destination=Path(args.metadata_path) / "prepared-composition.json",
                schema_only=subcommand == "apply-reward",
            )
        if isinstance(algorithm_source, DirectAlgorithmSource):
            algorithm_source = replace(
                algorithm_source,
                algorithm_definition_arg=self._resolve_java_algorithm_definition_arg(args, effective_definition),
            )
        elif isinstance(algorithm_source, EmsHistorySource) and algorithm_source.root is not None:
            algorithm_source = replace(
                algorithm_source,
                root=replace(
                    algorithm_source.root, algorithm_definition_arg=self._resolve_java_algorithm_definition_arg(args)
                ),
            )
        ordered, unordered = common.resolve_local_output_ordering(subcommand, args)
        spec = OfflineTaskSpec(
            task=subcommand,
            metadata_path=Path(args.metadata_path),
            algorithm_source=algorithm_source,
            predictions_path=getattr(args, "predictions", None),
            outcomes_path=getattr(args, "outcomes", None),
            reward_function=getattr(args, "reward_function", None),
            reward_jar=getattr(args, "reward_jar", None),
            generation_request_path=Path(args.request) if getattr(args, "request", None) else None,
            source_path=Path(args.source_path) if getattr(args, "source_path", None) else None,
            dest_path=Path(args.dest_path) if getattr(args, "dest_path", None) else None,
            source_dest_mappings_path=(
                Path(args.source_dest_mappings) if getattr(args, "source_dest_mappings", None) else None
            ),
            dest_schema_description_path=(
                Path(args.dest_schema_path) if getattr(args, "dest_schema_path", None) else None
            ),
            samples=getattr(args, "samples", None),
            sample_pool_size=getattr(args, "sample_pool_size", None),
            max_threads=getattr(args, "max_threads", None),
            ordered=ordered,
            unordered=unordered,
            writer_num_shards=getattr(args, "writer_num_shards", None),
            include_feature_store_responses=bool(getattr(args, "include_feature_store_responses", False)),
            target_rps=getattr(args, "target_rps", None),
            target_throughput_fraction=getattr(args, "target_throughput_fraction", None),
            workload_mode=getattr(args, "workload_mode", None),
            log_features=bool(getattr(args, "log_features", False)),
        )
        cmd.extend(build_offline_task_main_args(spec))
        if additional_jars := getattr(args, "additional_jars", ()):
            cmd.extend(["--additional-jars", ",".join(map(str, additional_jars))])

        cmd_str = " ".join(map(str, cmd))
        logger.info(f"Running command: {cmd_str}")
        common._tee_subprocess_output_to_metadata_dir(cmd, Path(args.metadata_path))


class AuditCommand(JavaCommand):
    def get_name(self) -> str:
        return "audit"

    def get_help(self) -> str:
        return "Generate human-readable audit data showing feature transformations and calculations"

    def get_description(self) -> str:
        return "Perform feature transformation on input data and save results as human-readable JSONL format. This is useful for debugging algorithms, inspecting calculated features, and understanding how input data is transformed by the feature engineering pipeline."

    def get_source_path_config(self):
        return True, "Path to the input data source for auditing (required)"

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        common.add_fixed_composition_args(parser)
        parser.add_argument(
            "--compression",
            choices=("none", "gzip"),
            default="none",
            help="Compression for parallel audit part-file outputs (default: none)",
        )
        common.add_output_ordering_args(parser, command_label="audit")
        parser.add_argument(
            "--include-feature-store-responses",
            action="store_true",
            help="Include feature store responses in audit output under additional_properties.__feature_store_responses (optional)",
        )


class PerformanceTestCommand(JavaCommand):
    def get_name(self) -> str:
        return "performance-test"

    def get_help(self) -> str:
        return "Benchmark algorithm performance and measure throughput/latency"

    def get_description(self) -> str:
        return (
            "Execute performance benchmarks for a local algorithm, fixed composition, or pinned EMS composition. "
            "Results measure the composed runtime's throughput, latency, and resource utilization."
        )

    def get_source_path_config(self):
        return True, "Path to the input data source for the performance test (required)"

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        common.add_composed_runtime_args(parser)
        common.add_history_args(parser)
        parser.add_argument(
            "--target-rps",
            type=float,
            default=None,
            help="Performance-test only: target requests/sec. Overrides --target-throughput-fraction.",
        )
        parser.add_argument(
            "--target-throughput-fraction",
            type=float,
            default=None,
            help=(
                "Performance-test only: fraction of warmup mean throughput to use as target requests/sec when "
                "--target-rps is not set. Default is 0.8. 0 disables pacing."
            ),
        )
        parser.add_argument(
            "--workload-mode",
            choices=("realtime", "batch"),
            default=None,
            help=(
                "Performance-test only: execution workload mode. Default is realtime because performance-test "
                "normally measures serving latency. Use batch to explicitly benchmark the batch path."
            ),
        )
        parser.add_argument(
            "--sample-pool-size",
            type=int,
            default=None,
            help=(
                "Performance-test only: number of decoded candidate examples retained in memory for replay. "
                "This is separate from --samples, which controls measured executions."
            ),
        )

    def run_java_command(
        self,
        args: argparse.Namespace,
        jvm_args: list[str],
        algorithm_source: OfflineAlgorithmSource,
    ) -> None:
        if getattr(args, "max_threads", None) is None:
            import os

            import psutil

            physical_cores = psutil.cpu_count(logical=False) or os.cpu_count() or 1
            args.max_threads = 2 if physical_cores >= 4 else 1
            logger.info(
                "performance-test defaulting to --max-threads %s (physical cores=%s)", args.max_threads, physical_cores
            )
        super().run_java_command(args, jvm_args, algorithm_source)


class EncodeCommand(JavaCommand):
    def get_name(self) -> str:
        return "encode"

    def get_help(self) -> str:
        return "Transform input data into ML-ready format for training"

    def get_description(self) -> str:
        return "Perform feature transformation on input data and encode it in the binary format expected by the machine learning library (e.g., CatBoost). This step is required before training and produces the encoded dataset used for model training."

    def get_source_path_config(self):
        return True, "Path to the input data source for encoding (required unless --source-dest-mappings is used)"

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        common.add_fixed_composition_args(parser)
        parser.add_argument(
            "--source-dest-mappings",
            help=(
                "Path to a JSON file containing source/destination mappings for one-process encoding. "
                "Cannot be combined with --source-path or --dest-path."
            ),
        )
        common.add_output_ordering_args(parser, command_label="encode")


class PredictCommand(JavaCommand):
    def get_name(self) -> str:
        return "predict"

    def get_help(self) -> str:
        return "Generate model predictions on test/validation data"

    def get_description(self) -> str:
        return (
            "Generate predictions using a local single algorithm, a fixed composition, or an EMS composition. "
            "Output can be used for evaluation or serving."
        )

    def get_source_path_config(self):
        return True, "Path to the input data source for prediction (required)"

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        common.add_composed_runtime_args(parser)
        common.add_history_args(parser)
        parser.add_argument(
            "--compression",
            choices=("none", "gzip"),
            default="none",
            help="Compression for parallel prediction part-file outputs (default: none)",
        )
        common.add_output_ordering_args(parser, command_label="prediction")
        parser.add_argument(
            "--log-features",
            action="store_true",
            help="Enable feature logging during prediction for debugging composite algorithms (optional)",
        )
        parser.add_argument(
            "--include-feature-store-responses",
            action="store_true",
            help="Include feature store responses in predict output under additional_properties.__feature_store_responses (optional)",
        )


class OutcomeFileCommand(JavaCommand):
    def get_description(self) -> str:
        return self.get_help()

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--predictions", type=Path, required=True, help="Prediction file or shard directory")
        parser.add_argument("--outcomes", type=Path, required=True, help="Typed Parquet or TFRecord outcome file")
        common.add_fixed_composition_args(parser)
        parser.add_argument("--additional-jars", nargs="+", default=[])


class GenerateOutcomeCommand(OutcomeFileCommand):
    def get_name(self) -> str:
        return "generate-outcome"

    def get_help(self) -> str:
        return "Generate and save typed outcomes for predicted actions"

    def get_source_path_config(self):
        return True, "Original test data decoded by the outcome generator"

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        super().add_command_arguments(parser)
        parser.add_argument("--source-path", required=True, help="Original test data for the generator decoder")
        parser.add_argument("--parameter-path", help="Generator parameters for direct execution")


class ApplyRewardCommand(OutcomeFileCommand):
    def get_name(self) -> str:
        return "apply-reward"

    def get_help(self) -> str:
        return "Apply a reward function to saved outcomes and predictions"

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        super().add_command_arguments(parser)
        parser.add_argument("--dest-path", help="New directory for scored predictions")
        parser.add_argument("--reward-function", required=True, help="Fully qualified RewardFunctionFactory class")
        parser.add_argument(
            "--reward-jar", type=Path, help="Algorithm JAR containing a separately packaged reward factory"
        )


class GenerateStateCommand(JavaCommand):
    def get_name(self) -> str:
        return "generate-state"

    def get_help(self) -> str:
        return "Generate legacy state using StateGeneratorFactory"

    def get_description(self) -> str:
        return "Generate legacy state from source paths and a destination. Requires snapshot_generator_factory_classname implementing StateGeneratorFactory; snapshot factories are not supported."

    def get_source_path_config(self):
        return (
            True,
            "Legacy source data: JSON object/array or comma-separated paths, passed unchanged to --source",
        )


class GenerateSnapshotCommand(JavaCommand):
    def get_name(self) -> str:
        return "generate-snapshot"

    def get_help(self) -> str:
        return "Generate a snapshot locally or on the configured Databricks job"

    def get_description(self) -> str:
        return "Generate a complete snapshot from a JSON request. Definitions declaring generator_runtime spark run on the configured Databricks job; others run in the local JVM."

    def get_source_path_config(self):
        return False, "Snapshot inputs belong in --request"

    def add_command_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--request",
            required=True,
            help="JSON request with logical target, resolved sources and destination_dir",
        )
        parser.add_argument(
            "--additional-jars",
            type=self._additional_jars,
            default=(),
            help="Comma-separated paths to extra algorithm JARs on the generation classpath",
        )

    @staticmethod
    def _additional_jars(value):
        paths = value.split(",")
        if any(not path.strip() for path in paths):
            raise argparse.ArgumentTypeError("--additional-jars requires nonempty paths separated by commas")
        return tuple(Path(path) for path in paths)

    def run_java_command(self, args, jvm_args, algorithm_source):
        definition = common._load_effective_algorithm_definition(
            str(args.algorithm_jar), args.algorithm_name, args.algorithm_override
        )
        if definition.get("generator_runtime") != "spark":
            return super().run_java_command(args, jvm_args, algorithm_source, effective_definition=definition)
        if jvm_args:
            raise ValueError(
                "JVM arguments after -- apply to the local file runner; configure the Databricks job for Spark"
            )

        from hotvect.databricks_state import DatabricksStateJob
        from hotvect.extra.config import load_config

        definition_arg = self._resolve_java_algorithm_definition_arg(args, definition)
        job = DatabricksStateJob.from_config(load_config())
        job.generate(
            operation=self.get_name(),
            algorithm_jar=algorithm_source.algorithm_jar_path,
            algorithm_definition=Path(definition_arg) if args.algorithm_override else definition_arg,
            request_path=Path(args.request),
            metadata_path=Path(args.metadata_path),
            additional_jars=args.additional_jars,
        )


class GeneratePatchCommand(GenerateSnapshotCommand):
    def get_name(self) -> str:
        return "generate-patch"

    def get_help(self) -> str:
        return "Generate a patch locally or on the configured Databricks job"

    def get_description(self) -> str:
        return "Generate a patch from a JSON request with logical base and target times. Definitions declaring generator_runtime spark run on the configured Databricks job; others run in the local JVM."

    def get_source_path_config(self):
        return False, "Patch inputs belong in --request"


class EvaluateCommand(BaseCommand):
    def get_name(self) -> str:
        return "evaluate"

    def get_help(self) -> str:
        return "Calculate performance metrics from model predictions"

    def get_description(self) -> str:
        return "Evaluate saved predictions with built-in metrics or the metrics declared by an algorithm."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--source-path",
            help="Path to the prediction results file or part-file directory to evaluate (required for local execution)",
        )
        parser.add_argument(
            "--dest-path", help="Path where the evaluation metrics will be saved as JSON (required for local execution)"
        )
        parser.add_argument(
            "--algorithm-jar",
            help="Path to the JAR file containing the algorithm implementation (required for --sagemaker)",
        )
        parser.add_argument(
            "--algorithm-name",
            type=common._parse_algorithm_name,
            help="Name of the algorithm to execute (required for --sagemaker)",
        )
        parser.add_argument(
            "--algorithm-override",
            help="Path to a JSON override fragment for the selected algorithm definition.",
        )
        sagemaker.add_sagemaker_args(
            parser,
            job_prefix_required_with_config=False,
            training_image_help="Training image URI (AlgorithmSpecification.TrainingImage)",
            include_source_s3_uri=True,
            source_s3_uri_help="S3 prefix containing cached prediction output when using --sagemaker",
        )

    def execute(self, args: argparse.Namespace) -> None:
        from hotvect.evaluation.evaluation import standard_evaluation

        if getattr(args, "sagemaker", False):
            if not args.algorithm_jar:
                raise ValueError("--algorithm-jar is required for this command in --sagemaker mode")
            if not args.algorithm_name:
                raise ValueError("--algorithm-name is required for this command in --sagemaker mode")
            sagemaker._submit_one_shot_sagemaker_job(
                task="evaluate",
                task_kind_short="eval",
                args=args,
                algorithm_source=DirectAlgorithmSource(
                    Path(args.algorithm_jar),
                    args.algorithm_name,
                ),
            )
            return

        if not args.source_path:
            raise ValueError("--source-path is required for local execution")
        if not args.dest_path:
            raise ValueError("--dest-path is required for local execution")

        prediction_path = resolve_evaluate_source_path(Path(args.source_path))
        if args.algorithm_jar or args.algorithm_name or args.algorithm_override:
            if not args.algorithm_jar or not args.algorithm_name:
                raise ValueError("Algorithm evaluation requires both --algorithm-jar and --algorithm-name")
            from hotvect.evaluation.runner import evaluate_saved_predictions

            definition = common._load_effective_algorithm_definition(
                args.algorithm_jar, args.algorithm_name, args.algorithm_override
            )
            result = evaluate_saved_predictions(prediction_path, definition, Path(args.algorithm_jar))
        else:
            result = standard_evaluation(path=str(prediction_path))
        with open(args.dest_path, "w") as f:
            json.dump(result, f, indent=2)
        print(f"Evaluation results saved to {args.dest_path}")
