"""Command registration, argument parsing and dispatch."""

import argparse
import logging
import sys
import zipfile
from pathlib import Path

import hotvect
from hotvect.cli import common
from hotvect.cli.backtest import BacktestCommand
from hotvect.cli.common import BaseCommand
from hotvect.cli.demo import DemoCommand
from hotvect.cli.docs import DocsCommand
from hotvect.cli.offline import (
    ApplyRewardCommand,
    AuditCommand,
    EncodeCommand,
    EvaluateCommand,
    GenerateOutcomeCommand,
    GeneratePatchCommand,
    GenerateSnapshotCommand,
    GenerateStateCommand,
    PerformanceTestCommand,
    PredictCommand,
)
from hotvect.cli.serve import ServeCommand, WorkerCommand
from hotvect.cli.status import StatusCommand
from hotvect.cli.train import TrainCommand
from hotvect.extra import config as hv_config

logging.basicConfig(level=logging.INFO, stream=sys.stdout, format=common._LOG_FORMAT)


def _get_hotvect_jar_version() -> str:
    jar_path = common._hotvectjar_module().HOTVECT_JAR_PATH
    pom_properties_path = "META-INF/maven/com.hotvect/hotvect-offline-util/pom.properties"
    with zipfile.ZipFile(jar_path) as jar:
        contents = jar.read(pom_properties_path).decode("utf-8")

    for line in contents.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == "version":
            return value.strip()

    raise ValueError(f"Expected 'version=' in {pom_properties_path} inside {jar_path}")


class _HotvectVersionAction(argparse.Action):
    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        message = f"hotvect (python): {hotvect.__version__}, hotvect (jar): {_get_hotvect_jar_version()}\n"
        parser.exit(message=message)


class LegacyAliasCommand(BaseCommand):
    """Execute a former top-level algorithm command with a migration warning."""

    def __init__(self, target: BaseCommand, *, canonical_path: str):
        self._target = target
        self._canonical_path = canonical_path

    def get_name(self) -> str:
        return self._target.get_name()

    def get_help(self) -> str:
        return f"Deprecated alias for `{self._canonical_path}`. {self._target.get_help()}"

    def get_description(self) -> str:
        return f"Deprecated alias for `{self._canonical_path}`.\n\n{self._target.get_description()}"

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        self._target.add_arguments(parser)

    def execute(self, args: argparse.Namespace) -> None:
        self._target.execute(args)

    def supports_passthrough_args(self) -> bool:
        return self._target.supports_passthrough_args()


def _algorithm_commands() -> dict[str, BaseCommand]:
    return {
        "audit": AuditCommand(),
        "performance-test": PerformanceTestCommand(),
        "encode": EncodeCommand(),
        "predict": PredictCommand(),
        "generate-outcome": GenerateOutcomeCommand(),
        "apply-reward": ApplyRewardCommand(),
        "generate-state": GenerateStateCommand(),
        "generate-snapshot": GenerateSnapshotCommand(),
        "generate-patch": GeneratePatchCommand(),
        "evaluate": EvaluateCommand(),
        "train": TrainCommand(),
        "backtest": BacktestCommand(),
        "serve": ServeCommand(),
    }


def _register_command(subparsers, command_name: str, command: BaseCommand) -> None:
    parser = subparsers.add_parser(
        command_name,
        help=command.get_help(),
        description=command.get_description(),
    )
    command.add_arguments(parser)


def _register_data_namespace(subparsers) -> BaseCommand:
    from hotvect.extra.commands import DataDependencyCommand

    parser = subparsers.add_parser(
        "data",
        help="Algorithm data-dependency inspection and download operations",
        description="Inspect and materialize algorithm data dependencies",
    )
    data_subparsers = parser.add_subparsers(dest="data_command", required=True, metavar="<data-command>")
    dependencies_parser = data_subparsers.add_parser(
        "dependencies",
        help="Inspect or download datasets required by an algorithm revision",
    )
    dependency_subparsers = dependencies_parser.add_subparsers(
        dest="dependency_command",
        required=True,
        metavar="<operation>",
    )

    inspect_parser = dependency_subparsers.add_parser(
        "inspect",
        help="Inspect declared datasets; add --remote to resolve production S3 locations",
    )
    inspect_parser.add_argument(
        "--remote",
        action="store_true",
        help="Resolve each dependency's production S3 location",
    )
    inspect_parser.add_argument("--local-dir", help="Compare local files with remote datasets (requires --remote)")
    inspect_parser.add_argument(
        "--format",
        dest="output_format",
        choices=("json", "sagemaker"),
        default="json",
        help="Output dependency metadata as JSON or SageMaker InputDataConfig JSON (default: json)",
    )
    DataDependencyCommand.add_canonical_selection_arguments(inspect_parser)
    DataDependencyCommand.add_canonical_s3_access_arguments(inspect_parser)

    download_parser = dependency_subparsers.add_parser("download", help="Download all or selected required datasets")
    download_selection = download_parser.add_mutually_exclusive_group(required=True)
    download_selection.add_argument("--all", action="store_true", dest="download_all", help="Download every dataset")
    download_selection.add_argument(
        "--name",
        action="append",
        dest="download_dependencies",
        metavar="NAME",
        help="Download one dependency by data_prefix name; repeat to select multiple dependencies",
    )
    download_parser.add_argument("--local-dir", required=True, help="Local directory where datasets are materialized")
    DataDependencyCommand.add_canonical_selection_arguments(download_parser)
    DataDependencyCommand.add_canonical_s3_access_arguments(download_parser)
    DataDependencyCommand.add_download_tuning_arguments(download_parser)
    return DataDependencyCommand()


