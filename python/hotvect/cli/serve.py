"""Local algorithm and worker serving commands."""

import argparse
import copy
import logging
import math
import os
import shlex
import sys
import tempfile
from pathlib import Path
from typing import Any

from hotvect.cli import common
from hotvect.cli.common import BaseCommand
from hotvect.jvm_args import normalize_runtime_jvm_args

logger = logging.getLogger(__name__)


def _resolve_host(cli_host: str | None) -> str:
    return cli_host or "127.0.0.1"


def _validate_network_port(port: int | None, *, zero_message: str) -> int:
    if port in (None, 0):
        raise ValueError(zero_message)
    if not (1 <= int(port) <= 65535):
        raise ValueError(f"--port must be between 1 and 65535, got {port}")
    return int(port)


def _validate_max_request_mib(max_request_mib: int) -> int:
    if not (1 <= int(max_request_mib) <= 512):
        raise ValueError(f"--max-request-mib must be between 1 and 512, got {max_request_mib}")
    return int(max_request_mib)


def _validate_positive_int_option(value: int, *, option_name: str) -> int:
    if int(value) <= 0:
        raise ValueError(f"{option_name} must be a positive integer, got {value}")
    return int(value)


def _require_args(args: argparse.Namespace, option_specs: list[tuple[str, str]], *, mode_label: str) -> None:
    for attr_name, option_name in option_specs:
        if not getattr(args, attr_name):
            raise ValueError(f"{option_name} is required in {mode_label}")


def _reject_args(args: argparse.Namespace, option_specs: list[tuple[str, str]], *, mode_label: str) -> None:
    for attr_name, option_name in option_specs:
        if getattr(args, attr_name):
            raise ValueError(f"{option_name} is only supported in {mode_label}")


def _extract_model_and_schema_from_parameters(zip_path: str, algorithm_name: str, temp_dir: str) -> tuple[Path, Path]:
    import zipfile

    zip_path_obj = Path(zip_path)
    if not zip_path_obj.exists():
        raise ValueError(f"Parameter file not found: {zip_path}")

    with zipfile.ZipFile(zip_path_obj) as zf:
        prefixes = set()
        for name in zf.namelist():
            if not name.startswith(algorithm_name):
                continue
            next_char_idx = len(algorithm_name)
            if next_char_idx < len(name) and name[next_char_idx] not in ("@", "/"):
                continue
            prefixes.add(name.split("/")[0] + "/")

        if not prefixes:
            raise ValueError(f"Algorithm '{algorithm_name}' not found in parameters ZIP")
        if len(prefixes) > 1:
            raise ValueError(f"Ambiguous ZIP structure: multiple algorithm paths found: {sorted(prefixes)}")

        prefix = next(iter(prefixes))
        logger.info("Found algorithm prefix in ZIP: %s", prefix)

        model_dir = None
        schema_path = None
        temp_path = Path(temp_dir).resolve()
        for member in zf.namelist():
            if not member.startswith(prefix):
                continue
            dest_path = (temp_path / member).resolve()
            if not dest_path.is_relative_to(temp_path):
                raise ValueError(f"Unsafe ZIP entry (path traversal): {member}")
            if member.startswith(prefix + "model_parameter/"):
                zf.extract(member, temp_dir)
                if model_dir is None:
                    model_dir = temp_path / prefix / "model_parameter"
            elif member == prefix + "encoded-schema-description":
                zf.extract(member, temp_dir)
                schema_path = temp_path / prefix / "encoded-schema-description"

        if model_dir is None:
            raise ValueError(f"Parameters ZIP missing model_parameter/ for algorithm '{algorithm_name}'")
        if schema_path is None:
            raise ValueError(f"Parameters ZIP missing encoded-schema-description for algorithm '{algorithm_name}'")
        return model_dir, schema_path


