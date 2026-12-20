"""Local and SageMaker training CLI."""

import argparse
import json
import logging
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from hotvect.algorithm_definition_overrides import merge_algorithm_definition_override_fragments
from hotvect.cli import common, sagemaker
from hotvect.cli.common import BaseCommand
from hotvect.extra import config as hv_config
from hotvect.jvm_args import normalize_pipeline_jvm_options
from hotvect.offline.task import resolve_composed_algorithm_source
from hotvect.sagemaker.config import (
    apply_cli_sagemaker_job_overrides,
    apply_performance_test_sample_pool_size_override,
    apply_performance_test_samples_override,
    build_training_job_definition,
    resolve_template_path,
    resolve_training_image,
    validate_job_prefix,
)
from hotvect.sagemaker.job_name import build_one_shot_training_job_name

logger = logging.getLogger(__name__)


class TrainCommand(BaseCommand):
    def get_name(self) -> str:
        return "train"

    def get_help(self) -> str:
        return "Train a machine learning model using the hotvect pipeline"

    def get_description(self) -> str:
        return (
            "Train a machine learning model using the hotvect pipeline with specified algorithm and data paths. "
            "Composition and EMS options pin external dependencies for prediction and performance testing; "
            "the pipeline binds its freshly trained root and effective algorithm definition."
        )

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--algorithm-name",
            required=True,
            type=common._parse_algorithm_name,
            help="Name of the algorithm to train (required)",
        )
        parser.add_argument(
            "--data-base-dir",
            default="",
            help="Base directory containing training data (default: from the selected Hotvect config)",
        )
        parser.add_argument(
            "--output-base-dir",
            default="",
            help="Base directory where training outputs will be saved (default: from the selected Hotvect config)",
        )
        parser.add_argument(
            "--algorithm-jar",
            required=True,
            help="Path to the JAR file containing the algorithm implementation (required)",
        )
        parser.add_argument(
            "--training-cutoff-time",
            required=True,
            help="Timezone-aware ISO-8601 training cutoff, e.g. 2000-01-01T00:00:00Z",
        )
        from hotvect.training.invocation import add_training_options

        add_training_options(parser)
        parser.add_argument("--algorithm-override", help=common._ALGORITHM_OVERRIDE_HELP)
        common.add_outcome_evaluation_args(parser)
        common.add_composed_runtime_args(parser)
        common.add_history_args(parser)
        parser.add_argument(
            "--extra-jvm-args",
            help="Additional JVM arguments for training, comma-separated, e.g., '-Xmx64g,-XX:+UseG1GC' (optional)",
        )
        parser.add_argument(
            "--max-threads",
            type=int,
            default=0,
            help="Max threads for hotvect encode/predict. 0=don't pass; JAR decides. (optional)",
        )
        parser.add_argument(
            "--target",
            choices=["parameters", "predict", "evaluate"],
            default=None,
            help=(
                "Pipeline end target. "
                "'parameters' stops after packaging predict parameters, "
                "'predict' runs through prediction_spec and stops, "
                "'evaluate' runs the full local pipeline including evaluation (default)."
            ),
        )
        parser.add_argument(
            "--cache",
            dest="cache_base_dir",
            default=None,
            help="Enable Hotvect pipeline caching (local path or s3://...).",
        )
        parser.add_argument(
            "--cache-scope",
            choices=["major", "minor", "patch", "hyperparam"],
            default="hyperparam",
            help=(
                "Cache key scope across algorithm versions. "
                "major=X.*, minor=X.Y.*, patch=X.Y.Z, hyperparam=X.Y.Z[-hyperparameter_version] (default: hyperparam)."
            ),
        )
        parser.add_argument(
            "--cache-refresh",
            action="store_true",
            help=(
                "Ignore cache reads and write fresh run-level cache results. "
                "Requires an effective cache base dir and effective cache mode 'run'."
            ),
        )

        sagemaker.add_sagemaker_args(
            parser,
            job_prefix_required_with_config=True,
            training_image_help="Training image URI override (AlgorithmSpecification.TrainingImage)",
        )

        parser.add_argument(
            "--performance-test-samples", type=int, help="Pin perf-test measured execution count for comparability"
        )
        parser.add_argument(
            "--performance-test-sample-pool-size",
            type=int,
            help="Pin perf-test decoded replay pool size separately from measured executions",
        )
        parser.add_argument(
            "--auto-attach-data",
            action="store_true",
            help="Auto-populate InputDataConfig from algorithm dependencies (SageMaker mode)",
        )
        parser.add_argument(
            "--auto-attach-data-default-s3-base",
            help="Use <base>/<data_prefix>/ for an input that omits uri.",
        )
        parser.add_argument(
            "--auto-attach-data-environment",
            default="production",
            help=(
                "Exact, case-sensitive key for input uri maps and prediction_spec.output_uri maps "
                "(default: production)."
            ),
        )

    def execute(self, args: argparse.Namespace) -> None:
        with ExitStack() as stack:
            self._execute(args, stack)

    def _execute(self, args: argparse.Namespace, stack: ExitStack) -> None:
        remote_mode = bool(args.sagemaker or args.sagemaker_config)
        algorithm_source = resolve_composed_algorithm_source(
            composition_path=Path(args.composition) if args.composition is not None else None,
            ems_slot=args.ems_slot,
            ems_state_path=Path(args.ems_state) if args.ems_state is not None else None,
            assignment_key_json_pointer=args.assignment_key_json_pointer,
            domain_model_jars=tuple(Path(path) for path in args.domain_model_jar),
            ems_history_path=Path(args.ems_history) if args.ems_history else None,
            request_time_json_pointer=args.request_time_json_pointer,
            debug_data_json_pointer=args.debug_data_json_pointer,
            parameter_store=args.parameter_store,
        )
        from hotvect.evaluation import evaluation
        from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext
        from hotvect.training.invocation import TrainingOptions, aws_session, prepare_invocation, training_graph

        options = TrainingOptions.read(parameter_store=args.parameter_store, publish=args.publish, retrain=args.retrain)
        config = options.config
        parameter_store = options.parameter_store
        if parameter_store and (args.cache_base_dir or args.cache_refresh):
            raise ValueError("--parameter-store cannot be combined with package-cache options")

        if not remote_mode:
            cfg_dirs: dict[str, Any] = {}
            if not args.data_base_dir or not args.output_base_dir:
                cfg_dirs = config.get("directories", {})

                if not args.data_base_dir:
                    args.data_base_dir = cfg_dirs.get("data_base_dir", "")
                if not args.output_base_dir:
                    args.output_base_dir = cfg_dirs.get("output_base_dir", "")

            if not args.data_base_dir or not args.output_base_dir:
                raise ValueError(
                    "Missing required base dirs. Provide --data-base-dir/--output-base-dir, "
                    f"or set them in {hv_config.get_config_path()} under directories."
                )

        # Parse extra JVM args if provided
        jvm_options = normalize_pipeline_jvm_options(
            [arg.strip() for arg in args.extra_jvm_args.split(",")] if args.extra_jvm_args else None
        )

        # Parse the training cutoff
        from hotvect.input_revisions import parse_time

        boundary = parse_time(args.training_cutoff_time)
        training_cutoff_time = boundary

        # Handle algorithm definition with optional overrides
        algorithm_definition = args.algorithm_name
        override_config: dict[str, Any] | None = None
        if args.algorithm_override:
            logger.info(f"Loading algorithm overrides from: {args.algorithm_override}")
            override_config = common._load_algorithm_definition_override_fragment(
                args.algorithm_name, args.algorithm_override
            )
            logger.info(f"Applied algorithm overrides: {override_config}")
        cache_overrides = {"hotvect_execution_parameters": {}}
        if args.cache_base_dir:
            cache_overrides["hotvect_execution_parameters"]["cache_base_dir"] = args.cache_base_dir
            cache_overrides["hotvect_execution_parameters"]["cache_scope"] = args.cache_scope
        if args.cache_refresh:
            cache_overrides["hotvect_execution_parameters"]["cache_refresh"] = True
        if cache_overrides["hotvect_execution_parameters"]:
            override_config = merge_algorithm_definition_override_fragments(override_config, cache_overrides)
        override_config = apply_performance_test_samples_override(override_config, args.performance_test_samples)
        override_config = apply_performance_test_sample_pool_size_override(
            override_config, args.performance_test_sample_pool_size
        )
        if override_config:
            algorithm_definition = (args.algorithm_name, override_config)
        session = aws_session(config, role_arn=args.assume_role_arn) if remote_mode else None
        from hotvect.offline.task import EmsHistorySource, FixedCompositionSource

        explicit = isinstance(algorithm_source, FixedCompositionSource) or (
            isinstance(algorithm_source, EmsHistorySource) and algorithm_source.composition_path is not None
        )
        s3 = (
            (session or aws_session(config)).client("s3")
            if parameter_store and parameter_store.startswith("s3://") and not explicit
            else None
        )

        def prepare_context(context):
            return stack.enter_context(
                training_graph(
                    options,
                    context=context,
                    algorithm_definition=algorithm_definition,
                    training_cutoff_time=training_cutoff_time,
                    data_environment=args.auto_attach_data_environment,
                    s3=s3,
                )
            )

        if remote_mode:
            if not args.sagemaker_job_prefix:
                raise ValueError("--sagemaker-job-prefix is required for SageMaker execution")
            validate_job_prefix(args.sagemaker_job_prefix)

            template_source = resolve_template_path(args.sagemaker_config)
            template_job_def = None
            if template_source.path:
                template_job_def = json.loads(Path(template_source.path).read_text())

            template_free = template_job_def is None
            if template_free:
                sagemaker._require_for_template_free(args.role_arn, "--role-arn")
                sagemaker._require_for_template_free(args.s3_output_base, "--s3-output-base")
                sagemaker._require_for_template_free(args.instance_type, "--instance-type")

            with TemporaryDirectory() as tmpd:
                tmp = Path(tmpd)
                context = AlgorithmPipelineContext(
                    algorithm_jar_path=Path(args.algorithm_jar),
                    data_base_path=Path(args.data_base_dir) if args.data_base_dir else (tmp / "data"),
                    metadata_base_path=tmp / "meta",
                    output_base_path=tmp / "out",
                    state_source_base_path=tmp / "states",
                    jvm_options=jvm_options,
                    max_threads=None,
                    algorithm_source=algorithm_source,
                    outcome_evaluation=common.outcome_evaluation(args),
                    additional_jar_files=args.domain_model_jar if algorithm_source is None else None,
                )
                context, shared_artifacts = prepare_context(context)

                pipeline = AlgorithmPipeline(
                    algorithm_pipeline_context=context,
                    algorithm_definition=algorithm_definition,
                    training_cutoff_time=training_cutoff_time,
                    evaluation_func=evaluation.standard_evaluation,
                    run_target=args.target or "evaluate",
                    data_environment=args.auto_attach_data_environment,
                )
                prepare_invocation(pipeline, options, s3=s3, shared_artifacts=shared_artifacts, target=args.target)

                training_job_name = build_one_shot_training_job_name(
                    prefix=args.sagemaker_job_prefix,
                    hyperparameter_version=(pipeline.algorithm_definition.get("hyperparameter_version", "") or ""),
                    kind="train",
                )

                training_image = resolve_training_image(
                    cli_training_image=args.training_image,
                    algorithm_definition=pipeline.algorithm_definition,
                    template_job_def=template_job_def,
                )

                job_def = build_training_job_definition(
                    template_job_def=template_job_def,
                    training_job_name=training_job_name,
                    role_arn=args.role_arn,
                    s3_output_base=args.s3_output_base,
                    instance_type=args.instance_type,
                    volume_gb=args.volume_gb,
                    max_runtime_seconds=args.max_runtime_seconds,
                    training_image=training_image,
                    require_training_image=True,
                )

                from hotvect.backtest import (
                    apply_sagemaker_job_overrides,
                    attach_input_data_config_for_dependencies,
                    legacy_sagemaker_params_to_overrides,
                )

                algorithm_job_overrides = pipeline.algorithm_definition.get("sagemaker_training_job_definition")
                if algorithm_job_overrides:
                    logger.info("Applying algorithm-declared SageMaker job overrides")
                    apply_sagemaker_job_overrides(job_def, algorithm_job_overrides)

                legacy_params_override = legacy_sagemaker_params_to_overrides(
                    pipeline.algorithm_definition.get("sagemaker_execution_parameters")
                )
                if legacy_params_override:
                    logger.warning(
                        "Algorithm %s uses deprecated sagemaker_execution_parameters. "
                        "Please move these settings into sagemaker_training_job_definition.ResourceConfig/StoppingCondition.",
                        args.algorithm_name,
                    )
                    apply_sagemaker_job_overrides(job_def, legacy_params_override)

                apply_cli_sagemaker_job_overrides(
                    job_def,
                    role_arn=args.role_arn,
                    s3_output_base=args.s3_output_base,
                    instance_type=args.instance_type,
                    volume_gb=args.volume_gb,
                    max_runtime_seconds=args.max_runtime_seconds,
                    training_image=args.training_image,
                )

                if args.auto_attach_data:
                    attach_input_data_config_for_dependencies(
                        algorithm_pipeline=pipeline,
                        training_job_definition=job_def,
                        auto_attach_data_default_s3_base=args.auto_attach_data_default_s3_base,
                        auto_attach_data_environment=args.auto_attach_data_environment,
                    )

                try:
                    from hotvect.sagemaker.execution import SagemakerTrainingExecutor
                except ImportError as e:
                    raise ImportError(
                        "SageMaker support is not installed (missing optional dependency 'sagemaker_training'). "
                        "Install the SageMaker extra for hotvect to use sagemaker execution."
                    ) from e

                executor = SagemakerTrainingExecutor(
                    algorithm_pipeline=pipeline,
                    training_job_definition=job_def,
                    session=session,
                )
                executor.run()
                logger.info("SageMaker job submitted: %s", executor.training_job_name)
                logger.info("s3_uri_result_file: %s", executor.hyperparameters.get("s3_uri_result_file"))
                logger.info("s3_uri_metadata: %s", executor.hyperparameters.get("s3_uri_metadata"))
                logger.info(
                    "s3_uri_predict_parameters_zip: %s", executor.hyperparameters.get("s3_uri_predict_parameters_zip")
                )
                return

        # Create the pipeline context
        if not args.data_base_dir:
            raise ValueError("--data-base-dir is required for local execution")
        context = AlgorithmPipelineContext(
            algorithm_jar_path=Path(args.algorithm_jar),
            state_source_base_path=Path(args.data_base_dir),
            data_base_path=Path(args.data_base_dir),
            metadata_base_path=Path(args.output_base_dir) / "metadata",
            output_base_path=Path(args.output_base_dir),
            jvm_options=jvm_options,
            max_threads=(args.max_threads if args.max_threads and args.max_threads > 0 else None),
            algorithm_source=algorithm_source,
            outcome_evaluation=common.outcome_evaluation(args),
            additional_jar_files=args.domain_model_jar if algorithm_source is None else None,
        )
        context, shared_artifacts = prepare_context(context)

        logger.info(f"Starting training for algorithm: {args.algorithm_name}")
        logger.info(f"Data base directory: {args.data_base_dir}")
        logger.info(f"Output base directory: {args.output_base_dir}")
        logger.info(f"Algorithm JAR: {args.algorithm_jar}")

        # Create and run the pipeline
        pipeline = AlgorithmPipeline(
            algorithm_pipeline_context=context,
            algorithm_definition=algorithm_definition,
            training_cutoff_time=training_cutoff_time,
            evaluation_func=evaluation.standard_evaluation,
            run_target=args.target or "evaluate",
            data_environment=args.auto_attach_data_environment,
        )
        prepare_invocation(pipeline, options, s3=s3, shared_artifacts=shared_artifacts, target=args.target)
        pipeline.run_all()

        logger.info("Training pipeline completed successfully")