def _build_parser() -> tuple[argparse.ArgumentParser, dict[str, BaseCommand], dict[str, BaseCommand]]:
    from hotvect.experiment_management.commands import ExperimentCommand
    from hotvect.extra.commands import ConfigCommand, MetricsCommand, ResultsCommand
    from hotvect.qa.cli import register_canonical_arguments
    from hotvect.schedule.cli import register_parser as register_training_parser

    parser = argparse.ArgumentParser(
        prog="hv",
        description="Hotvect command-line interface",
        epilog="Use 'hv <command> -h' for command help.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action=_HotvectVersionAction, nargs=0, help="Show version and exit")
    parser.add_argument(
        "--config-path",
        type=Path,
        help="Shared Hotvect JSON config (default: ~/.hotvect/config.json; replaces the default file)",
    )
    subparsers = parser.add_subparsers(dest="command", required=True, help="Available subcommands")

    algorithm_commands = _algorithm_commands()
    algorithm_parser = subparsers.add_parser(
        "algorithm", help="Algorithm development, execution, and serving operations"
    )
    algorithm_subparsers = algorithm_parser.add_subparsers(
        dest="algorithm_command", required=True, metavar="<operation>"
    )
    for command_name, command in algorithm_commands.items():
        _register_command(algorithm_subparsers, command_name, command)

    qa_parser = subparsers.add_parser("qa", help="Release-quality validation workflows")
    register_canonical_arguments(qa_parser)
    schedule_parser = subparsers.add_parser("schedule", help="Reconcile scheduled workflows")
    register_training_parser(schedule_parser)

    exp_parser = subparsers.add_parser(
        "exp",
        help="Experiment-management inspection, modifications, approval requests, and explicit algorithm management",
    )
    ExperimentCommand.register_parser(exp_parser)

    config_parser = subparsers.add_parser("config", help="Show or initialize Hotvect configuration")
    ConfigCommand.add_arguments(config_parser)
    metrics_parser = subparsers.add_parser("metrics", help="Evaluation and performance metric utilities")
    MetricsCommand.add_arguments(metrics_parser)
    results_parser = subparsers.add_parser("results", help="Result inventory and download utilities")
    ResultsCommand.add_arguments(results_parser)

    data_command = _register_data_namespace(subparsers)
    docs_command = DocsCommand()
    _register_command(subparsers, "docs", docs_command)
    demo_command = DemoCommand()
    _register_command(subparsers, "demo", demo_command)
    status_command = StatusCommand()
    _register_command(subparsers, "status", status_command)
    worker_command = WorkerCommand()
    _register_command(subparsers, "worker", worker_command)

    legacy_commands = {
        name: LegacyAliasCommand(command, canonical_path=f"hv algorithm {name}")
        for name, command in algorithm_commands.items()
        if name not in {"generate-snapshot", "generate-patch"}
    }
    for command_name, command in legacy_commands.items():
        _register_command(subparsers, command_name, command)

    direct_commands = {
        "docs": docs_command,
        "demo": demo_command,
        "status": status_command,
        "worker": worker_command,
        "data": data_command,
        "metrics": MetricsCommand(),
        "results": ResultsCommand(),
        "config": ConfigCommand(),
        **legacy_commands,
    }
    return parser, algorithm_commands, direct_commands


def _selected_command(args, algorithm_commands: dict[str, BaseCommand], direct_commands: dict[str, BaseCommand]):
    if args.command == "algorithm":
        return algorithm_commands[args.algorithm_command]
    return direct_commands.get(args.command)


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    parser, algorithm_commands, direct_commands = _build_parser()
    if not raw_argv:
        parser.print_help(sys.stderr)
        return 1
    if raw_argv[0] in algorithm_commands:
        print(
            f"Warning: 'hv {raw_argv[0]}' is deprecated; use 'hv algorithm {raw_argv[0]}'.",
            file=sys.stderr,
        )

    passthrough_args: list[str] = []
    if "--" in raw_argv:
        separator_index = raw_argv.index("--")
        passthrough_args = raw_argv[separator_index + 1 :]
        raw_argv = raw_argv[:separator_index]

    args = parser.parse_args(raw_argv)
    command = _selected_command(args, algorithm_commands, direct_commands)
    if passthrough_args and (command is None or not command.supports_passthrough_args()):
        parser.error(
            f"Command '{args.command}' does not accept passthrough arguments after '--'. Use explicit command flags instead."
        )
    args._jvm_args = passthrough_args

    with hv_config.use_config_path(args.config_path):
        return _execute_command(args, algorithm_commands, command, parser)


def _execute_command(args, algorithm_commands, command, parser) -> int:
    if args.command == "algorithm":
        algorithm_commands[args.algorithm_command].execute(args)
        return 0
    if args.command == "qa":
        from hotvect.qa.cli import execute_canonical

        return execute_canonical(args)
    if args.command == "schedule":
        from hotvect.schedule.cli import execute

        return execute(args)
    if args.command == "exp":
        from hotvect.experiment_management.commands import ExperimentCommand

        common._route_cli_logs_to_stderr()
        return ExperimentCommand().execute(args)
    if command is None:
        parser.error(f"Unknown command {args.command}")
    if args.command == "data":
        command.execute_canonical(args)
    else:
        command.execute(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
