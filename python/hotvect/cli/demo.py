"""CLI client for a running local algorithm demo."""

import argparse
import json
import sys
from typing import Any
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from hotvect.cli.common import BaseCommand


def _edit_patch(raw_edits: list[str]) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    for raw in raw_edits:
        path, separator, raw_value = raw.partition("=")
        if not separator or not raw_value:
            raise ValueError(f"Expected PATH=JSON_VALUE for --set, got: {raw}")
        segments = path.strip().lstrip(".").split(".")
        if not all(segments) or any("[" in segment or "]" in segment for segment in segments):
            raise ValueError(f"--set supports object paths only (for example .features.query.value): {path}")
        try:
            value = json.loads(raw_value)
        except json.JSONDecodeError as error:
            raise ValueError(f"--set value must be valid JSON: {raw_value}") from error
        _put(patch, segments, value)
    return patch


def _put(patch: dict[str, Any], segments: list[str], value: Any) -> None:
    current = patch
    for segment in segments[:-1]:
        existing = current.setdefault(segment, {})
        if not isinstance(existing, dict):
            raise ValueError(f"Conflicting edit paths at {segment}")
        current = existing
    if isinstance(current.get(segments[-1]), dict) and not isinstance(value, dict):
        raise ValueError(f"Conflicting edit paths at {segments[-1]}")
    current[segments[-1]] = value


def _share_url(base_url: str, args: argparse.Namespace, edits: dict[str, Any], run_view_ids: list[str]) -> str:
    """Link opening the run in the UI's two panes: the CLI applies one edit patch to every view, so both panes get it."""
    params: list[tuple[str, Any]] = [("example", args.example_index)]
    if edits:
        compact_edits = json.dumps(edits, separators=(",", ":"))
        params.extend([("edits", compact_edits), ("compare_edits", compact_edits)])
    params.extend(("control", control) for control in args.controls)
    params.extend(("view", view_id) for view_id in args.views)
    for param, view_id in zip(("view_controls", "compare_view_controls"), run_view_ids):
        controls = (args.view_controls or {}).get(view_id)
        if controls:
            params.append((param, json.dumps({view_id: controls}, separators=(",", ":"))))
    return f"{base_url}/?{urlencode(params)}"


def _run_summary(run: dict[str, Any], top: int) -> dict[str, Any]:
    summary = {"view_id": run["view_id"], "kind": run["kind"]}
    # Online views replay recorded outcomes; they were not produced by a loaded runtime.
    if run["kind"] == "algorithm":
        summary["algorithm_runtime_id"] = run["algorithm_runtime_id"]
    if run.get("type") in ("search", "interactive_search"):
        summary["eligible_count"] = run["eligible_count"]
    if run.get("type") == "themed_topk":
        summary["action_list_id"] = run["action_list_id"]
    if run.get("type") == "multi_themed_topk":
        summary["themes"] = [
            {"action_list_id": theme["action_list_id"], "top": theme["decisions"][:top]} for theme in run["themes"]
        ]
        return summary
    summary["top"] = run.get("decisions", [])[:top]
    return summary


