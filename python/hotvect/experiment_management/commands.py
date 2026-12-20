"""`hv exp` command implementations."""

from __future__ import annotations

import argparse
import json
import os
import sys
import zipfile
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any
from urllib.parse import quote

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from hotvect.experiment_management import (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    DEFAULT_READ_TIMEOUT_SECONDS,
    CommandTokenProvider,
    ExperimentManagementClient,
    TokenProviderAuth,
)
from hotvect.experiment_management.algorithm_definitions import jar_definitions, tick_owned
from hotvect.experiment_management.approval import (
    NativeMutation,
    approval_review,
    get_approval_request,
    json_mutation,
    list_approval_requests,
    register_approval_arguments,
    submit_native_mutation,
)
from hotvect.experiment_management.hotvect_config import load_experiment_management_hotvect_config
from hotvect.experiment_management.mutations import (
    AlgorithmCreateInput,
    AlgorithmParameterCreateInput,
    ExperimentCreateInput,
)
from hotvect.experiment_management.online_results import OnlineEvaluationResultsStore
from hotvect.extra import config as hv_config
from hotvect.utils import MalformedAlgorithmException, get_boto_session_after_assuming_role, stream_output


def _resolve_timeout_seconds(value: Any, *, arg_name: str, default: float) -> float:
    if value is None:
        return float(default)
    resolved = float(value)
    if resolved <= 0:
        raise ValueError(f"{arg_name} must be > 0")
    return resolved


def _load_hotvect_config_from_args(args) -> dict[str, Any]:
    config_path = getattr(args, "config_path", None)
    if config_path:
        with hv_config.use_config_path(Path(config_path)):
            return hv_config.load_config()
    return hv_config.load_config()


@dataclass(frozen=True)
class _EmsConnection:
    url: str
    token_provider_command: str
    token_provider_ttl_seconds: float
    connect_timeout_seconds: float
    read_timeout_seconds: float


def _resolve_ems_connection_from_args(args) -> _EmsConnection:
    url = getattr(args, "url", None)
    token_provider_command = getattr(args, "token_provider_command", None)
    token_provider_ttl_ms = getattr(args, "token_provider_ttl_ms", None)
    connect_timeout_seconds = getattr(args, "connect_timeout_seconds", None)
    read_timeout_seconds = getattr(args, "read_timeout_seconds", None)
    if (url is None) ^ (token_provider_command is None):
        raise ValueError("Provide both --url and --token-provider-command, or omit both.")

    if url is not None and token_provider_command is not None:
        ttl_ms = int(3600_000 if token_provider_ttl_ms is None else token_provider_ttl_ms)
        if ttl_ms <= 0:
            raise ValueError("--token-provider-ttl-ms must be > 0")
        return _EmsConnection(
            url=str(url),
            token_provider_command=str(token_provider_command),
            token_provider_ttl_seconds=ttl_ms / 1000.0,
            connect_timeout_seconds=_resolve_timeout_seconds(
                connect_timeout_seconds,
                arg_name="--connect-timeout-seconds",
                default=DEFAULT_CONNECT_TIMEOUT_SECONDS,
            ),
            read_timeout_seconds=_resolve_timeout_seconds(
                read_timeout_seconds,
                arg_name="--read-timeout-seconds",
                default=DEFAULT_READ_TIMEOUT_SECONDS,
            ),
        )

    cfg: dict[str, Any] | None = _load_hotvect_config_from_args(args)
    em_cfg = load_experiment_management_hotvect_config(config=cfg)
    return _EmsConnection(
        url=em_cfg.url,
        token_provider_command=em_cfg.token_provider_command,
        token_provider_ttl_seconds=em_cfg.token_provider_ttl_ms / 1000.0,
        connect_timeout_seconds=_resolve_timeout_seconds(
            connect_timeout_seconds,
            arg_name="--connect-timeout-seconds",
            default=em_cfg.connect_timeout_seconds,
        ),
        read_timeout_seconds=_resolve_timeout_seconds(
            read_timeout_seconds,
            arg_name="--read-timeout-seconds",
            default=em_cfg.read_timeout_seconds,
        ),
    )


def _create_client_from_args(args) -> ExperimentManagementClient:
    connection = _resolve_ems_connection_from_args(args)
    provider = CommandTokenProvider(
        command=connection.token_provider_command,
        ttl_seconds=connection.token_provider_ttl_seconds,
    )
    auth = TokenProviderAuth(provider)
    return ExperimentManagementClient(
        base_url=connection.url,
        auth=auth,
        connect_timeout=connection.connect_timeout_seconds,
        read_timeout=connection.read_timeout_seconds,
    )


