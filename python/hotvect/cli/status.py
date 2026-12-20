"""Read SageMaker job progress from the CLI."""

import argparse
import json
import math
import time
from datetime import datetime, timezone
from typing import Any

from hotvect.cli import common
from hotvect.cli.common import BaseCommand
from hotvect.sagemaker.parallel_oneshot import create_session
from hotvect.sagemaker.status import (
    SageMakerStatusReader,
    jobs_are_terminal,
    jobs_have_failed,
    load_backtest_submission_job_names,
    merge_previous_progress,
)


class StatusCommand(BaseCommand):
    def get_name(self) -> str:
        return "status"

    def get_help(self) -> str:
        return "Monitor remote Hotvect execution"

    def get_description(self) -> str:
        return (
            "Read SageMaker lifecycle state and structured HOTVECT_STATUS events from CloudWatch. "
            "Ordinary job output is not parsed."
        )

    @staticmethod
    def _add_common_arguments(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--follow", action="store_true", help="Poll until every selected job is terminal")
        parser.add_argument(
            "--poll-seconds",
            type=float,
            default=15.0,
            help="Polling interval used with --follow (default: 15)",
        )
        parser.add_argument(
            "--output",
            choices=("human", "json"),
            default="human",
            help="Output format (default: human)",
        )
        parser.add_argument("--region", help="AWS region (default: standard AWS configuration)")
        parser.add_argument("--assume-role-arn", help="AWS role ARN to assume")

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        subparsers = parser.add_subparsers(dest="status_command", required=True, metavar="<status-command>")

        sagemaker_parser = subparsers.add_parser(
            "sagemaker",
            help="Show status for one SageMaker training job",
        )
        sagemaker_parser.add_argument("--job-name", required=True, help="SageMaker training job name")
        self._add_common_arguments(sagemaker_parser)

        backtest_parser = subparsers.add_parser(
            "backtest",
            help="Show status for every job in a backtest submission",
        )
        backtest_parser.add_argument(
            "--submission",
            required=True,
            help="Path to backtest_submission_manifest.json",
        )
        self._add_common_arguments(backtest_parser)

    def execute(self, args: argparse.Namespace) -> None:
        if args.follow and args.output == "json":
            common._exit_cli_usage_error("--output json cannot be combined with --follow")
        if not math.isfinite(args.poll_seconds) or args.poll_seconds <= 0:
            common._exit_cli_usage_error("--poll-seconds must be a positive finite number")
        if args.output == "json":
            common._route_cli_logs_to_stderr()

        if args.status_command == "sagemaker":
            job_names = [args.job_name]
        elif args.status_command == "backtest":
            job_names = load_backtest_submission_job_names(args.submission)
        else:
            raise AssertionError(f"Unknown status command: {args.status_command}")

        session = create_session(args.assume_role_arn)
        reader = SageMakerStatusReader(session=session, region_name=args.region)
        previous_by_job: dict[str, dict[str, Any]] = {}

        while True:
            jobs: list[dict[str, Any]] = []
            for job_name in job_names:
                previous = previous_by_job.get(job_name)
                progress_start_time_ms = previous["progress_log_timestamp_ms"] if previous is not None else None
                current = reader.read_job(job_name, progress_start_time_ms=progress_start_time_ms)
                current = merge_previous_progress(current, previous)
                previous_by_job[job_name] = current
                jobs.append(current)

            payload = {
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "jobs": jobs,
            }
            self._print_payload(payload, output=args.output)

            if not args.follow or jobs_are_terminal(jobs):
                if jobs_have_failed(jobs):
                    raise SystemExit(1)
                return
            time.sleep(args.poll_seconds)

    @staticmethod
    def _print_payload(payload: dict[str, Any], *, output: str) -> None:
        if output == "json":
            print(json.dumps(payload, indent=2, sort_keys=True))
            return

        print(f"Checked {payload['checked_at']}")
        for job in payload["jobs"]:
            parts = [job["training_job_status"], job["training_job_name"]]
            progress = job["progress"]
            if progress is not None:
                parts.append(f"stage={progress['stage']}")
                parts.append(f"event={progress['event_type']}")
                records_processed = progress.get("records_processed")
                if records_processed is not None:
                    parts.append(f"records={records_processed}")
                throughput = progress.get("throughput")
                if throughput is not None:
                    parts.append(f"records_per_second={throughput}")
                parts.append(f"updated_at={progress['updated_at']}")
            else:
                parts.append("status_event=none")
            if job["failure_reason"]:
                parts.append(f"failure_reason={job['failure_reason']}")
            print("  ".join(parts))
