"""Shared command contract, arguments and process logging."""

import argparse
import logging
import sys
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from hotvect.algorithm_definition_overrides import (
    load_algorithm_definition_override_fragment as _shared_load_algorithm_definition_override_fragment,
)
from hotvect.algorithm_definition_overrides import (
    load_effective_algorithm_definition as _shared_load_effective_algorithm_definition,
)

logger = logging.getLogger(__name__)

_LOG_FORMAT = "%(asctime)s:%(levelname)s:%(name)s:%(funcName)s:%(message)s"
_DEFAULT_HV_LOG_FILENAME = "hv.log"
_DEFAULT_STDOUT_STDERR_LOG_FILENAME = "stdout-stderr.log"
_ALGORITHM_OVERRIDE_HELP = (
    "Path to JSON override patch. Object fields merge recursively, scalars/arrays replace, "
    "null deletes fields, and dependencies.<child> may only target declared children."
)


def _enable_file_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = (log_dir / _DEFAULT_HV_LOG_FILENAME).resolve()
    root_logger = logging.getLogger()
    for handler in root_logger.handlers:
        if isinstance(handler, logging.FileHandler) and Path(handler.baseFilename).resolve() == log_path:
            return

    file_handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    root_logger.addHandler(file_handler)
    logger.info("Python logs: %s", log_path)


def _tee_subprocess_output_to_metadata_dir(
    cmd: list[str],
    metadata_dir: Path,
    env: dict[str, str] | None = None,
) -> None:
    from hotvect.utils import stream_output

    metadata_dir.mkdir(parents=True, exist_ok=True)
    stdout_stderr_log_path = (metadata_dir / _DEFAULT_STDOUT_STDERR_LOG_FILENAME).resolve()
    with open(stdout_stderr_log_path, "a", encoding="utf-8") as fp:

        def _display(chunk: str) -> None:
            sys.stdout.write(chunk)
            fp.write(chunk)
            fp.flush()

        stream_output(cmd, _display, env=env)


def _parse_algorithm_name(value: str) -> str:
    """
    Parse and validate `--algorithm-name`.

    hv intentionally only accepts an algorithm name here (not an algorithm-definition JSON path).
    Use `--algorithm-override` for JSON override fragments that are merged into the JAR definition.
    """
    lowered = value.lower()
    if lowered.endswith(".json") or "/" in value or "\\" in value:
        raise argparse.ArgumentTypeError(
            f"--algorithm-name must be an algorithm name (not a file path): {value}. "
            f"Use --algorithm-override to pass a JSON override fragment."
        )

    from hotvect.utils import verify_algorithm_name

    try:
        return verify_algorithm_name(value)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from e


def _hotvectjar_module():
    import hotvect.hotvectjar as hotvectjar

    return hotvectjar


def _exit_cli_usage_error(message: str) -> None:
    print(f"Error: {message}", file=sys.stderr)
    raise SystemExit(2)


def _route_cli_logs_to_stderr() -> None:
    for handler in logging.getLogger().handlers:
        formatter = handler.formatter
        if (
            isinstance(handler, logging.StreamHandler)
            and handler.stream is sys.stdout
            and formatter is not None
            and formatter._fmt == _LOG_FORMAT
        ):
            handler.setStream(sys.stderr)


class BaseCommand(ABC):
    """Base class for all hv commands."""

    @abstractmethod
    def get_name(self) -> str:
        """Return the command name."""
        pass

    @abstractmethod
    def get_help(self) -> str:
        """Return the short help message."""
        pass

    @abstractmethod
    def get_description(self) -> str:
        """Return the detailed description."""
        pass

    @abstractmethod
    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        """Add command-specific arguments to the parser."""
        pass

    @abstractmethod
    def execute(self, args: argparse.Namespace) -> None:
        """Execute the command with parsed arguments."""
        pass

    def supports_passthrough_args(self) -> bool:
        """Whether the command accepts explicit tail args after `--`."""
        return False