def _export_snapshot_from_args(args) -> None:
    connection = _resolve_ems_connection_from_args(args)
    token_provider = CommandTokenProvider(
        command=connection.token_provider_command,
        ttl_seconds=connection.token_provider_ttl_seconds,
    )
    bearer_token = token_provider()

    from hotvect.hotvectjar import HOTVECT_JAR_PATH

    output = Path(str(args.output)).expanduser()
    command = [
        "java",
        "-cp",
        str(HOTVECT_JAR_PATH),
        "com.hotvect.offlineutils.commandline.Main",
        "ems-snapshot-export",
        "--root-slot",
        str(args.root_slot),
        "--output",
        str(output),
        "--ems-uri",
        connection.url,
        "--ems-connect-timeout-seconds",
        str(connection.connect_timeout_seconds),
        "--ems-read-timeout-seconds",
        str(connection.read_timeout_seconds),
    ]
    for domain_model_jar in getattr(args, "domain_model_jar", []):
        command.extend(["--domain-model-jar", str(domain_model_jar)])

    child_environment = os.environ.copy()
    child_environment["HOTVECT_EMS_BEARER_TOKEN"] = bearer_token
    stream_output(command, sys.stdout.write, env=child_environment)
    print(
        json.dumps(
            {
                "ok": True,
                "root_slot": str(args.root_slot),
                "output": str(output),
            },
            indent=2,
        )
    )


def _resolve_slot_name_for_experiment_id(client: ExperimentManagementClient, *, experiment_id: int) -> str:
    slots = client.get_slots()
    for slot in slots:
        for experiment in client.get_experiments(slot.name):
            if experiment.experiment_id == int(experiment_id):
                return slot.name
    raise ValueError(f"Experiment id not found in any slot: {int(experiment_id)}")


def _resolve_slot_name_for_variant_id(client: ExperimentManagementClient, *, variant_id: int) -> str:
    slots = client.get_slots()
    for slot in slots:
        variants = client.get_variants(slot.name)
        if any(int(variant.variant_id) == int(variant_id) for variant in variants):
            return slot.name
    raise ValueError(f"Variant id not found in any slot: {int(variant_id)}")


def _path_component(value: str | int) -> str:
    return quote(str(value), safe="")


def _load_spec(path: Path, model_type: Any) -> Any:
    return model_type.model_validate_json(path.read_text(encoding="utf-8"))


def _print_json(value: dict[str, Any]) -> None:
    print(json.dumps(value, indent=2))


def _backfill_definitions(client: ExperimentManagementClient, args) -> int:
    s3 = boto3.client("s3")
    recorded, legacy, unreadable = [], [], []
    for record in client.get_algorithms():
        name, version = record.algorithm_name, record.algorithm_version
        identity = f"{name}@{version}"
        try:
            definitions = jar_definitions(
                record.absolute_s3_jar_path, algorithm_name=name, algorithm_version=version, s3=s3
            )
        except (
            BotoCoreError,
            ClientError,
            OSError,
            zipfile.BadZipFile,
            ValueError,
            MalformedAlgorithmException,
        ) as error:
            unreadable.append({"algorithm": identity, "jar": record.absolute_s3_jar_path, "error": str(error)})
            continue
        if not tick_owned(definitions[name]):
            legacy.append(identity)
        elif client.get_algorithm_definitions(name, version) == definitions:
            continue
        elif args.dry_run:
            recorded.append({"algorithm": identity})
        else:
            mutation = json_mutation(
                method="PUT",
                target=f"/algorithms/{_path_component(name)}/{_path_component(version)}/definitions",
                payload={"definitions": definitions},
                reason=str(args.reason),
            )
            recorded.append({"algorithm": identity, **submit_native_mutation(client, mutation)})
    _print_json(
        {"ok": not unreadable, "dry_run": args.dry_run, "v12": recorded, "legacy": legacy, "unreadable": unreadable}
    )
    return 1 if unreadable else 0


def _experiments_for_slot(client: ExperimentManagementClient, *, slot_name: str) -> list[dict[str, Any]]:
    experiments = client.get_experiments(slot_name)
    return [{"slot_name": slot_name, "experiment": e.model_dump(mode="json")} for e in experiments]


def _experiment_id_for_rampup_log(log: Any) -> int | None:
    experiment_id = getattr(log, "experiment_id", None)
    if experiment_id is not None:
        return int(experiment_id)
    experiment = getattr(log, "experiment", None)
    if experiment is None:
        return None
    return getattr(experiment, "experiment_id", None)


def _validate_analysis_date(value: str) -> str:
    try:
        return date.fromisoformat(value).isoformat()
    except ValueError as exc:
        raise ValueError(f"Invalid analysis date {value!r}; expected YYYY-MM-DD") from exc


def _resolve_online_results_s3_base_prefix_from_args(
    args,
    *,
    client: ExperimentManagementClient | None = None,
    experiment_id: int,
) -> str:
    s3_base_prefix = str(getattr(args, "s3_base_prefix", "") or "").strip()
    if s3_base_prefix:
        return s3_base_prefix

    cfg = _load_hotvect_config_from_args(args)
    em_cfg = load_experiment_management_hotvect_config(config=cfg)
    slot_name = _resolve_slot_name_for_experiment_id(
        client or _create_client_from_args(args),
        experiment_id=experiment_id,
    )
    resolved = (em_cfg.online_results_s3_base_prefixes_by_slot or {}).get(slot_name)
    if resolved:
        return resolved
    raise ValueError(
        "Config missing "
        f"'experiment_management.online_results.slots.{slot_name}.s3_base_prefix' for experiment results."
    )


