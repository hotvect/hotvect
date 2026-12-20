"""Backtest CLI and remote submission reports."""

import argparse
import copy
import json
import logging
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from hotvect.algorithm_definition_overrides import build_algorithm_override_metadata
from hotvect.cli import common, sagemaker
from hotvect.cli.common import BaseCommand
from hotvect.extra import config as hv_config
from hotvect.sagemaker.config import (
    apply_performance_test_sample_pool_size_override,
    apply_performance_test_samples_override,
    build_cli_sagemaker_job_overrides,
    build_training_job_definition,
    resolve_template_path,
    resolve_training_image,
    validate_job_prefix,
)

logger = logging.getLogger(__name__)

_REMOTE_BACKTEST_SUBMISSION_DIRNAME = "_backtest_submissions"
_REMOTE_BACKTEST_SUBMISSION_MANIFEST_FILENAME = "backtest_submission_manifest.json"
_REMOTE_BACKTEST_SUBMISSION_STATUS_FILENAME = "backtest_submission_status.json"


def _extract_remote_backtest_submission_rows(results) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for result in results:
        if result.error or not result.backtest_iteration_results:
            continue
        for iteration in result.backtest_iteration_results:
            if not iteration.result:
                continue
            row = {
                "algo_git_reference": result.algo_git_reference,
                "parameter_version": iteration.parameter_version,
                "test_data_time": iteration.test_data_time,
            }
            row.update(iteration.result)
            rows.append(row)
    return rows


def _remote_backtest_submission_run_dir(output_base_dir: str, generated_at: datetime) -> Path:
    run_id = generated_at.strftime("%Y%m%dT%H%M%S.%fZ")
    return Path(output_base_dir) / "meta" / _REMOTE_BACKTEST_SUBMISSION_DIRNAME / run_id