def add_output_ordering_args(parser: argparse.ArgumentParser, *, command_label: str) -> None:
    parser.add_argument(
        "--ordered",
        action="store_true",
        help=f"Whether {command_label} output should strictly follow the order of the input (optional)",
    )
    parser.add_argument(
        "--unordered",
        action="store_true",
        help=f"Allow unordered internal {command_label} processing and write part files under --dest-path (optional)",
    )
    parser.add_argument(
        "--writer-num-shards",
        type=int,
        help=f"Number of unordered {command_label} output part files (<=0 auto-determines count, optional)",
    )


def add_outcome_evaluation_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--outcome-composition", type=Path, help="Fixed composition selecting the outcome generator name@version"
    )
    parser.add_argument(
        "--reward-function",
        help="RewardFunctionFactory class for scoring, packaged in the prediction or outcome generator JAR",
    )
    parser.add_argument(
        "--outcome-format", choices=("parquet", "tfrecord"), help="Saved outcome format (default: parquet)"
    )


def outcome_evaluation(args):
    from hotvect.offline.task import FixedCompositionSource, OutcomeEvaluation

    composition = getattr(args, "outcome_composition", None)
    reward = getattr(args, "reward_function", None)
    fmt = getattr(args, "outcome_format", None)
    if not any((composition, reward, fmt)):
        return None
    if not composition or not reward:
        raise ValueError("Select --outcome-composition and --reward-function together")
    source = FixedCompositionSource(Path(composition), tuple(getattr(args, "domain_model_jar", [])))
    return OutcomeEvaluation(source, reward, fmt or "parquet")


def add_fixed_composition_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--composition",
        help=(
            "Strict local fixed-composition JSON (root, algorithms, slot_bindings) supplying "
            "algorithm artifacts, parameters, and slot bindings for offline execution"
        ),
    )
    add_domain_model_args(parser)


def add_domain_model_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--domain-model-jar",
        action="append",
        default=[],
        type=Path,
        help="JAR containing domain-model classes shared by direct, EMS, or fixed-composition artifacts (repeatable)",
    )


def add_composed_runtime_args(parser: argparse.ArgumentParser) -> None:
    add_fixed_composition_args(parser)
    parser.add_argument(
        "--ems-slot",
        help="Root slot of the pinned EMS state used for per-record assignment",
    )
    parser.add_argument(
        "--ems-state",
        help="Pinned local EMS active-state snapshot JSON document",
    )
    parser.add_argument(
        "--assignment-key-json-pointer",
        help="RFC 6901 JSON Pointer locating the EMS assignment key in each input record",
    )


def add_history_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--ems-history", help="Historical EMS environment from hv exp history export")
    parser.add_argument("--request-time-json-pointer", help="RFC 6901 pointer to the original request timestamp")
    parser.add_argument("--debug-data-json-pointer", default="", help="RFC 6901 pointer to the request debug payload")


def validate_output_ordering_flags(args: argparse.Namespace) -> None:
    if bool(getattr(args, "ordered", False)) and bool(getattr(args, "unordered", False)):
        raise ValueError("At most one of --ordered and --unordered may be specified")
    writer_num_shards = getattr(args, "writer_num_shards", None)
    if bool(getattr(args, "ordered", False)) and writer_num_shards is not None and writer_num_shards > 1:
        raise ValueError(
            "--writer-num-shards > 1 may only be used with --unordered. Ordered output always writes a single part file."
        )


def resolve_local_output_ordering(command_name: str, args: argparse.Namespace) -> tuple[bool, bool]:
    ordered = bool(getattr(args, "ordered", False))
    unordered = bool(getattr(args, "unordered", False))
    if command_name == "encode" and not ordered and not unordered:
        ordered = True
    return ordered, unordered


def _load_algorithm_definition_override_fragment(
    algorithm_name: str,
    algorithm_override: str | None,
) -> dict[str, Any] | None:
    return _shared_load_algorithm_definition_override_fragment(algorithm_name, algorithm_override)


def _load_effective_algorithm_definition(
    algorithm_jar: str,
    algorithm_name: str,
    algorithm_override: str | None,
) -> dict[str, Any]:
    return _shared_load_effective_algorithm_definition(
        algorithm_jar,
        algorithm_name,
        algorithm_override,
        offline=True,
    )