class DemoCommand(BaseCommand):
    def get_name(self) -> str:
        return "demo"

    def get_help(self) -> str:
        return "Inspect and run a local algorithm demo"

    def get_description(self) -> str:
        return "Use the built-in demo server without downloading full example or result payloads."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--url", default="http://127.0.0.1:12000", help="Demo server base URL")
        subparsers = parser.add_subparsers(dest="demo_command", required=True, metavar="<operation>")
        examples = subparsers.add_parser("examples", help="List recorded examples")
        examples.add_argument("--url", default=argparse.SUPPRESS, help="Demo server base URL")
        examples.add_argument("--limit", type=int, default=20)
        run = subparsers.add_parser("run", help="Run an example, optionally applying input edits")
        run.add_argument("--url", default=argparse.SUPPRESS, help="Demo server base URL")
        run.add_argument(
            "--example",
            dest="example_index",
            metavar="EXAMPLE_INDEX",
            type=int,
            required=True,
            help="Recorded example index (not the string example_id)",
        )
        run.add_argument("--set", dest="edits", action="append", default=[], metavar="PATH=JSON_VALUE")
        run.add_argument(
            "--control",
            dest="controls",
            action="append",
            default=[],
            metavar="ID=VALUE",
            help="Set a request control declared by the loaded algorithm (see hv demo metadata); "
            "numbers are in display units, before the control's scale; lists use JSON arrays",
        )
        run.add_argument(
            "--view",
            dest="views",
            action="append",
            default=[],
            metavar="VIEW_ID",
            help="Result view to run; repeat to compare (default: the server's default comparison)",
        )
        run.add_argument(
            "--view-controls",
            type=json.loads,
            metavar="JSON",
            help='Per-algorithm Search filters, for example \'{"runtime-id":["brands=[\\"BRAND_A\\"]"]}\'',
        )
        run.add_argument("--top", type=int, default=10, help="Number of ranked actions to include")
        run.add_argument("--full", action="store_true", help="Print the complete comparison response")
        metadata = subparsers.add_parser(
            "metadata", help="Show loaded runtimes (slot bindings, dependencies) and demo settings"
        )
        metadata.add_argument("--url", default=argparse.SUPPRESS, help="Demo server base URL")
        metadata.add_argument(
            "--runtime",
            metavar="ALGORITHM_RUNTIME_ID",
            help="Show one runtime's effective algorithm definition and parameter metadata instead",
        )

    def execute(self, args: argparse.Namespace) -> None:
        base_url = args.url.rstrip("/")
        if args.demo_command == "examples":
            payload = self._get(f"{base_url}/api/demo/examples", params={"limit": args.limit})
        elif args.demo_command == "metadata":
            if args.runtime:
                payload = self._get(
                    f"{base_url}/api/demo/runtime-metadata", params={"algorithm_runtime_id": args.runtime}
                )
            else:
                payload = self._get(f"{base_url}/api/metadata")
        elif args.demo_command == "run":
            if args.top < 0:
                raise ValueError("--top must be zero or greater")
            request_body: dict[str, Any] = {"example_index": args.example_index}
            edits = _edit_patch(args.edits)
            if args.controls:
                request_body["controls"] = args.controls
            if edits:
                request_body["edits"] = edits
            if args.views:
                request_body["view_ids"] = args.views
            if args.view_controls is not None:
                if not isinstance(args.view_controls, dict) or any(
                    not isinstance(controls, list) or not all(isinstance(value, str) for value in controls)
                    for controls in args.view_controls.values()
                ):
                    raise ValueError(
                        "--view-controls must be a JSON object mapping view IDs to arrays of ID=VALUE strings"
                    )
                request_body["view_controls"] = args.view_controls
            result = self._post(f"{base_url}/api/demo/compare", request_body)
            if args.full:
                payload = result
            else:
                input_changes = result.get("input_changes", {}).get("changes", [])
                payload = {
                    "example_index": args.example_index,
                    "runs": [_run_summary(run, args.top) for run in result["runs"]],
                    "input_changes": [
                        change
                        for change in input_changes
                        if change.get("movement") != "same" or change.get("previous_score") != change.get("score")
                    ],
                }
                if "recorded_slot_assignments" in result:
                    payload["recorded_slot_assignments"] = result["recorded_slot_assignments"]
                # The UI shows two panes, so a run of more than two views has no link.
                if (edits or args.controls or args.views or args.view_controls) and len(result["runs"]) <= 2:
                    run_view_ids = [run["view_id"] for run in result["runs"]]
                    payload["share_url"] = _share_url(base_url, args, edits, run_view_ids)
        else:
            raise ValueError(f"Unknown demo command: {args.demo_command}")
        print(json.dumps(payload, indent=2))

    @staticmethod
    def _get(url: str, *, params: dict[str, Any] | None = None) -> Any:
        if params:
            url = f"{url}?{urlencode(params)}"
        request = Request(url, headers={"Accept": "application/json"})
        return DemoCommand._request(request, timeout=60)

    @staticmethod
    def _post(url: str, body: dict[str, Any]) -> Any:
        request = Request(
            url,
            data=json.dumps(body).encode("utf-8"),
            headers={"Accept": "application/json", "Content-Type": "application/json"},
            method="POST",
        )
        return DemoCommand._request(request, timeout=300)

    @staticmethod
    def _request(request: Request, *, timeout: int) -> Any:
        try:
            with urlopen(request, timeout=timeout) as response:
                status = response.status
                raw_response = response.read()
        except HTTPError as error:
            status = error.code
            raw_response = error.read()
        try:
            payload = json.loads(raw_response)
        except json.JSONDecodeError as error:
            raise RuntimeError(f"Demo server returned invalid JSON (HTTP {status})") from error
        if status >= 400:
            raise RuntimeError(json.dumps(payload, indent=2))
        return payload


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="hv demo")
    DemoCommand().add_arguments(parser)
    args = parser.parse_args(argv)
    try:
        DemoCommand().execute(args)
    except (ValueError, RuntimeError, OSError) as error:
        print(f"Error: {error}", file=sys.stderr)
        return 1
    return 0