def _write_remote_backtest_submission_files(output_base_dir: str, results) -> tuple[Path, Path]:
    manifest_rows = _extract_remote_backtest_submission_rows(results)
    generated_at = datetime.now(timezone.utc)
    run_dir = _remote_backtest_submission_run_dir(output_base_dir, generated_at)
    run_dir.mkdir(parents=True, exist_ok=False)
    generated_at_iso = generated_at.isoformat()
    manifest_payload = {
        "generated_at": generated_at_iso,
        "job_count": len(manifest_rows),
        "jobs": manifest_rows,
    }
    status_payload = {
        "generated_at": generated_at_iso,
        "job_count": len(manifest_rows),
        "jobs": [
            {
                "algo_git_reference": row["algo_git_reference"],
                "parameter_version": row["parameter_version"],
                "test_data_time": row["test_data_time"],
                "training_job_name": row.get("training_job_name"),
                "training_job_arn": row.get("training_job_arn"),
                "submission_status": row.get("submission_status"),
                "s3_uri_result_file": row.get("s3_uri_result_file"),
                "s3_uri_metadata": row.get("s3_uri_metadata"),
            }
            for row in manifest_rows
        ],
    }
    manifest_path = run_dir / _REMOTE_BACKTEST_SUBMISSION_MANIFEST_FILENAME
    status_path = run_dir / _REMOTE_BACKTEST_SUBMISSION_STATUS_FILENAME
    manifest_path.write_text(json.dumps(manifest_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    status_path.write_text(json.dumps(status_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return manifest_path, status_path


class BacktestCommand(BaseCommand):
    def get_name(self) -> str:
        return "backtest"

    def get_help(self) -> str:
        return "Run backtest on git references to compare algorithm performance"

    def get_description(self) -> str:
        return "Run backtest on git references to compare algorithm performance across different versions or configurations. SageMaker backtests submit normal jobs without waiting for their completion; --prewarm waits for cache-prewarm jobs first. Each invocation writes run-scoped submission metadata under <output-base-dir>/meta/_backtest_submissions/."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        from hotvect.training.invocation import add_training_options

        add_training_options(parser)
        common.add_outcome_evaluation_args(parser)
        common.add_composed_runtime_args(parser)
        common.add_history_args(parser)
        # Create mutually exclusive group for git references
        ref_group = parser.add_mutually_exclusive_group(required=True)
        ref_group.add_argument(
            "--git-reference",
            action="append",
            dest="git_references",
            help="Git reference (branch/commit) to test. Can be specified multiple times for multiple references",
        )
        ref_group.add_argument(
            "--backtest-config", help="Path to JSON file containing list of git references and their overrides"
        )

        parser.add_argument(
            "--algorithm-override",
            action="append",
            dest="algorithm_overrides",
            help=f"{common._ALGORITHM_OVERRIDE_HELP} If one override is provided, it applies to all git references. If multiple overrides are provided, they apply in git-reference order.",
        )
        parser.add_argument(
            "--algorithm-override-reason",
            action="append",
            dest="algorithm_override_reasons",
            help=(
                "Human-readable reason for the corresponding --algorithm-override. "
                "If one reason is provided with one override that applies to multiple git references, "
                "the same reason is recorded for all of them."
            ),
        )

        # Required arguments
        parser.add_argument("--algo-repo-url", required=True, help="Git repository URL for the algorithm (required)")
        parser.add_argument(
            "--data-base-dir",
            default="",
            help="Base directory containing training and test data (default: from the selected Hotvect config)",
        )
        parser.add_argument(
            "--output-base-dir",
            default="",
            help="Base directory where backtest results and submission metadata will be saved (default: from the selected Hotvect config)",
        )
        parser.add_argument(
            "--scratch-dir",
            default="",
            help="Directory for temporary files like JARs and working data during backtest execution (default: from the selected Hotvect config)",
        )
        parser.add_argument(
            "--training-cutoff-time",
            required=True,
            help="ISO date (UTC midnight) or timezone-aware training cutoff (required)",
        )

        # Optional arguments
        parser.add_argument(
            "--number-of-runs", type=int, default=1, help="Number of backtest runs to execute (default: 1)"
        )
        parser.add_argument(
            "--extra-jvm-args",
            help="Additional JVM arguments, comma-separated, e.g., '-Xmx176g,-XX:+UseG1GC' (optional)",
        )
        sagemaker.add_sagemaker_args(
            parser,
            job_prefix_required_with_config=True,
            training_image_help="Training image URI override (AlgorithmSpecification.TrainingImage)",
        )
        parser.add_argument(
            "--n-process", type=int, default=1, help="Number of parallel processes for local execution (default: 1)"
        )
        parser.add_argument(
            "--max-threads-per-process",
            type=int,
            default=-1,
            help="Maximum threads per process for local execution (default: auto-calculated)",
        )
        parser.add_argument(
            "--clean", action="store_true", help="Clean output directories before starting backtest (optional)"
        )
        parser.add_argument(
            "--no-performance-test", action="store_true", help="Disable system performance testing (optional)"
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
        parser.add_argument(
            "--prewarm",
            dest="prewarm_encode_cache",
            action="store_true",
            help=(
                "Prewarm the encode partition cache in SageMaker before normal backtest jobs. "
                "Hotvect automatically plans, submits, and waits for every required one-instance prewarm job."
            ),
        )
        parser.add_argument(
            "--prewarm-instance-count",
            dest="prewarm_instance_count",
            type=int,
            help=(
                "Number of one-instance SageMaker prewarm jobs available per git reference. Hotvect submits every planned "
                "job together. Without it, Hotvect uses the minimum required encoding-parameter contexts; a larger "
                "count may use additional compatible contexts. Requires --prewarm."
            ),
        )
        parser.add_argument(
            "--prewarm-instance-type",
            help="SageMaker instance type for encode partition cache prewarm jobs; requires --prewarm.",
        )
        parser.add_argument(
            "--performance-test-samples",
            type=int,
            help="Pin perf-test measured execution count for comparability (pipeline performance-test --samples)",
        )
        parser.add_argument(
            "--performance-test-sample-pool-size",
            type=int,
            help="Pin perf-test decoded replay pool size separately from measured executions",
        )
        parser.add_argument(
            "--auto-attach-data-default-s3-base",
            help="Use <base>/<data_prefix>/ for an input that omits uri. SageMaker backtests auto-attach inputs.",
        )
        parser.add_argument(
            "--auto-attach-data-environment",
            default="production",
            help="Exact, case-sensitive key for input uri maps (default: production).",
        )

    @staticmethod
    def _log_backtest_results(results, *, remote_mode: bool) -> bool:
        has_errors = False
        for result in results:
            logger.info(f"Git reference: {result.algo_git_reference}")
            if result.error:
                has_errors = True
                logger.error(f"Error: {result.error}")
                continue

            if not result.backtest_iteration_results:
                continue

            for iteration in result.backtest_iteration_results:
                if not iteration.result:
                    continue
                if remote_mode and "training_job_name" in iteration.result:
                    logger.info(f"  SageMaker job submitted: {iteration.result['training_job_name']}")
                elif not remote_mode:
                    logger.info(f"Results for {iteration.parameter_version}: {iteration.result}")
        return has_errors

    def execute(self, args: argparse.Namespace) -> None:
        import json

        from hotvect.backtest import run_backtest_on_git_references
        from hotvect.evaluation.evaluation import standard_evaluation
        from hotvect.training.invocation import TrainingOptions

        training_options = TrainingOptions.read(
            parameter_store=args.parameter_store, publish=args.publish, retrain=args.retrain
        )

        if not args.data_base_dir or not args.output_base_dir or not args.scratch_dir:
            cfg_dirs = training_options.config.get("directories", {})
            if not args.data_base_dir:
                args.data_base_dir = cfg_dirs.get("data_base_dir", "")
            if not args.output_base_dir:
                args.output_base_dir = cfg_dirs.get("output_base_dir", "")
            if not args.scratch_dir:
                args.scratch_dir = cfg_dirs.get("scratch_dir", "")

        # Parse git references and overrides
        if args.backtest_config:
            # Load from config file
            with open(args.backtest_config) as f:
                config = json.load(f)
            git_references = []
            for item in config:
                override = item.get("algorithm_definition_override")
                metadata = copy.deepcopy(item.get("algorithm_definition_override_metadata") or {})
                reason = item.get("algorithm_definition_override_reason")
                if override is not None:
                    metadata.setdefault("reasons", []).append(
                        reason or f"Loaded inline from backtest config: {args.backtest_config}"
                    )
                git_references.append((item["git_reference"], override, metadata or None))
        else:
            # Build from command line arguments
            git_references = []
            overrides = args.algorithm_overrides or []
            override_reasons = args.algorithm_override_reasons or []

            # Smart padding logic and validation
            if override_reasons and not overrides:
                import sys

                print("Error: --algorithm-override-reason requires --algorithm-override.", file=sys.stderr)
                sys.exit(2)
            if len(overrides) == 1 and len(args.git_references) > 1:
                logger.info(
                    f"Single algorithm override provided for {len(args.git_references)} git references. Applying the same override to all references: {overrides[0]}"
                )
                # Pad with the single override instead of None
                while len(overrides) < len(args.git_references):
                    overrides.append(overrides[0])
                if len(override_reasons) == 1:
                    while len(override_reasons) < len(args.git_references):
                        override_reasons.append(override_reasons[0])
                elif len(override_reasons) > 1 and len(override_reasons) != len(args.git_references):
                    import sys

                    print(
                        f"Error: {len(override_reasons)} algorithm override reasons provided but {len(args.git_references)} git references specified. Numbers don't match.",
                        file=sys.stderr,
                    )
                    sys.exit(2)
                else:
                    while len(override_reasons) < len(args.git_references):
                        override_reasons.append(None)
            elif len(overrides) > 1 and len(overrides) != len(args.git_references):
                # Multiple overrides provided but count doesn't match git references - fail
                import sys

                print(
                    f"Error: {len(overrides)} algorithm overrides provided but {len(args.git_references)} git references specified. Numbers don't match.",
                    file=sys.stderr,
                )
                sys.exit(2)
            elif len(override_reasons) > 1 and len(override_reasons) != len(args.git_references):
                import sys

                print(
                    f"Error: {len(override_reasons)} algorithm override reasons provided but {len(args.git_references)} git references specified. Numbers don't match.",
                    file=sys.stderr,
                )
                sys.exit(2)
            else:
                # Either no overrides, or exact match, or single git ref - use original padding logic
                while len(overrides) < len(args.git_references):
                    overrides.append(None)
                while len(override_reasons) < len(args.git_references):
                    override_reasons.append(None)

            for i, git_ref in enumerate(args.git_references):
                override = None
                override_metadata = None
                if i < len(overrides) and overrides[i]:
                    with open(overrides[i]) as f:
                        override = json.load(f)
                    override_metadata = build_algorithm_override_metadata(
                        override,
                        files=[str(Path(overrides[i]).resolve())],
                        reasons=[override_reasons[i] or f"Loaded from --algorithm-override {overrides[i]}"],
                    )
                    logger.info(f"Applied algorithm override from {overrides[i]} to git reference {git_ref}")
                else:
                    logger.info(f"No algorithm override applied to git reference {git_ref}")
                git_references.append((git_ref, override, override_metadata))

        # Parse JVM options
        jvm_options = None
        if args.extra_jvm_args:
            jvm_options = [arg.strip() for arg in args.extra_jvm_args.split(",")]

        remote_mode = bool(args.sagemaker or args.sagemaker_config)
        if args.prewarm_instance_count is not None:
            if args.prewarm_instance_count <= 0:
                raise ValueError("--prewarm-instance-count must be a positive integer")
            if not args.prewarm_encode_cache:
                raise ValueError("--prewarm-instance-count requires --prewarm")
        if args.prewarm_instance_type and not args.prewarm_encode_cache:
            raise ValueError("--prewarm-instance-type requires --prewarm")
        if args.prewarm_encode_cache:
            if not remote_mode:
                raise ValueError("--prewarm requires SageMaker execution")
            if not args.cache_base_dir:
                raise ValueError("--prewarm requires --cache")
            if not args.cache_base_dir.startswith("s3://"):
                raise ValueError("--prewarm requires an s3:// --cache path")
            if args.cache_refresh:
                raise ValueError("--prewarm is not supported with --cache-refresh")

        # Apply perf-test benchmark sizing pins into algo overrides.
        if args.performance_test_samples is not None or args.performance_test_sample_pool_size is not None:
            updated_git_references = []
            for ref, override, metadata in git_references:
                next_override = apply_performance_test_sample_pool_size_override(
                    apply_performance_test_samples_override(override, args.performance_test_samples),
                    args.performance_test_sample_pool_size,
                )
                next_metadata = copy.deepcopy(metadata) if metadata else {}
                next_metadata.setdefault("reasons", []).append(
                    "CLI performance-test sizing options generated a Hotvect execution-parameter override."
                )
                fields = []
                if args.performance_test_samples is not None:
                    fields.append("hotvect_execution_parameters.performance-test.samples")
                if args.performance_test_sample_pool_size is not None:
                    fields.append("hotvect_execution_parameters.performance-test.sample_pool_size")
                next_metadata.setdefault("fields", []).extend(fields)
                updated_git_references.append((ref, next_override, next_metadata))
            git_references = updated_git_references

        # Resolve SageMaker training job definition (template optional)
        sagemaker_training_job_definition = None
        sagemaker_cli_job_overrides = None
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

            # Backtest sets TrainingImage per git ref inside the pipeline execution. Allow missing here.
            base_training_image = resolve_training_image(
                cli_training_image=args.training_image,
                algorithm_definition=None,
                template_job_def=template_job_def,
            )

            sagemaker_training_job_definition = build_training_job_definition(
                template_job_def=template_job_def,
                training_job_name=args.sagemaker_job_prefix,
                role_arn=args.role_arn,
                s3_output_base=args.s3_output_base,
                instance_type=args.instance_type,
                volume_gb=args.volume_gb,
                max_runtime_seconds=args.max_runtime_seconds,
                training_image=base_training_image,
                require_training_image=False if base_training_image is None else True,
            )
            sagemaker_cli_job_overrides = build_cli_sagemaker_job_overrides(
                role_arn=args.role_arn,
                s3_output_base=args.s3_output_base,
                instance_type=args.instance_type,
                volume_gb=args.volume_gb,
                max_runtime_seconds=args.max_runtime_seconds,
                training_image=args.training_image,
            )

        # Validate base dirs
        if not args.output_base_dir:
            import sys

            print(
                f"Error: --output-base-dir is required (or set directories.output_base_dir in {hv_config.get_config_path()})",
                file=sys.stderr,
            )
            sys.exit(2)
        if not args.scratch_dir:
            import sys

            print(
                f"Error: --scratch-dir is required (or set directories.scratch_dir in {hv_config.get_config_path()})",
                file=sys.stderr,
            )
            sys.exit(2)

        # Validate data-base-dir requirement for local execution
        if not sagemaker_training_job_definition and not args.data_base_dir:
            import sys

            print(
                "Error: --data-base-dir is required for local execution "
                f"(or set directories.data_base_dir in {hv_config.get_config_path()})",
                file=sys.stderr,
            )
            sys.exit(2)

        # For SageMaker mode, use placeholder if data_base_dir not provided
        if remote_mode and not args.data_base_dir:
            args.data_base_dir = args.scratch_dir  # placeholder; remote uses channels

        # Parse the training cutoff
        from hotvect.input_revisions import parse_time

        training_cutoff_time = parse_time(args.training_cutoff_time)

        logger.info(f"Starting backtest with {len(git_references)} git references")
        logger.info(f"Git references: {[ref[0] for ref in git_references]}")
        logger.info(f"SageMaker mode: {'enabled' if remote_mode else 'disabled'}")

        # Use the existing run_backtest_on_git_references function which has proper job naming
        from hotvect.offline.task import resolve_composed_algorithm_source

        algorithm_source = resolve_composed_algorithm_source(
            composition_path=Path(args.composition) if args.composition else None,
            ems_slot=args.ems_slot,
            ems_state_path=Path(args.ems_state) if args.ems_state else None,
            assignment_key_json_pointer=args.assignment_key_json_pointer,
            domain_model_jars=tuple(Path(path) for path in args.domain_model_jar),
            ems_history_path=Path(args.ems_history) if args.ems_history else None,
            request_time_json_pointer=args.request_time_json_pointer,
            debug_data_json_pointer=args.debug_data_json_pointer,
            parameter_store=args.parameter_store,
        )
        results = run_backtest_on_git_references(
            algo_repo_url=args.algo_repo_url,
            algo_git_references=git_references,
            data_base_dir=args.data_base_dir,
            output_base_dir=args.output_base_dir,
            hyperparameter_base_dir=args.scratch_dir,
            evaluation_function=standard_evaluation,
            training_cutoff_time=training_cutoff_time,
            number_of_runs=args.number_of_runs,
            jvm_options=jvm_options,
            sagemaker_training_job_definition=sagemaker_training_job_definition,
            sagemaker_cli_job_overrides=sagemaker_cli_job_overrides,
            role_arn_to_assume=args.assume_role_arn,
            training_image_override=args.training_image,
            clean=args.clean,
            system_performance_test=not args.no_performance_test,
            auto_attach_data_default_s3_base=args.auto_attach_data_default_s3_base,
            auto_attach_data_environment=args.auto_attach_data_environment,
            cache_base_dir=args.cache_base_dir,
            cache_scope=args.cache_scope,
            cache_refresh=args.cache_refresh,
            training_options=training_options,
            additional_jars=args.domain_model_jar if algorithm_source is None else None,
            algorithm_source=algorithm_source,
            outcome_evaluation=common.outcome_evaluation(args),
            prewarm_encode_cache=args.prewarm_encode_cache,
            prewarm_instance_count=args.prewarm_instance_count,
            prewarm_instance_type=args.prewarm_instance_type,
        )

        # Display results
        if sagemaker_training_job_definition:
            has_errors = self._log_backtest_results(results, remote_mode=True)
            if has_errors:
                logger.error("Backtest execution failed")
                raise SystemExit(1)
            logger.info("SageMaker jobs submitted successfully!")
            manifest_path, status_path = _write_remote_backtest_submission_files(args.output_base_dir, results)
            logger.info("Backtest submission metadata dir: %s", manifest_path.parent)
            logger.info("Backtest submission manifest: %s", manifest_path)
            logger.info("Backtest submission status: %s", status_path)
        else:
            has_errors = self._log_backtest_results(results, remote_mode=False)
            if has_errors:
                logger.error("Backtest execution failed")
                raise SystemExit(1)
            logger.info("Local backtest completed!")

        logger.info("Backtest execution completed")
