"""Main CLI entry point for hv-ext command."""

import argparse
import logging
import sys

from hotvect.extra.commands import (
    CatBoostConvertCommand,
    ConfigCommand,
    DataDependencyCommand,
    JsonlCompareCommand,
    MetricsCommand,
    ResultsCommand,
    ShowDataDependencyCommand,
)

_CANONICAL_REPLACEMENTS = {
    "metrics": "hv metrics",
    "config": "hv config",
    "results": "hv results",
    "data-dependency": "hv data dependencies inspect or hv data dependencies download",
    "show-data-dependency": "hv data dependencies inspect --remote --format sagemaker",
}


def main(argv: list[str] | None = None):
    """Main entry point for hv-ext CLI."""
    # Configure logging to show INFO messages from build utilities
    # This makes git clone and Maven build progress visible to users
    logging.basicConfig(
        level=logging.INFO,
        format="%(message)s",  # Simple format without timestamps for CLI
    )
    argv = list(sys.argv[1:] if argv is None else argv)
    replacement = _CANONICAL_REPLACEMENTS.get(argv[0]) if argv else None
    if replacement:
        print(f"Warning: 'hv-ext {argv[0]}' is deprecated; use '{replacement}'.", file=sys.stderr)

    parser = argparse.ArgumentParser(
        prog="hv-ext",
        description="Compatibility entrypoint for migrated Hotvect utilities and retained low-level extensions",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
`hv-ext metrics`, `config`, `results`, `data-dependency`, and `show-data-dependency` remain available for
existing scripts but print a warning with their canonical `hv` replacement. `hv-ext compare-jsonl` and
`hv-ext catboost-convert` are retained low-level extension commands.

Examples:
  # Metrics utilities (quality/system)
  hv-ext metrics compare-quality control.json treatment.json
  hv-ext metrics compare-system control.json treatment.json

  # Convert CatBoost TSV to JSONL
  hv-ext catboost-convert -s model.schema -e model.tsv -o model.jsonl

  # Compare JSONL files
  hv-ext compare-jsonl file1.jsonl file2.jsonl
  hv-ext compare-jsonl file1.jsonl file2.jsonl -c renamings.json

  # List/download result.json runs (local meta dir or s3:// prefix)
  hv-ext results ls s3://example-bucket/path/ --from-date "2000-01-01" --to-date "2000-01-01" --algorithm-name-regex "example-algorithm" --algorithm-version-regex "1\\.0\\..*" --job-name-regex "example-job-.*"
  hv-ext results download s3://example-bucket/path/ --dest-base-dir "./results" --from-date "2000-01-01" --to-date "2000-01-01" --algorithm-name-regex "example-algorithm" --algorithm-version-regex "1\\.0\\..*" --job-name-regex "example-job-.*" --include-metadata

  # Show or download data dependencies (default: list as JSON)
  hv-ext data-dependency --repo-url https://github.com/user/algorithm.git --git-reference v2.0.0 --s3-base-dir s3://bucket/data/ --local-data-dir ./data --scratch-dir ./temp --training-cutoff-time 2000-01-01T00:00:00Z
  hv-ext data-dependency --target predict --repo-url https://github.com/user/algorithm.git --git-reference v2.0.0 --s3-base-dir s3://bucket/data/ --local-data-dir ./data --scratch-dir ./temp --training-cutoff-time 2000-01-01T00:00:00Z
  hv-ext data-dependency --download-all --repo-url https://github.com/user/algorithm.git --git-reference v2.0.0 --s3-base-dir s3://bucket/data/ --local-data-dir ./data --scratch-dir ./temp --training-cutoff-time 2000-01-01T00:00:00Z
  hv-ext data-dependency --download training_data --repo-url https://github.com/user/algorithm.git --git-reference v2.0.0 --s3-base-dir s3://bucket/data/ --local-data-dir ./data --scratch-dir ./temp --training-cutoff-time 2000-01-01T00:00:00Z --sample-ratio 0.1

  # Show data dependencies for SageMaker InputDataConfig construction
  hv-ext show-data-dependency --repo-url https://github.com/user/algorithm.git --git-reference v2.0.0 --scratch-dir ./temp --training-cutoff-time 2000-01-01T00:00:00Z
  hv-ext show-data-dependency --target predict --repo-url https://github.com/user/algorithm.git --git-reference v2.0.0 --scratch-dir ./temp --training-cutoff-time 2000-01-01T00:00:00Z
  hv-ext show-data-dependency --repo-url https://github.com/user/algorithm.git --git-reference v2.0.0 --git-reference v1.0.0 --scratch-dir ./temp --training-cutoff-time 2000-01-01T00:00:00Z > dependencies.json

Use 'hv-ext <command> -h' to see help for each command.
        """,
    )

    subparsers = parser.add_subparsers(dest="command", help="Available subcommands", metavar="<command>")

    # Register commands
    MetricsCommand.register_parser(subparsers)
    CatBoostConvertCommand.register_parser(subparsers)
    ConfigCommand.register_parser(subparsers)
    JsonlCompareCommand.register_parser(subparsers)
    DataDependencyCommand.register_parser(subparsers)
    ShowDataDependencyCommand.register_parser(subparsers)
    ResultsCommand.register_parser(subparsers)

    # Parse arguments
    if not argv:
        parser.print_help()
        sys.exit(0)

    args = parser.parse_args(argv)

    # Execute command
    if args.command == "metrics":
        MetricsCommand().execute(args)
    elif args.command == "catboost-convert":
        CatBoostConvertCommand().execute(args)
    elif args.command == "config":
        ConfigCommand().execute(args)
    elif args.command == "compare-jsonl":
        JsonlCompareCommand().execute(args)
    elif args.command == "data-dependency":
        DataDependencyCommand().execute(args)
    elif args.command == "show-data-dependency":
        ShowDataDependencyCommand().execute(args)
    elif args.command == "results":
        ResultsCommand().execute(args)
    else:
        parser.print_help()
        sys.exit(1)


if __name__ == "__main__":
    main()