def _wait_for_health(host: str, port: int, timeout: int = 30, request_timeout_seconds: float = 2, process=None) -> bool:
    import time

    if request_timeout_seconds <= 0:
        raise ValueError(f"request_timeout_seconds must be > 0, got {request_timeout_seconds}")

    import requests

    connect_host = "127.0.0.1" if host == "0.0.0.0" else host
    health_url = f"http://{connect_host}:{port}/health"
    start_time = time.time()

    while time.time() - start_time < timeout:
        if process is not None and process.poll() is not None:
            return False
        try:
            response = requests.get(health_url, timeout=request_timeout_seconds)
            if response.status_code == 200:
                return True
        except (requests.RequestException, ConnectionError, OSError):
            pass
        time.sleep(0.5)

    return False


def _run_http_server_process(
    cmd: list[str],
    *,
    host: str,
    port: int,
    health_timeout_seconds: int,
    health_request_timeout_seconds: float,
    env: dict[str, str] | None = None,
) -> None:
    import subprocess
    import threading

    logger.info("Starting server: %s", shlex.join(cmd))
    process = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    try:

        def _stream_output(proc=process):
            assert proc.stdout is not None
            for line in proc.stdout:
                print(line, end="")

        threading.Thread(target=_stream_output, daemon=True).start()

        healthy = _wait_for_health(
            host,
            port,
            timeout=health_timeout_seconds,
            request_timeout_seconds=health_request_timeout_seconds,
            process=process,
        )
        if not healthy and process.poll() is None:
            raise RuntimeError(f"Server started but health check timed out after {health_timeout_seconds}s")
        if process.poll() is not None:
            raise RuntimeError(f"Server exited before becoming healthy (exit_code={process.returncode})")

        connect_host = "127.0.0.1" if host == "0.0.0.0" else host
        logger.info("Inference server running at http://%s:%s", connect_host, port)
        logger.info("Press Ctrl+C to stop")
        process.wait()
    except KeyboardInterrupt:
        logger.info("Shutting down...")
    finally:
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def _stringify_env_overrides(raw: Any, *, field_name: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError(f"{field_name} must be an object, got {type(raw).__name__}")
    overrides = {str(k): str(v) for k, v in raw.items() if v is not None}
    if "CUDA_VISIBLE_DEVICES" in overrides:
        raise ValueError(
            f"{field_name} must not set CUDA_VISIBLE_DEVICES; it is derived from the selected worker runtime config"
        )
    return overrides


def _parse_cuda_visible_devices_allowlist(visible: str | None) -> list[str]:
    if visible is None:
        return []
    trimmed = visible.strip()
    if not trimmed:
        return []
    if trimmed.lower() in {"-1", "nodevfiles"}:
        return []

    seen = set()
    tokens = []
    for token in trimmed.split(","):
        t = token.strip()
        if not t or t.lower() in {"-1", "nodevfiles"}:
            continue
        if t in seen:
            raise ValueError(f"CUDA_VISIBLE_DEVICES must not contain duplicates, got: {visible}")
        seen.add(t)
        tokens.append(t)
    return tokens


def _detect_cuda_visible_device_tokens() -> list[str]:
    import subprocess

    try:
        result = subprocess.run(
            ["nvidia-smi", "-L"],
            capture_output=True,
            text=True,
            timeout=2,
            check=False,
        )
    except Exception:
        return []
    if result.returncode != 0:
        return []

    tokens = []
    seen = set()
    for line in result.stdout.splitlines():
        trimmed = line.strip()
        if not trimmed.startswith("GPU"):
            continue
        colon = trimmed.find(":")
        if colon < 0:
            continue
        prefix = trimmed[:colon].split()
        if len(prefix) < 2 or not prefix[1].isdigit():
            continue
        token = prefix[1]
        if token not in seen:
            seen.add(token)
            tokens.append(token)
    return tokens


def _select_cuda_visible_device_tokens(devices_value: Any, available_tokens: list[str]) -> list[str]:
    if not available_tokens:
        raise ValueError("No CUDA devices available")
    if devices_value is None:
        return available_tokens
    if isinstance(devices_value, str):
        if devices_value.strip().lower() == "auto":
            return available_tokens
        raise ValueError(
            f"devices must be an int, int array, or 'auto' when accelerator='cuda', got string: {devices_value}"
        )
    if isinstance(devices_value, int) and not isinstance(devices_value, bool):
        count = devices_value
        if count < 1:
            raise ValueError(f"devices must be >= 1 when accelerator='cuda', got: {count}")
        if count > len(available_tokens):
            raise ValueError(
                f"devices is greater than available CUDA device count: requested={count} available={len(available_tokens)}"
            )
        return available_tokens[:count]
    if isinstance(devices_value, float) and not isinstance(devices_value, bool):
        if not math.isfinite(devices_value) or not devices_value.is_integer():
            raise ValueError(f"devices numeric value must be an integer when accelerator='cuda', got: {devices_value}")
        count = int(devices_value)
        if count < 1:
            raise ValueError(f"devices must be >= 1 when accelerator='cuda', got: {count}")
        if count > len(available_tokens):
            raise ValueError(
                f"devices is greater than available CUDA device count: requested={count} available={len(available_tokens)}"
            )
        return available_tokens[:count]
    if isinstance(devices_value, list):
        if not devices_value:
            raise ValueError("devices must be a non-empty list when accelerator='cuda'")
        out = []
        seen_indices = set()
        for element in devices_value:
            if not isinstance(element, int):
                raise ValueError(f"devices list must contain only integers, got: {element!r}")
            if element < 0:
                raise ValueError(f"devices values must be >= 0, got: {element}")
            if element in seen_indices:
                raise ValueError(f"devices must not contain duplicates, got: {element}")
            if element >= len(available_tokens):
                raise ValueError(
                    f"devices references a CUDA device index that is not available: index={element} available={len(available_tokens)}"
                )
            seen_indices.add(element)
            out.append(available_tokens[element])
        return out
    raise ValueError(f"devices must be 'auto', int, or int array, got: {type(devices_value).__name__}")


def _resolve_worker_server_cuda_visible_devices(config: dict[str, Any], parent_visible_devices: str | None) -> str:
    accelerator_raw = str(config.get("accelerator", "auto")).strip().lower()
    accelerator = accelerator_raw or "auto"
    if accelerator not in {"cpu", "cuda", "gpu", "auto"}:
        raise ValueError(f"accelerator must be 'cpu', 'cuda', 'gpu', or 'auto', got: {config.get('accelerator')}")

    available_tokens = (
        _parse_cuda_visible_devices_allowlist(parent_visible_devices)
        if parent_visible_devices is not None
        else _detect_cuda_visible_device_tokens()
    )

    if accelerator == "cpu":
        return ""
    if accelerator == "auto" and not available_tokens:
        return ""
    if accelerator in {"cuda", "gpu"} and not available_tokens:
        raise ValueError(f"accelerator='{accelerator}' requested but no CUDA devices are available")

    selected_tokens = _select_cuda_visible_device_tokens(config.get("devices", "auto"), available_tokens)
    return ",".join(selected_tokens)


def _resolve_worker_server_litserve_devices_arg(config: dict[str, Any], parent_visible_devices: str | None) -> str:
    accelerator_raw = str(config.get("accelerator", "auto")).strip().lower()
    accelerator = accelerator_raw or "auto"
    if accelerator == "cpu":
        return "auto"

    available_tokens = (
        _parse_cuda_visible_devices_allowlist(parent_visible_devices)
        if parent_visible_devices is not None
        else _detect_cuda_visible_device_tokens()
    )
    if accelerator == "auto" and not available_tokens:
        return "auto"
    if accelerator in {"cuda", "gpu"} and not available_tokens:
        raise ValueError(f"accelerator='{accelerator}' requested but no CUDA devices are available")

    selected_tokens = _select_cuda_visible_device_tokens(config.get("devices", "auto"), available_tokens)
    return str(len(selected_tokens))


def _validate_worker_backend(algorithm_definition: dict[str, Any]) -> None:
    algo_params = algorithm_definition.get("algorithm_parameters")
    if not isinstance(algo_params, dict):
        raise ValueError("Algorithm definition is missing algorithm_parameters")

    backend = algo_params.get("backend")
    if not isinstance(backend, str) or not backend.strip():
        raise ValueError("algorithm_parameters.backend must be a non-empty string")
    if backend.strip().lower() != "tensorflow":
        raise ValueError(f"Unsupported worker backend: {backend!r}; expected tensorflow")


def _build_worker_server_command(
    *,
    python_executable: str,
    runtime_cfg: dict[str, Any],
    model_path: Path,
    schema_path: Path,
    host: str,
    port: int,
    model_name: str,
    debug_include_tf_inputs: bool,
) -> list[str]:
    cmd = [
        str(python_executable),
        "-m",
        "hotvect.worker.litserve_server",
        "--model-path",
        str(model_path),
        "--schema-path",
        str(schema_path),
        "--model-name",
        str(model_name),
        "--host",
        host,
        "--port",
        str(port),
        "--accelerator",
        str(runtime_cfg.get("accelerator", "auto")),
        "--devices",
        _resolve_worker_server_litserve_devices_arg(runtime_cfg, os.environ.get("CUDA_VISIBLE_DEVICES")),
        "--workers-per-device",
        str(int(runtime_cfg.get("workers_per_device", 1))),
        "--request-timeout-seconds",
        str(float(runtime_cfg.get("request_timeout_ms", 30_000)) / 1000.0),
    ]
    if debug_include_tf_inputs:
        cmd.append("--debug-include-tf-inputs")
    return cmd


def _resolve_worker_serve_scope_config(
    algorithm_definition: dict[str, Any], scope: str
) -> tuple[str, str, dict[str, Any]]:
    algo_params = algorithm_definition.get("algorithm_parameters")
    if not isinstance(algo_params, dict):
        raise ValueError("Algorithm definition is missing algorithm_parameters")

    scoped_configs: dict[str, tuple[str, dict[str, Any]]] = {}
    for scope_name in ("realtime", "batch"):
        scope_node = algo_params.get(scope_name)
        if scope_node is None:
            continue
        if not isinstance(scope_node, dict):
            raise ValueError(f"algorithm_parameters.{scope_name} must be an object when present")
        litserve_cfg = scope_node.get("litserve")
        direct_workers_cfg = scope_node.get("direct_workers")
        if isinstance(litserve_cfg, dict):
            scoped_configs[scope_name] = ("litserve", copy.deepcopy(litserve_cfg))
            continue
        if litserve_cfg is not None:
            raise ValueError(f"algorithm_parameters.{scope_name}.litserve must be an object")
        if isinstance(direct_workers_cfg, dict):
            scoped_configs[scope_name] = ("direct_workers", copy.deepcopy(direct_workers_cfg))
            continue
        if direct_workers_cfg is not None:
            raise ValueError(f"algorithm_parameters.{scope_name}.direct_workers must be an object")

    def _scope_entry(scope_name: str) -> tuple[str, str, dict[str, Any]]:
        cfg = scoped_configs.get(scope_name)
        if cfg is None:
            raise ValueError(f"algorithm_parameters.{scope_name}.litserve or .direct_workers is not configured")
        return scope_name, cfg[0], cfg[1]

    if scope != "auto":
        if scope in {"realtime", "batch"}:
            return _scope_entry(scope)
        raise ValueError(f"No worker serve config found for scope '{scope}'")

    for scope_name in ("realtime", "batch"):
        cfg = scoped_configs.get(scope_name)
        if cfg is not None:
            return scope_name, cfg[0], cfg[1]

    raise ValueError(
        "Algorithm definition does not contain a usable worker serve config. "
        "Expected algorithm_parameters.{realtime,batch}.litserve or .direct_workers"
    )


class ServeCommand(BaseCommand):
    def supports_passthrough_args(self) -> bool:
        return True

    def get_name(self) -> str:
        return "serve"

    def get_help(self) -> str:
        return "Serve the full algorithm over HTTP for local debugging"

    def get_description(self) -> str:
        return "Start the full Java algorithm runtime over HTTP. Add --ui to enable the browser UI on the same server."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument(
            "--algorithm-jar", help="Path to algorithm JAR file (required in single-runtime local mode)"
        )
        parser.add_argument(
            "--algorithm-name",
            type=common._parse_algorithm_name,
            help="Algorithm name (matches algorithm definition) (required in single-runtime local mode)",
        )
        parser.add_argument(
            "--algorithm-override",
            help=common._ALGORITHM_OVERRIDE_HELP,
        )
        parser.add_argument(
            "--parameter-path",
            help="Path to parameter source directory or ZIP package from training (required in single-runtime local mode)",
        )
        parser.add_argument(
            "--local-runtime-config",
            help="Path to JSON file describing one or more local runtimes (alternative to --algorithm-jar/--algorithm-name/--parameter-path)",
        )
        parser.add_argument(
            "--composition",
            action="append",
            default=[],
            help="Path to a fixed-composition JSON document; repeat to serve several compositions side by side "
            "(alternative to --local-runtime-config and single-runtime options)",
        )
        common.add_domain_model_args(parser)
        parser.add_argument("--port", type=int, required=True, help="Port to bind to (required; must be non-zero)")
        parser.add_argument("--host", default="127.0.0.1", help="Host to bind to (default: 127.0.0.1)")
        parser.add_argument("--ui", action="store_true", help="Enable browser UI routes and static assets")
        parser.add_argument(
            "--source-path",
            help="Directory containing offline examples. Required with --ui.",
        )
        parser.add_argument(
            "--action-metadata-path",
            help="Directory containing action metadata keyed by action_id (UI only)",
        )
        parser.add_argument(
            "--demo-sqlite-path",
            help="SQLite cache path used by the UI mode",
        )
        parser.add_argument(
            "--default-select-json-path",
            help="Default JSON path selected in the UI editor (UI only)",
        )
        parser.add_argument(
            "--ui-start-query",
            help="Initial UI state as a demo share-link query string, without '?' (UI only)",
        )
        parser.add_argument(
            "--slot-assignments-json-path",
            help="Machine-form JSON path of recorded per-slot EMS assignments in each example (UI only)",
        )
        parser.add_argument(
            "--max-request-mib",
            type=int,
            default=256,
            help="Maximum request size accepted by the server in MiB (default: 256; must be 1-512)",
        )
        parser.add_argument(
            "--startup-timeout-seconds",
            type=int,
            default=120,
            help="Maximum time to wait for server health before failing (default: 120; must be positive)",
        )

    def execute(self, args: argparse.Namespace) -> None:
        port = _validate_network_port(args.port, zero_message="--port is required and must be non-zero")
        max_request_mib = _validate_max_request_mib(args.max_request_mib)
        startup_timeout_seconds = _validate_positive_int_option(
            args.startup_timeout_seconds,
            option_name="--startup-timeout-seconds",
        )
        if args.ui and not args.source_path:
            raise ValueError("--source-path is required with --ui")
        if not args.ui:
            if args.source_path:
                raise ValueError("--source-path is only supported with --ui")
            if args.action_metadata_path:
                raise ValueError("--action-metadata-path is only supported with --ui")
            if args.demo_sqlite_path:
                raise ValueError("--demo-sqlite-path is only supported with --ui")
            if args.default_select_json_path:
                raise ValueError("--default-select-json-path is only supported with --ui")
            if args.ui_start_query is not None:
                raise ValueError("--ui-start-query is only supported with --ui")
            if args.slot_assignments_json_path:
                raise ValueError("--slot-assignments-json-path is only supported with --ui")
        local_single_runtime_args = [
            ("algorithm_jar", "--algorithm-jar"),
            ("algorithm_name", "--algorithm-name"),
            ("algorithm_override", "--algorithm-override"),
            ("parameter_path", "--parameter-path"),
        ]
        if args.composition and args.local_runtime_config:
            raise ValueError("--composition cannot be combined with --local-runtime-config")
        if args.composition or args.local_runtime_config:
            _reject_args(args, local_single_runtime_args, mode_label="single-runtime local mode")
        else:
            _require_args(
                args,
                [
                    ("algorithm_jar", "--algorithm-jar"),
                    ("algorithm_name", "--algorithm-name"),
                    ("parameter_path", "--parameter-path"),
                ],
                mode_label="local algorithm mode",
            )

        host = _resolve_host(args.host)
        jvm_args = getattr(args, "_jvm_args", [])
        cmd = ["java"]
        normalized_jvm_args = normalize_runtime_jvm_args(jvm_args)
        cmd.extend(normalized_jvm_args)
        server_jar_path = common._hotvectjar_module().HOTVECT_ALGORITHM_DEMO_JAR_PATH
        cmd.extend(
            [
                "-jar",
                str(server_jar_path),
                "--host",
                host,
                "--port",
                str(port),
                "--max-request-mib",
                str(max_request_mib),
            ]
        )
        if args.composition:
            for composition in args.composition:
                cmd.extend(["--composition", str(composition)])
        elif args.local_runtime_config:
            cmd.extend(["--local-runtime-config", str(args.local_runtime_config)])
        else:
            cmd.extend(
                [
                    "--algorithm-jar",
                    str(args.algorithm_jar),
                    "--algorithm-name",
                    args.algorithm_name,
                    "--parameter-path",
                    str(args.parameter_path),
                ]
            )
            if args.algorithm_override:
                cmd.extend(["--algorithm-override", str(args.algorithm_override)])
        for domain_model_jar in args.domain_model_jar:
            cmd.extend(["--domain-model-jar", str(domain_model_jar)])
        if args.ui:
            cmd.append("--ui")
            cmd.extend(["--source-path", str(args.source_path)])
            if args.action_metadata_path:
                cmd.extend(["--action-metadata-path", str(args.action_metadata_path)])
            if args.demo_sqlite_path:
                cmd.extend(["--demo-sqlite-path", str(args.demo_sqlite_path)])
            if args.default_select_json_path:
                cmd.extend(["--default-select-json-path", str(args.default_select_json_path)])
            if args.ui_start_query is not None:
                cmd.extend(["--ui-start-query", args.ui_start_query])
            if args.slot_assignments_json_path:
                cmd.extend(["--slot-assignments-json-path", str(args.slot_assignments_json_path)])

        _run_http_server_process(
            cmd,
            host=host,
            port=port,
            health_timeout_seconds=startup_timeout_seconds,
            health_request_timeout_seconds=2.0,
        )


class WorkerServeCommand(BaseCommand):
    def get_name(self) -> str:
        return "serve"

    def get_help(self) -> str:
        return "Serve the worker runtime only over HTTP"

    def get_description(self) -> str:
        return "Start a local LitServe worker HTTP endpoint using the backend declared in the algorithm definition. This bypasses JVM feature extraction and expects worker-ready feature rows."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--algorithm-jar", help="Path to algorithm JAR file (required)")
        parser.add_argument(
            "--algorithm-name",
            type=common._parse_algorithm_name,
            help="Model algorithm name (matches algorithm definition) (required)",
        )
        parser.add_argument(
            "--algorithm-override",
            help=common._ALGORITHM_OVERRIDE_HELP,
        )
        parser.add_argument("--parameter-path", help="Path to parameters ZIP from training (required)")
        parser.add_argument("--port", type=int, default=8000, help="Port to bind to (default: 8000; must be non-zero)")
        parser.add_argument("--host", default="127.0.0.1", help="Host to bind to (default: 127.0.0.1)")
        parser.add_argument(
            "--scope",
            choices=["auto", "realtime", "batch"],
            default="auto",
            help="Which scope to use. auto prefers realtime, then batch. hv worker serve prefers litserve, then falls back to direct_workers.",
        )
        parser.add_argument(
            "--debug-include-tf-inputs",
            action="store_true",
            help="Include normalized TensorFlow inputs in the LitServe response debug field (local TensorFlow only)",
        )
        parser.add_argument("--keep-temp-dir", action="store_true", help="Keep extracted model/schema temp directory")

    def execute(self, args: argparse.Namespace) -> None:
        import shutil

        _require_args(
            args,
            [
                ("algorithm_jar", "--algorithm-jar"),
                ("algorithm_name", "--algorithm-name"),
                ("parameter_path", "--parameter-path"),
            ],
            mode_label="worker serve",
        )
        port = _validate_network_port(
            args.port,
            zero_message="--port is required for local LitServe and must be non-zero",
        )

        algorithm_definition = common._load_effective_algorithm_definition(
            args.algorithm_jar,
            args.algorithm_name,
            args.algorithm_override,
        )
        _validate_worker_backend(algorithm_definition)
        selected_scope, selected_source, runtime_cfg = _resolve_worker_serve_scope_config(
            algorithm_definition, args.scope
        )
        logger.info("Using worker serve scope: %s (%s)", selected_scope, selected_source)
        model_name = str(runtime_cfg.get("model_name", args.algorithm_name))

        temp_dir = Path(tempfile.mkdtemp(prefix="hv-worker-serve-"))
        keep_temp_dir = bool(args.keep_temp_dir or runtime_cfg.get("keep_temp_dir", False))

        clean_exit = False
        try:
            model_path, schema_path = _extract_model_and_schema_from_parameters(
                args.parameter_path,
                args.algorithm_name,
                str(temp_dir),
            )
            env = os.environ.copy()
            env["PYTHONUNBUFFERED"] = "1"
            python_root = Path(__file__).resolve().parents[2]
            existing_pythonpath = env.get("PYTHONPATH", "")
            env["PYTHONPATH"] = f"{python_root}:{existing_pythonpath}" if existing_pythonpath else str(python_root)

            env_overrides = _stringify_env_overrides(
                runtime_cfg.get("env"),
                field_name=f"algorithm_parameters.{selected_scope}.{selected_source}.env",
            )
            env.update(env_overrides)
            env["CUDA_VISIBLE_DEVICES"] = _resolve_worker_server_cuda_visible_devices(
                runtime_cfg,
                os.environ.get("CUDA_VISIBLE_DEVICES"),
            )

            python_executable = (
                os.environ.get("HOTVECT_PYTHON_EXECUTABLE") or runtime_cfg.get("python_executable") or sys.executable
            )
            host = _resolve_host(args.host)
            debug_include_tf_inputs = bool(args.debug_include_tf_inputs)
            debug_cfg = runtime_cfg.get("debug")
            if isinstance(debug_cfg, dict):
                debug_include_tf_inputs = debug_include_tf_inputs or bool(debug_cfg.get("include_tf_inputs", False))
            cmd = _build_worker_server_command(
                python_executable=str(python_executable),
                runtime_cfg=runtime_cfg,
                model_path=model_path,
                schema_path=schema_path,
                host=host,
                port=port,
                model_name=model_name,
                debug_include_tf_inputs=debug_include_tf_inputs,
            )

            startup_timeout_ms = runtime_cfg.get("startup_timeout_ms", 30_000)
            if not isinstance(startup_timeout_ms, int):
                raise ValueError(f"startup_timeout_ms must be a positive integer, got: {startup_timeout_ms}")
            startup_timeout_ms = _validate_positive_int_option(
                startup_timeout_ms,
                option_name="startup_timeout_ms",
            )
            _run_http_server_process(
                cmd,
                host=host,
                port=port,
                health_timeout_seconds=max(1, int(startup_timeout_ms / 1000)),
                health_request_timeout_seconds=max(0.5, float(runtime_cfg.get("request_timeout_ms", 30_000)) / 1000.0),
                env=env,
            )
            clean_exit = True
        except KeyboardInterrupt:
            clean_exit = True
            raise
        finally:
            if keep_temp_dir:
                logger.info("Temp directory retained at: %s", temp_dir)
            elif clean_exit:
                shutil.rmtree(temp_dir, ignore_errors=True)
            else:
                logger.warning("Temp directory retained for debugging at: %s", temp_dir)


class WorkerCommand(BaseCommand):
    def __init__(self) -> None:
        self.serve_command = WorkerServeCommand()

    def get_name(self) -> str:
        return "worker"

    def get_help(self) -> str:
        return "Worker-runtime HTTP debugging utilities"

    def get_description(self) -> str:
        return "Utilities for worker-only debugging. These commands bypass JVM feature extraction and operate on the Python worker runtime directly."

    def add_arguments(self, parser: argparse.ArgumentParser) -> None:
        subparsers = parser.add_subparsers(dest="worker_command", required=True)
        serve_parser = subparsers.add_parser(
            "serve",
            help=self.serve_command.get_help(),
            description=self.serve_command.get_description(),
        )
        self.serve_command.add_arguments(serve_parser)

    def execute(self, args: argparse.Namespace) -> None:
        if args.worker_command == "serve":
            self.serve_command.execute(args)
            return
        raise ValueError(f"Unknown worker command: {args.worker_command}")