def _create_online_results_store_from_args(
    args,
    *,
    client: ExperimentManagementClient | None = None,
    experiment_id: int,
) -> OnlineEvaluationResultsStore:
    role_arn = str(getattr(args, "role_arn", "") or "").strip()
    s3_base_prefix = _resolve_online_results_s3_base_prefix_from_args(
        args,
        client=client,
        experiment_id=experiment_id,
    )
    session = get_boto_session_after_assuming_role(role_arn) if role_arn else boto3.Session()
    return OnlineEvaluationResultsStore(s3_client=session.client("s3"), s3_base_prefix=s3_base_prefix)


def _resolve_online_results_root_from_args(args) -> Path:
    output_base_dir = str(getattr(args, "output_base_dir", "") or "").strip()
    if output_base_dir:
        base_dir = Path(output_base_dir).expanduser()
    else:
        cfg = _load_hotvect_config_from_args(args)
        directories = cfg.get("directories") if isinstance(cfg, dict) else None
        if not isinstance(directories, dict):
            raise ValueError("Config missing 'directories' object")
        resolved_output_base_dir = directories.get("output_base_dir")
        if not isinstance(resolved_output_base_dir, str) or not resolved_output_base_dir:
            raise ValueError("Config missing 'directories.output_base_dir'")
        base_dir = Path(resolved_output_base_dir).expanduser()
    return base_dir / "meta" / "online-evaluation-results"


