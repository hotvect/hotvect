"""Search and read bundled documentation."""

import argparse
import json
from importlib.resources import as_file
from pathlib import Path

import hotvect
from hotvect.cli import common
from hotvect.cli.common import BaseCommand


def _docs_target_to_uri(target: str, *, base_uri: str = "hotvect://docs") -> str:
    normalized = (target or "").strip()
    if not normalized:
        raise ValueError("docs target must be non-empty")
    if normalized.startswith(base_uri + "/"):
        return normalized

    relpath = normalized.lstrip("/").replace("\\", "/")
    if not relpath:
        raise ValueError(f"docs target must include a path below {base_uri}/")
    if ".." in Path(relpath).parts:
        raise ValueError(f"Invalid docs target path: {target}")
    return f"{base_uri}/{relpath}"


class DocsCommand(BaseCommand):
    def get_name(self) -> str:
        return "docs"

    def get_help(self) -> str:
        return "Search and read bundled Hotvect docs (JSON output only)"

    def get_description(self) -> str:
        return (
            "Search and read the bundled Hotvect documentation corpus. Output is always JSON on stdout. "
            "By default hv docs uses scan-based search and avoids local SQLite index writes."
        )

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--sqlite-index",
            action=argparse.BooleanOptionalAction,
            default=None,
            help=(
                "Enable SQLite FTS indexing for faster repeated searches. Disabled by default to avoid local cache writes; "
                "use --sqlite-index-path to pin the cache file location."
            ),
        )
        parser.add_argument(
            "--sqlite-index-path",
            default=None,
            help="Optional explicit path for the SQLite docs index file (implies --sqlite-index).",
        )

        subparsers = parser.add_subparsers(dest="docs_command", required=True, metavar="<docs-command>")

        subparsers.add_parser("list", help="List bundled docs")

        search_parser = subparsers.add_parser("search", help="Search bundled docs")
        search_parser.add_argument("query", nargs="+", help="Search query")
        search_parser.add_argument("--limit", type=int, default=20, help="Maximum results to return (default: 20)")

        read_parser = subparsers.add_parser("read", help="Read one bundled doc")
        read_parser.add_argument(
            "target",
            help="Document URI (hotvect://docs/...) or docs-relative path (for example reference/cli/index.md)",
        )

    def execute(self, args: argparse.Namespace) -> None:
        from hotvect.mcp.docs_repo import DocsRepository, bundled_docs_traversable

        if args.sqlite_index is False and args.sqlite_index_path:
            common._exit_cli_usage_error("--sqlite-index-path cannot be used with --no-sqlite-index")

        sqlite_index = bool(args.sqlite_index) if args.sqlite_index is not None else bool(args.sqlite_index_path)
        sqlite_index_path = Path(args.sqlite_index_path).expanduser() if args.sqlite_index_path else None

        docs = bundled_docs_traversable()
        with as_file(docs) as docs_root:
            repo = DocsRepository(
                docs_root=Path(docs_root).resolve(),
                sqlite_index=sqlite_index,
                sqlite_index_path=sqlite_index_path,
                hotvect_version=getattr(hotvect, "__version__", "unknown"),
            )

            if args.docs_command == "list":
                payload = {"docs": repo.list_docs()}
            elif args.docs_command == "search":
                payload = repo.search(" ".join(args.query), limit=args.limit)
            elif args.docs_command == "read":
                try:
                    payload = repo.read_markdown(_docs_target_to_uri(args.target))
                except (FileNotFoundError, ValueError) as e:
                    common._exit_cli_usage_error(str(e))
            else:
                common._exit_cli_usage_error(f"Unknown docs command: {args.docs_command}")

        print(json.dumps(payload, indent=2))