class ExperimentCommand:
    @classmethod
    def register_parser(cls, parser: Any) -> Any:
        parser.add_argument(
            "--config-path",
            type=Path,
            default=argparse.SUPPRESS,  # Preserve the root selector when this option is omitted.
            help="Path to Hotvect config JSON (default: ~/.hotvect/config.json)",
        )
        parser.add_argument(
            "--url",
            default=None,
            help="Override experiment-management base URL (requires --token-provider-command).",
        )
        parser.add_argument(
            "--token-provider-command",
            default=None,
            help="Override token provider command that prints a bearer token (requires --url).",
        )
        parser.add_argument(
            "--token-provider-ttl-ms",
            type=int,
            default=3600_000,
            help="Token cache TTL in ms when using --token-provider-command (default: 3600000).",
        )
        parser.add_argument(
            "--connect-timeout-seconds",
            type=float,
            default=None,
            help="Override EMS connect timeout in seconds (default from config or client default).",
        )
        parser.add_argument(
            "--read-timeout-seconds",
            type=float,
            default=None,
            help="Override EMS read timeout in seconds (default from config or client default).",
        )

        top = parser.add_subparsers(dest="subcommand", required=True, metavar="<subcommand>")

        snapshot = top.add_parser("snapshot", help="Capture a reusable active EMS state snapshot")
        snapshot_sub = snapshot.add_subparsers(dest="snapshot_subcommand", required=True, metavar="<subcommand>")
        snapshot_export = snapshot_sub.add_parser(
            "export",
            help="Capture every active slot reachable from one prediction root",
        )
        snapshot_export.add_argument("--root-slot", required=True, help="Root EMS slot to capture")
        snapshot_export.add_argument("--output", required=True, help="New snapshot JSON file to create")
        snapshot_export.add_argument(
            "--domain-model-jar",
            action="append",
            default=[],
            help="JAR containing domain-model classes shared by captured artifacts (repeatable)",
        )

        history = top.add_parser("history", help="Export reusable historical EMS configuration")
        history_sub = history.add_subparsers(dest="history_subcommand", required=True)
        history_export = history_sub.add_parser("export", help="Export historical compositions over HTTP")
        history_export.add_argument("--root-slot", required=True)
        history_export.add_argument(
            "--from",
            dest="history_from",
            required=True,
            help="Inclusive start: ISO date (UTC midnight) or timestamp with offset",
        )
        history_export.add_argument(
            "--through",
            required=True,
            help="Exclusive end: ISO date (UTC midnight) or timestamp with offset; exports [from, through)",
        )
        history_export.add_argument("--output", required=True, help="New local EMS history JSON file")
        history_export.add_argument(
            "--algorithm-jar",
            action="append",
            default=[],
            help="Candidate JAR whose dependencies must also be exported (repeatable)",
        )
        history_export.add_argument("--algorithm-name", help="Candidate root algorithm name")
        history_export.add_argument("--algorithm-override", help="Candidate definition override JSON")

        slot = top.add_parser("slot", help="Slot operations")
        slot_sub = slot.add_subparsers(dest="slot_subcommand", required=True, metavar="<subcommand>")
        slot_sub.add_parser("list", help="List slots")
        slot_get = slot_sub.add_parser("get", help="Get default variant + active experiments for a slot")
        slot_get.add_argument("--slot-name", required=True)

        experiment = top.add_parser("experiment", help="Experiment operations")
        exp_sub = experiment.add_subparsers(dest="experiment_subcommand", required=True, metavar="<subcommand>")

        exp_list = exp_sub.add_parser("list", help="List experiments")
        exp_list.add_argument("--slot-name", default="", help="Optional slot name")

        exp_get = exp_sub.add_parser("get", help="Get experiment by id")
        exp_get.add_argument("--experiment-id", type=int, required=True)

        exp_rampup = exp_sub.add_parser("rampup-log", help="Get experiment ramp-up log")
        exp_rampup.add_argument("--experiment-id", type=int, required=True)

        exp_create = exp_sub.add_parser("create", help="Create an experiment (approval required when enabled)")
        exp_create.add_argument("--slot-name", required=True)
        exp_create.add_argument("--spec-file", type=Path, required=True, help="Experiment definition JSON file")
        exp_create.add_argument("--reason", required=True, help="Reason recorded for the approval request")

        exp_ramp_up = exp_sub.add_parser("ramp-up", help="Set ramp-up percentage (approval required when enabled)")
        exp_ramp_up.add_argument("--experiment-id", type=int, required=True)
        exp_ramp_up.add_argument("--percentage", type=int, required=True)
        exp_ramp_up.add_argument("--reason", required=True, help="Reason recorded for the approval request")

        exp_terminate = exp_sub.add_parser("terminate", help="Terminate an experiment (approval required when enabled)")
        exp_terminate.add_argument("--experiment-id", type=int, required=True)
        exp_terminate.add_argument("--reason", required=True, help="Reason recorded for the approval request")

        exp_results = exp_sub.add_parser("results", help="Online evaluation result operations")
        exp_results_sub = exp_results.add_subparsers(
            dest="experiment_results_subcommand", required=True, metavar="<subcommand>"
        )

        exp_results_list = exp_results_sub.add_parser("list", help="List available analysis dates from online results")
        exp_results_list.add_argument("--experiment-id", type=int, required=True)
        exp_results_list.add_argument(
            "--s3-base-prefix",
            default="",
            help="Override S3 base prefix for online evaluation results",
        )
        exp_results_list.add_argument("--role-arn", default="", help="AWS role ARN to assume for S3 access")

        exp_results_show = exp_results_sub.add_parser("show", help="Stream one online result partition to stdout")
        exp_results_show.add_argument("--experiment-id", type=int, required=True)
        exp_results_show.add_argument("--analysis-date", required=True, help="Analysis date in YYYY-MM-DD format")
        exp_results_show.add_argument(
            "--s3-base-prefix",
            default="",
            help="Override S3 base prefix for online evaluation results",
        )
        exp_results_show.add_argument("--role-arn", default="", help="AWS role ARN to assume for S3 access")

        exp_results_download = exp_results_sub.add_parser(
            "download",
            help="Download online result partitions into output-base-dir/meta/online-evaluation-results",
        )
        exp_results_download.add_argument("--experiment-id", type=int, required=True)
        exp_results_download.add_argument(
            "--analysis-date",
            default="",
            help="Optional analysis date in YYYY-MM-DD format; if omitted, download all available dates",
        )
        exp_results_download.add_argument(
            "--output-base-dir",
            default="",
            help="Optional output base dir; defaults to directories.output_base_dir from config",
        )
        exp_results_download.add_argument(
            "--s3-base-prefix",
            default="",
            help="Override S3 base prefix for online evaluation results",
        )
        exp_results_download.add_argument("--role-arn", default="", help="AWS role ARN to assume for S3 access")

        default_variant = top.add_parser("default-variant", help="Default-variant operations")
        dv_sub = default_variant.add_subparsers(
            dest="default_variant_subcommand", required=True, metavar="<subcommand>"
        )
        dv_list = dv_sub.add_parser("list", help="List default variants by slot")
        dv_list.add_argument("--slot-name", default="", help="Optional slot name")

        algorithm = top.add_parser("algorithm", help="Algorithm operations")
        algo_sub = algorithm.add_subparsers(dest="algorithm_subcommand", required=True, metavar="<subcommand>")

        from hotvect.experiment_management.algorithm_operations import register_parsers

        register_parsers(algo_sub)

        algo_list = algo_sub.add_parser("list", help="List algorithms")
        algo_list.add_argument("--slot-name", default="", help="Optional slot name")

        algo_list_active = algo_sub.add_parser("list-active", help="List active algorithms")
        algo_list_active.add_argument("--slot-name", default="", help="Optional slot name")

        algo_list_in_use = algo_sub.add_parser(
            "list-in-use",
            help="List algorithms currently in use (default variants + active experiments)",
        )
        algo_list_in_use.add_argument("--slot-name", default="", help="Optional slot name")

        algo_get = algo_sub.add_parser("get", help="Get algorithm by name/version")
        algo_get.add_argument("--algorithm-name", required=True)
        algo_get.add_argument("--algorithm-version", required=True)

        algo_create = algo_sub.add_parser("create", help="Create an algorithm (approval required when enabled)")
        algo_create.add_argument("--spec-file", type=Path, required=True, help="Algorithm registration JSON file")
        algo_create.add_argument("--reason", required=True, help="Reason recorded for the approval request")

        algo_backfill = algo_sub.add_parser(
            "backfill-definitions",
            help="Record JAR definitions for v12 algorithms whose EMS definitions are missing or differ "
            "(approval required when enabled)",
        )
        algo_backfill.add_argument("--dry-run", action="store_true", help="List what would be recorded; write nothing")
        algo_backfill.add_argument("--reason", required=True, help="Reason recorded for each approval request")

        algo_state = algo_sub.add_parser("state", help="Set algorithm state (approval required when enabled)")
        algo_state.add_argument("--algorithm-name", required=True)
        algo_state.add_argument("--algorithm-version", required=True)
        algo_state.add_argument("--state", choices=("ACTIVE", "INACTIVE"), required=True)
        algo_state.add_argument("--reason", required=True, help="Reason recorded for the approval request")

        algo_promote = algo_sub.add_parser("promote", help="Promote an algorithm (approval required when enabled)")
        algo_promote.add_argument("--slot-name", required=True)
        algo_promote.add_argument("--algorithm-name", required=True)
        algo_promote.add_argument("--algorithm-version", required=True)
        algo_promote.add_argument("--reason", required=True, help="Reason recorded for the approval request")

        algo_param = algo_sub.add_parser("parameter", help="Algorithm parameter operations")
        algo_param_sub = algo_param.add_subparsers(dest="algorithm_parameter_subcommand", required=True)

        algo_param_list = algo_param_sub.add_parser("list", help="List algorithm parameters for an algorithm")
        algo_param_list.add_argument("--algorithm-name", required=True)
        algo_param_list.add_argument("--algorithm-version", required=True)

        algo_param_get = algo_param_sub.add_parser("get", help="Get algorithm parameter by id")
        algo_param_get.add_argument("--algorithm-parameter-id", required=True)

        algo_param_create = algo_param_sub.add_parser(
            "create", help="Register a parameter (approval required when enabled)"
        )
        algo_param_create.add_argument("--spec-file", type=Path, required=True, help="Parameter registration JSON file")
        algo_param_create.add_argument("--reason", required=True, help="Reason recorded for the approval request")

        variant = top.add_parser("variant", help="Variant operations")
        variant_sub = variant.add_subparsers(dest="variant_subcommand", required=True, metavar="<subcommand>")
        variant_algorithm = variant_sub.add_parser(
            "algorithm", help="Change a variant's algorithm (approval required when enabled)"
        )
        variant_algorithm.add_argument("--variant-id", type=int, required=True)
        variant_algorithm.add_argument("--algorithm-name", required=True)
        variant_algorithm.add_argument("--algorithm-version", required=True)
        variant_algorithm.add_argument("--reason", required=True, help="Reason recorded for the approval request")

        forced_assignment = top.add_parser("forced-assignment", help="Forced-assignment operations")
        forced_assignment_sub = forced_assignment.add_subparsers(
            dest="forced_assignment_subcommand", required=True, metavar="<operation>"
        )
        forced_assignment_set = forced_assignment_sub.add_parser(
            "set", help="Set a forced assignment (approval required when enabled)"
        )
        forced_assignment_set.add_argument("--slot-name", required=True)
        forced_assignment_set.add_argument("--user-id", required=True)
        forced_assignment_set.add_argument("--variant-id", type=int, required=True)
        forced_assignment_set.add_argument("--reason", required=True, help="Reason recorded for the approval request")
        forced_assignment_delete = forced_assignment_sub.add_parser(
            "delete", help="Delete a forced assignment (approval required when enabled)"
        )
        forced_assignment_delete.add_argument("--slot-name", required=True)
        forced_assignment_delete.add_argument("--user-id", required=True)
        forced_assignment_delete.add_argument(
            "--reason", required=True, help="Reason recorded for the approval request"
        )

        register_approval_arguments(top)

        return parser

    def execute(self, args: Any) -> int:
        if args.subcommand == "approval":
            if args.approval_subcommand == "list":
                _print_json(
                    {
                        "ok": True,
                        "approvals": list_approval_requests(_create_client_from_args(args), since=args.since),
                    }
                )
                return 0
            if args.approval_subcommand == "get":
                client = _create_client_from_args(args)
                _print_json({"ok": True, "approval": approval_review(get_approval_request(client, args.approval_id))})
                return 0
            raise ValueError(f"Unknown approval subcommand: {args.approval_subcommand}")
        if args.subcommand == "algorithm" and args.algorithm_subcommand == "train":
            from hotvect.experiment_management.algorithm_operations import execute

            execute(args, _create_client_from_args(args))
            return 0

        if args.subcommand == "history":
            from hotvect.algorithm_definition_overrides import apply_algorithm_definition_override
            from hotvect.experiment_management.history import export_history
            from hotvect.input_revisions import parse_time
            from hotvect.training.invocation import aws_session
            from hotvect.utils import read_algorithm_definition_from_jar

            if bool(args.algorithm_jar) != bool(args.algorithm_name):
                raise ValueError("Candidate discovery requires --algorithm-jar and --algorithm-name")
            if args.algorithm_override and not args.algorithm_jar:
                raise ValueError("--algorithm-override requires a candidate JAR")
            override = json.loads(Path(args.algorithm_override).read_text()) if args.algorithm_override else None
            candidates = []
            for jar in args.algorithm_jar:
                definition = read_algorithm_definition_from_jar(args.algorithm_name, Path(jar))
                definition = apply_algorithm_definition_override(definition, override, offline=True)
                candidates.append(
                    (
                        {
                            "algorithm_name": definition["algorithm_name"],
                            "algorithm_version": definition["algorithm_version"],
                            "absolute_s3_jar_path": Path(jar).resolve().as_uri(),
                        },
                        definition,
                    )
                )
            export_history(
                _create_client_from_args(args),
                s3=aws_session().client("s3"),
                root_slot=args.root_slot,
                candidates=candidates,
                start=parse_time(args.history_from),
                through=parse_time(args.through),
                output=args.output,
            )
            print(json.dumps({"ok": True, "output": str(Path(args.output).resolve())}))
            return 0

        if args.subcommand == "snapshot":
            if args.snapshot_subcommand != "export":
                raise ValueError(f"Unknown snapshot subcommand: {args.snapshot_subcommand}")
            _export_snapshot_from_args(args)
            return 0

        if args.subcommand == "slot":
            client = _create_client_from_args(args)
            if args.slot_subcommand == "list":
                slots = client.get_slots()
                out = {"ok": True, "slots": [s.model_dump(mode="json") for s in slots]}
                print(json.dumps(out, indent=2))
                return 0

            if args.slot_subcommand == "get":
                info = client.get_default_variant_and_active_experiments(args.slot_name)
                out = {"ok": True, "active_info": info.model_dump(mode="json")}
                print(json.dumps(out, indent=2))
                return 0

            raise ValueError(f"Unknown slot subcommand: {args.slot_subcommand}")

        if args.subcommand == "experiment":
            if args.experiment_subcommand == "results":
                experiment_id = int(args.experiment_id)
                store = _create_online_results_store_from_args(args, experiment_id=experiment_id)

                if args.experiment_results_subcommand == "list":
                    out = {
                        "ok": True,
                        "experiment_id": experiment_id,
                        "s3_base_prefix": store.s3_base_prefix,
                        "analysis_dates": store.list_analysis_dates(experiment_id=experiment_id),
                    }
                    print(json.dumps(out, indent=2))
                    return 0

                if args.experiment_results_subcommand == "show":
                    analysis_date = _validate_analysis_date(str(args.analysis_date))
                    store.stream_analysis_date(
                        experiment_id=experiment_id,
                        analysis_date=analysis_date,
                        output_stream=sys.stdout.buffer,
                    )
                    return 0

                if args.experiment_results_subcommand == "download":
                    analysis_date_raw = str(getattr(args, "analysis_date", "") or "").strip()
                    analysis_date = _validate_analysis_date(analysis_date_raw) if analysis_date_raw else None
                    results_root = _resolve_online_results_root_from_args(args)
                    download_result = store.download_analysis_dates(
                        experiment_id=experiment_id,
                        experiment_root=results_root / f"experiment_id={experiment_id}",
                        analysis_date=analysis_date,
                    )
                    out = {
                        "ok": True,
                        "experiment_id": experiment_id,
                        "analysis_date": analysis_date,
                        "s3_base_prefix": store.s3_base_prefix,
                        "results_root": download_result["download_root"],
                        "manifest_path": download_result["manifest_path"],
                        "analysis_dates": download_result["analysis_dates"],
                    }
                    print(json.dumps(out, indent=2))
                    return 0

                raise ValueError(f"Unknown experiment results subcommand: {args.experiment_results_subcommand}")

            if args.experiment_subcommand == "create":
                experiment = _load_spec(args.spec_file, ExperimentCreateInput)
                mutation = json_mutation(
                    method="POST",
                    target=f"/slots/{_path_component(args.slot_name)}/experiments",
                    payload=experiment.model_dump(mode="json"),
                    reason=str(args.reason),
                )
                _print_json(submit_native_mutation(_create_client_from_args(args), mutation))
                return 0

            if args.experiment_subcommand == "ramp-up":
                if not 0 <= args.percentage <= 100:
                    raise ValueError("--percentage must be between 0 and 100.")
                client = _create_client_from_args(args)
                experiment_id = int(args.experiment_id)
                slot_name = _resolve_slot_name_for_experiment_id(client, experiment_id=experiment_id)
                mutation = json_mutation(
                    method="PATCH",
                    target=(f"/slots/{_path_component(slot_name)}/experiments/{experiment_id}/changeRampUpPercentage"),
                    payload={"new_ramp_up_percentage": int(args.percentage)},
                    reason=str(args.reason),
                )
                _print_json(submit_native_mutation(client, mutation))
                return 0

            if args.experiment_subcommand == "terminate":
                client = _create_client_from_args(args)
                experiment_id = int(args.experiment_id)
                slot_name = _resolve_slot_name_for_experiment_id(client, experiment_id=experiment_id)
                mutation = NativeMutation(
                    method="PUT",
                    target=f"/slots/{_path_component(slot_name)}/experiments/{experiment_id}/terminate",
                    body=b"",
                    reason=str(args.reason),
                )
                _print_json(submit_native_mutation(client, mutation))
                return 0

            client = _create_client_from_args(args)
            if args.experiment_subcommand == "list":
                slot_name = str(getattr(args, "slot_name", "") or "").strip()
                items: list[dict[str, Any]] = []
                if slot_name:
                    items.extend(_experiments_for_slot(client, slot_name=slot_name))
                else:
                    slots = client.get_slots()
                    for s in slots:
                        items.extend(_experiments_for_slot(client, slot_name=s.name))

                out = {"ok": True, "experiments": items}
                print(json.dumps(out, indent=2))
                return 0

            if args.experiment_subcommand == "get":
                experiment_id = int(args.experiment_id)
                slot_name = _resolve_slot_name_for_experiment_id(client, experiment_id=experiment_id)
                experiment = client.get_experiment(slot_name, experiment_id)
                out = {
                    "ok": True,
                    "slot_name": slot_name,
                    "experiment": experiment.model_dump(mode="json"),
                }
                print(json.dumps(out, indent=2))
                return 0

            if args.experiment_subcommand == "rampup-log":
                experiment_id = int(args.experiment_id)
                slot_name = _resolve_slot_name_for_experiment_id(client, experiment_id=experiment_id)
                logs = client.get_experiment_ramp_up_logs(slot_name)
                filtered = [log for log in logs if _experiment_id_for_rampup_log(log) == experiment_id]
                out = {
                    "ok": True,
                    "slot_name": slot_name,
                    "experiment_id": experiment_id,
                    "experiment_ramp_up_log": [log.model_dump(mode="json") for log in filtered],
                }
                print(json.dumps(out, indent=2))
                return 0

            raise ValueError(f"Unknown experiment subcommand: {args.experiment_subcommand}")

        if args.subcommand == "default-variant":
            client = _create_client_from_args(args)
            if args.default_variant_subcommand != "list":
                raise ValueError(f"Unknown default-variant subcommand: {args.default_variant_subcommand}")

            slot_name = str(getattr(args, "slot_name", "") or "").strip()
            defaults: list[dict[str, Any]] = []
            if slot_name:
                info = client.get_default_variant_and_active_experiments(slot_name)
                defaults.append(
                    {"slot_name": slot_name, "default_variant": info.default_variant.model_dump(mode="json")}
                )
            else:
                slots = client.get_slots()
                for s in slots:
                    info = client.get_default_variant_and_active_experiments(s.name)
                    defaults.append(
                        {"slot_name": s.name, "default_variant": info.default_variant.model_dump(mode="json")}
                    )

            out = {"ok": True, "default_variants": defaults}
            print(json.dumps(out, indent=2))
            return 0

        if args.subcommand == "variant":
            if args.variant_subcommand != "algorithm":
                raise ValueError("Unknown variant command")
            client = _create_client_from_args(args)
            variant_id = int(args.variant_id)
            slot_name = _resolve_slot_name_for_variant_id(client, variant_id=variant_id)
            mutation = json_mutation(
                method="PATCH",
                target=f"/slots/{_path_component(slot_name)}/variants/{variant_id}/updateAlgorithm",
                payload={
                    "algorithm_name": str(args.algorithm_name),
                    "algorithm_version": str(args.algorithm_version),
                },
                reason=str(args.reason),
            )
            _print_json(submit_native_mutation(client, mutation))
            return 0

        if args.subcommand == "forced-assignment":
            target = f"/slots/{_path_component(args.slot_name)}/userForcedAssignments/{_path_component(args.user_id)}"
            if args.forced_assignment_subcommand == "set":
                mutation = json_mutation(
                    method="PUT",
                    target=target,
                    payload={"variant_id": int(args.variant_id)},
                    reason=str(args.reason),
                )
                _print_json(submit_native_mutation(_create_client_from_args(args), mutation))
                return 0

            if args.forced_assignment_subcommand == "delete":
                mutation = NativeMutation(
                    method="DELETE",
                    target=target,
                    body=b"",
                    content_type="application/json",
                    reason=str(args.reason),
                )
                _print_json(submit_native_mutation(_create_client_from_args(args), mutation))
                return 0

            raise ValueError(f"Unknown forced-assignment subcommand: {args.forced_assignment_subcommand}")

        if args.subcommand == "algorithm":
            if args.algorithm_subcommand == "parameter" and args.algorithm_parameter_subcommand == "create":
                parameter = _load_spec(args.spec_file, AlgorithmParameterCreateInput)
                mutation = json_mutation(
                    method="POST",
                    target="/algorithm-parameters",
                    payload=parameter.model_dump(mode="json", exclude_none=True),
                    reason=str(args.reason),
                )
                _print_json(submit_native_mutation(_create_client_from_args(args), mutation))
                return 0
            if args.algorithm_subcommand == "create":
                algorithm = _load_spec(args.spec_file, AlgorithmCreateInput)
                definitions = jar_definitions(
                    algorithm.absolute_s3_jar_path,
                    algorithm_name=algorithm.algorithm_name,
                    algorithm_version=algorithm.algorithm_version,
                )
                mutation = json_mutation(
                    method="POST",
                    target="/algorithms",
                    payload={**algorithm.model_dump(mode="json", exclude_none=True), "definitions": definitions},
                    reason=str(args.reason),
                )
                _print_json(submit_native_mutation(_create_client_from_args(args), mutation))
                return 0

            if args.algorithm_subcommand == "backfill-definitions":
                return _backfill_definitions(_create_client_from_args(args), args)

            if args.algorithm_subcommand == "state":
                mutation = json_mutation(
                    method="PATCH",
                    target=(
                        f"/algorithms/{_path_component(args.algorithm_name)}/"
                        f"{_path_component(args.algorithm_version)}"
                    ),
                    payload={"state": str(args.state)},
                    reason=str(args.reason),
                )
                _print_json(submit_native_mutation(_create_client_from_args(args), mutation))
                return 0

            if args.algorithm_subcommand == "promote":
                mutation = json_mutation(
                    method="PUT",
                    target=(
                        f"/algorithms/{_path_component(args.algorithm_name)}/"
                        f"{_path_component(args.algorithm_version)}/promote"
                    ),
                    payload={"slot_name": str(args.slot_name)},
                    reason=str(args.reason),
                )
                _print_json(submit_native_mutation(_create_client_from_args(args), mutation))
                return 0

            client = _create_client_from_args(args)
            if args.algorithm_subcommand == "list":
                slot_name = str(getattr(args, "slot_name", "") or "").strip()
                algos = client.get_algorithms()
                if slot_name:
                    with_active_variants = client.get_algorithms_with_active_variants()
                    allowed = {
                        (a.algorithm_name, a.algorithm_version)
                        for a in with_active_variants
                        if any(v.slot_name == slot_name for v in a.variants)
                    }
                    algos = [a for a in algos if (a.algorithm_name, a.algorithm_version) in allowed]
                out = {"ok": True, "algorithms": [a.model_dump(mode="json") for a in algos]}
                print(json.dumps(out, indent=2))
                return 0

            if args.algorithm_subcommand == "list-active":
                slot_name = str(getattr(args, "slot_name", "") or "").strip()
                algos = client.get_active_algorithms()
                if slot_name:
                    with_active_variants = client.get_algorithms_with_active_variants()
                    allowed = {
                        (a.algorithm_name, a.algorithm_version)
                        for a in with_active_variants
                        if any(v.slot_name == slot_name for v in a.variants)
                    }
                    algos = [a for a in algos if (a.algorithm_name, a.algorithm_version) in allowed]
                out = {"ok": True, "algorithms": [a.model_dump(mode="json") for a in algos]}
                print(json.dumps(out, indent=2))
                return 0

            if args.algorithm_subcommand == "list-in-use":
                slot_name = str(getattr(args, "slot_name", "") or "").strip()
                by_algo: dict[tuple[str, str], dict[str, Any]] = {}
                seen_usage: set[tuple[str, str, str, int]] = set()

                for algorithm in client.get_algorithms_with_active_variants():
                    if algorithm.algorithm_name is None or algorithm.algorithm_version is None:
                        raise ValueError("EMS active-algorithm response must identify the algorithm name and version")
                    if algorithm.variants is None:
                        raise ValueError("EMS active-algorithm response must contain variants")
                    algo_key = (algorithm.algorithm_name, algorithm.algorithm_version)
                    for variant in algorithm.variants:
                        if variant.slot_name is None or variant.variant_id is None:
                            raise ValueError("EMS active-algorithm variant must identify the slot and variant")
                        if slot_name and variant.slot_name != slot_name:
                            continue
                        usage_key = (*algo_key, variant.slot_name, int(variant.variant_id))
                        if usage_key in seen_usage:
                            continue
                        by_algo.setdefault(
                            algo_key,
                            {
                                "algorithm_name": algo_key[0],
                                "algorithm_version": algo_key[1],
                                "in_use_by": [],
                            },
                        )["in_use_by"].append(
                            {
                                "slot_name": variant.slot_name,
                                "variant_id": int(variant.variant_id),
                            }
                        )
                        seen_usage.add(usage_key)

                algorithms: list[dict[str, Any]] = []
                for key in sorted(by_algo.keys()):
                    entry = by_algo[key]
                    entry["in_use_by"] = sorted(
                        entry["in_use_by"],
                        key=lambda u: (
                            str(u["slot_name"]),
                            int(u["variant_id"]),
                        ),
                    )
                    algorithms.append(entry)

                out = {
                    "ok": True,
                    "slot_name": slot_name or None,
                    "algorithms": algorithms,
                }
                print(json.dumps(out, indent=2))
                return 0

            if args.algorithm_subcommand == "get":
                algo = client.get_algorithm(args.algorithm_name, args.algorithm_version)
                out = {"ok": True, "algorithm": algo.model_dump(mode="json") if algo else None}
                print(json.dumps(out, indent=2))
                return 0

            if args.algorithm_subcommand == "parameter":
                if args.algorithm_parameter_subcommand == "list":
                    params = client.get_algorithm_parameters()
                    filtered = [
                        p
                        for p in params
                        if p.algorithm.algorithm_name == args.algorithm_name
                        and p.algorithm.algorithm_version == args.algorithm_version
                    ]
                    out = {
                        "ok": True,
                        "algorithm_name": args.algorithm_name,
                        "algorithm_version": args.algorithm_version,
                        "algorithm_parameters": [p.model_dump(mode="json") for p in filtered],
                    }
                    print(json.dumps(out, indent=2))
                    return 0

                if args.algorithm_parameter_subcommand == "get":
                    param = client.get_algorithm_parameter(str(args.algorithm_parameter_id))
                    out = {"ok": True, "algorithm_parameter": param.model_dump(mode="json") if param else None}
                    print(json.dumps(out, indent=2))
                    return 0

                raise ValueError(f"Unknown algorithm parameter subcommand: {args.algorithm_parameter_subcommand}")

            raise ValueError(f"Unknown algorithm subcommand: {args.algorithm_subcommand}")

        raise ValueError(f"Unknown subcommand: {args.subcommand}")
