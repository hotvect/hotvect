import sys
from pathlib import Path

import pytest

import hotvect.hotvectjar
from hotvect.cli import common as cli_common
from hotvect.cli import main as cli_main
from hotvect.cli import serve as cli_serve


def test_local_effective_definition_loader_uses_offline_override_semantics(monkeypatch):
    captured = {}

    def _capture_loader(*args, **kwargs):
        captured["args"] = args
        captured["kwargs"] = kwargs
        return {"algorithm_name": "demo-algo"}

    monkeypatch.setattr(cli_common, "_shared_load_effective_algorithm_definition", _capture_loader)

    result = cli_common._load_effective_algorithm_definition("algo.jar", "demo-algo", "override.json")

    assert result == {"algorithm_name": "demo-algo"}
    assert captured == {
        "args": ("algo.jar", "demo-algo", "override.json"),
        "kwargs": {"offline": True},
    }


def test_hv_serve_uses_algorithm_demo_server(monkeypatch):
    captured = {}

    monkeypatch.setattr(hotvect.hotvectjar, "HOTVECT_ALGORITHM_DEMO_JAR_PATH", Path("/tmp/demo.jar"))

    def _capture_run(cmd, *, host, port, health_timeout_seconds, health_request_timeout_seconds, env=None):
        captured["cmd"] = cmd
        captured["host"] = host
        captured["port"] = port
        captured["env"] = env
        captured["health_timeout_seconds"] = health_timeout_seconds

    monkeypatch.setattr(cli_serve, "_run_http_server_process", _capture_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--parameter-path",
            "params.zip",
            "--port",
            "8080",
            "--host",
            "0.0.0.0",
            "--",
            "-Xmx2g",
        ],
    )

    cli_main.main()

    cmd = captured["cmd"]
    assert cmd[:2] == ["java", "-Xmx2g"]
    assert cmd[cmd.index("-jar") + 1] == "/tmp/demo.jar"
    assert "--ui" not in cmd
    assert cmd[cmd.index("--algorithm-name") + 1] == "demo-algo"
    assert cmd[cmd.index("--host") + 1] == "0.0.0.0"
    assert cmd[cmd.index("--parameter-path") + 1] == "params.zip"
    assert captured["host"] == "0.0.0.0"
    assert captured["port"] == 8080
    assert captured["health_timeout_seconds"] == 120
    assert captured["env"] is None


def test_hv_serve_uses_default_runtime_jvm_args_without_passthrough(monkeypatch):
    captured = {}

    monkeypatch.setattr(hotvect.hotvectjar, "HOTVECT_ALGORITHM_DEMO_JAR_PATH", Path("/tmp/demo.jar"))

    def _capture_run(cmd, *, host, port, health_timeout_seconds, health_request_timeout_seconds, env=None):
        captured["cmd"] = cmd

    monkeypatch.setattr(cli_serve, "_run_http_server_process", _capture_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--parameter-path",
            "params.zip",
            "--port",
            "8080",
        ],
    )

    cli_main.main()

    assert captured["cmd"][1:3] == ["-XX:MaxRAMPercentage=80", "-XX:+ExitOnOutOfMemoryError"]


def test_hv_serve_ui_passes_ui_flags(monkeypatch, tmp_path: Path):
    captured = {}

    monkeypatch.setattr(hotvect.hotvectjar, "HOTVECT_ALGORITHM_DEMO_JAR_PATH", Path("/tmp/demo.jar"))

    def _capture_run(cmd, *, host, port, health_timeout_seconds, health_request_timeout_seconds, env=None):
        captured["cmd"] = cmd
        captured["host"] = host
        captured["port"] = port

    monkeypatch.setattr(cli_serve, "_run_http_server_process", _capture_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--parameter-path",
            "params.zip",
            "--port",
            "8081",
            "--ui",
            "--source-path",
            str(tmp_path / "examples"),
            "--action-metadata-path",
            str(tmp_path / "metadata"),
            "--demo-sqlite-path",
            str(tmp_path / "demo.db"),
            "--default-select-json-path",
            ".relevance_request.context",
            "--ui-start-query",
            "example=0&compare_example=1&control=query%3Dcoat",
            "--max-request-mib",
            "512",
        ],
    )

    cli_main.main()

    cmd = captured["cmd"]
    assert cmd[cmd.index("-jar") + 1] == "/tmp/demo.jar"
    assert "--ui" in cmd
    assert cmd[cmd.index("--source-path") + 1] == str(tmp_path / "examples")
    assert cmd[cmd.index("--action-metadata-path") + 1] == str(tmp_path / "metadata")
    assert cmd[cmd.index("--demo-sqlite-path") + 1] == str(tmp_path / "demo.db")
    assert cmd[cmd.index("--default-select-json-path") + 1] == ".relevance_request.context"
    assert cmd[cmd.index("--ui-start-query") + 1] == "example=0&compare_example=1&control=query%3Dcoat"
    assert cmd[cmd.index("--max-request-mib") + 1] == "512"


def test_hv_serve_passes_custom_startup_timeout(monkeypatch):
    captured = {}

    monkeypatch.setattr(hotvect.hotvectjar, "HOTVECT_ALGORITHM_DEMO_JAR_PATH", Path("/tmp/demo.jar"))

    def _capture_run(cmd, *, host, port, health_timeout_seconds, health_request_timeout_seconds, env=None):
        captured["cmd"] = cmd
        captured["health_timeout_seconds"] = health_timeout_seconds

    monkeypatch.setattr(cli_serve, "_run_http_server_process", _capture_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--parameter-path",
            "params.zip",
            "--startup-timeout-seconds",
            "300",
            "--port",
            "8080",
        ],
    )

    cli_main.main()

    assert captured["health_timeout_seconds"] == 300


def test_hv_serve_local_runtime_config_passes_runtime_config(monkeypatch, tmp_path: Path):
    captured = {}

    monkeypatch.setattr(hotvect.hotvectjar, "HOTVECT_ALGORITHM_DEMO_JAR_PATH", Path("/tmp/demo.jar"))

    def _capture_run(cmd, *, host, port, health_timeout_seconds, health_request_timeout_seconds, env=None):
        captured["cmd"] = cmd
        captured["host"] = host
        captured["port"] = port

    monkeypatch.setattr(cli_serve, "_run_http_server_process", _capture_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "serve",
            "--local-runtime-config",
            str(tmp_path / "local-runtimes.json"),
            "--port",
            "8082",
        ],
    )

    cli_main.main()

    cmd = captured["cmd"]
    assert cmd[cmd.index("--local-runtime-config") + 1] == str(tmp_path / "local-runtimes.json")
    assert "--algorithm-jar" not in cmd
    assert "--algorithm-name" not in cmd
    assert "--parameter-path" not in cmd
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8082


def test_hv_serve_passes_each_composition_domain_model_jar_and_demo_paths(monkeypatch, tmp_path: Path):
    captured = {}

    monkeypatch.setattr(hotvect.hotvectjar, "HOTVECT_ALGORITHM_DEMO_JAR_PATH", Path("/tmp/demo.jar"))

    def _capture_run(cmd, *, host, port, health_timeout_seconds, health_request_timeout_seconds, env=None):
        captured["cmd"] = cmd

    monkeypatch.setattr(cli_serve, "_run_http_server_process", _capture_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "serve",
            "--composition",
            str(tmp_path / "a.json"),
            "--composition",
            str(tmp_path / "b.json"),
            "--domain-model-jar",
            str(tmp_path / "domain.jar"),
            "--domain-model-jar",
            str(tmp_path / "runtime.jar"),
            "--ui",
            "--source-path",
            str(tmp_path / "examples"),
            "--slot-assignments-json-path",
            ".debug__json.slot_assignments",
            "--port",
            "8083",
        ],
    )

    cli_main.main()

    cmd = captured["cmd"]
    compositions = [cmd[index + 1] for index, arg in enumerate(cmd) if arg == "--composition"]
    assert compositions == [str(tmp_path / "a.json"), str(tmp_path / "b.json")]
    domain_model_jars = [cmd[index + 1] for index, arg in enumerate(cmd) if arg == "--domain-model-jar"]
    assert domain_model_jars == [str(tmp_path / "domain.jar"), str(tmp_path / "runtime.jar")]
    assert cmd.index("--domain-model-jar") > cmd.index("-jar")
    assert "--algorithm-jar" not in cmd
    assert cmd[cmd.index("--slot-assignments-json-path") + 1] == ".debug__json.slot_assignments"


def test_hv_serve_rejects_composition_with_local_runtime_config(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "serve",
            "--composition",
            str(tmp_path / "a.json"),
            "--local-runtime-config",
            str(tmp_path / "local-runtimes.json"),
            "--port",
            "8082",
        ],
    )

    with pytest.raises(ValueError, match="--composition cannot be combined with --local-runtime-config"):
        cli_main.main()


def test_hv_serve_rejects_mixed_single_runtime_flags_with_local_runtime_config(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--local-runtime-config",
            str(tmp_path / "local-runtimes.json"),
            "--port",
            "8082",
        ],
    )

    with pytest.raises(ValueError, match="--algorithm-jar is only supported in single-runtime local mode"):
        cli_main.main()


def test_hv_serve_rejects_source_path_without_ui(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--parameter-path",
            "params.zip",
            "--port",
            "8081",
            "--source-path",
            str(tmp_path / "examples"),
        ],
    )

    with pytest.raises(ValueError, match="--source-path is only supported with --ui"):
        cli_main.main()


def test_hv_serve_rejects_removed_action_image_path(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--parameter-path",
            "params.zip",
            "--action-image-path",
            str(tmp_path / "images"),
            "--port",
            "8080",
        ],
    )

    with pytest.raises(SystemExit):
        cli_main.main()
    assert "--action-image-path" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("option", "value"),
    [("--default-select-json-path", ".foo.bar"), ("--ui-start-query", "example=0")],
)
def test_hv_serve_rejects_ui_start_options_without_ui(monkeypatch, option, value):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--parameter-path",
            "params.zip",
            option,
            value,
            "--port",
            "8080",
        ],
    )

    with pytest.raises(ValueError, match=f"{option} is only supported with --ui"):
        cli_main.main()


def test_hv_serve_rejects_invalid_max_request_mib(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--parameter-path",
            "params.zip",
            "--max-request-mib",
            "513",
            "--port",
            "8080",
        ],
    )

    with pytest.raises(ValueError, match="--max-request-mib must be between 1 and 512, got 513"):
        cli_main.main()


def test_hv_serve_rejects_non_positive_startup_timeout(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--parameter-path",
            "params.zip",
            "--startup-timeout-seconds",
            "0",
            "--port",
            "8080",
        ],
    )

    with pytest.raises(ValueError, match="--startup-timeout-seconds must be a positive integer, got 0"):
        cli_main.main()


def test_hv_worker_serve_uses_tensorflow_backend_from_algo_def(monkeypatch, tmp_path: Path):
    captured = {}
    monkeypatch.setenv("PYTHONPATH", "/existing/python")

    monkeypatch.setattr(
        cli_common,
        "_load_effective_algorithm_definition",
        lambda *_args, **_kwargs: {
            "algorithm_name": "demo-model",
            "algorithm_parameters": {
                "backend": "tensorflow",
                "realtime": {
                    "litserve": {
                        "python_executable": "/usr/bin/python3",
                        "env": {"FOO": "bar"},
                        "accelerator": "cpu",
                        "devices": "auto",
                        "workers_per_device": 1,
                        "startup_timeout_ms": 45000,
                        "request_timeout_ms": 31000,
                    }
                },
            },
        },
    )
    monkeypatch.setattr(
        cli_serve,
        "_extract_model_and_schema_from_parameters",
        lambda *_args, **_kwargs: (tmp_path / "model_parameter", tmp_path / "encoded-schema-description"),
    )

    def _capture_run(cmd, *, host, port, health_timeout_seconds, health_request_timeout_seconds, env=None):
        captured["cmd"] = cmd
        captured["host"] = host
        captured["port"] = port
        captured["health_timeout_seconds"] = health_timeout_seconds
        captured["env"] = env
        captured["health_request_timeout_seconds"] = health_request_timeout_seconds

    monkeypatch.setattr(cli_serve, "_run_http_server_process", _capture_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "worker",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-model",
            "--parameter-path",
            "params.zip",
            "--port",
            "8082",
        ],
    )

    cli_main.main()

    cmd = captured["cmd"]
    assert cmd[0] == "/usr/bin/python3"
    assert cmd[1:3] == ["-m", "hotvect.worker.litserve_server"]
    assert cmd[cmd.index("--model-name") + 1] == "demo-model"
    assert "--debug-include-tf-inputs" not in cmd
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8082
    assert captured["health_timeout_seconds"] == 45
    assert captured["health_request_timeout_seconds"] == 31
    assert captured["env"]["FOO"] == "bar"
    assert captured["env"]["CUDA_VISIBLE_DEVICES"] == ""
    assert captured["env"]["PYTHONPATH"] == f"{Path(hotvect.__file__).resolve().parent.parent}:/existing/python"
    assert captured["env"]["PYTHONUNBUFFERED"] == "1"


def test_hv_worker_serve_requires_algorithm_jar(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "worker",
            "serve",
            "--algorithm-name",
            "demo-model",
            "--parameter-path",
            "params.zip",
        ],
    )

    with pytest.raises(ValueError, match="--algorithm-jar is required in worker serve"):
        cli_main.main()


def test_hv_worker_serve_uses_batch_scope_debug_flag(monkeypatch, tmp_path: Path):
    captured = {}

    monkeypatch.setattr(
        cli_common,
        "_load_effective_algorithm_definition",
        lambda *_args, **_kwargs: {
            "algorithm_name": "demo-model",
            "algorithm_parameters": {
                "backend": "tensorflow",
                "realtime": {
                    "litserve": {
                        "python_executable": "/usr/bin/python3",
                        "accelerator": "cpu",
                        "devices": "auto",
                        "workers_per_device": 1,
                        "startup_timeout_ms": 45000,
                        "debug": {"include_tf_inputs": False},
                    }
                },
                "batch": {
                    "litserve": {
                        "python_executable": "/usr/bin/python3",
                        "accelerator": "cpu",
                        "devices": "auto",
                        "workers_per_device": 1,
                        "startup_timeout_ms": 33000,
                        "debug": {"include_tf_inputs": True},
                    }
                },
            },
        },
    )
    monkeypatch.setattr(
        cli_serve,
        "_extract_model_and_schema_from_parameters",
        lambda *_args, **_kwargs: (tmp_path / "model_parameter", tmp_path / "encoded-schema-description"),
    )

    def _capture_run(cmd, *, host, port, health_timeout_seconds, health_request_timeout_seconds, env=None):
        captured["cmd"] = cmd
        captured["health_timeout_seconds"] = health_timeout_seconds

    monkeypatch.setattr(cli_serve, "_run_http_server_process", _capture_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "worker",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-model",
            "--parameter-path",
            "params.zip",
            "--port",
            "8083",
            "--scope",
            "batch",
        ],
    )

    cli_main.main()

    assert "--debug-include-tf-inputs" in captured["cmd"]
    assert captured["health_timeout_seconds"] == 33


def test_hv_worker_serve_requires_backend_in_algo_def(monkeypatch):
    monkeypatch.setattr(
        cli_common,
        "_load_effective_algorithm_definition",
        lambda *_args, **_kwargs: {
            "algorithm_name": "demo-model",
            "algorithm_parameters": {
                "realtime": {"litserve": {}},
            },
        },
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "worker",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-model",
            "--parameter-path",
            "params.zip",
            "--port",
            "8082",
        ],
    )

    with pytest.raises(ValueError, match="algorithm_parameters.backend must be a non-empty string"):
        cli_main.main()


def test_hv_worker_serve_auto_prefers_realtime_litserve_scope(monkeypatch, tmp_path: Path):
    captured = {}

    monkeypatch.setattr(
        cli_common,
        "_load_effective_algorithm_definition",
        lambda *_args, **_kwargs: {
            "algorithm_name": "demo-model",
            "algorithm_parameters": {
                "backend": "tensorflow",
                "batch": {
                    "litserve": {
                        "python_executable": "/usr/bin/python3",
                        "accelerator": "cpu",
                        "startup_timeout_ms": 33000,
                    }
                },
                "realtime": {
                    "litserve": {
                        "python_executable": "/usr/bin/python3",
                        "accelerator": "cpu",
                        "startup_timeout_ms": 47000,
                    }
                },
            },
        },
    )
    monkeypatch.setattr(
        cli_serve,
        "_extract_model_and_schema_from_parameters",
        lambda *_args, **_kwargs: (tmp_path / "model_parameter", tmp_path / "encoded-schema-description"),
    )

    def _capture_run(cmd, *, host, port, health_timeout_seconds, health_request_timeout_seconds, env=None):
        captured["cmd"] = cmd
        captured["health_timeout_seconds"] = health_timeout_seconds

    monkeypatch.setattr(cli_serve, "_run_http_server_process", _capture_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "worker",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-model",
            "--parameter-path",
            "params.zip",
            "--port",
            "8084",
        ],
    )

    cli_main.main()

    assert captured["cmd"][1:3] == ["-m", "hotvect.worker.litserve_server"]
    assert captured["health_timeout_seconds"] == 47


def test_hv_worker_serve_falls_back_to_direct_workers_scope(monkeypatch, tmp_path: Path):
    captured = {}

    monkeypatch.setattr(
        cli_common,
        "_load_effective_algorithm_definition",
        lambda *_args, **_kwargs: {
            "algorithm_name": "demo-model",
            "algorithm_parameters": {
                "backend": "tensorflow",
                "batch": {
                    "direct_workers": {
                        "python_executable": "/usr/bin/python3",
                        "accelerator": "cpu",
                        "devices": "auto",
                        "workers_per_device": 1,
                        "startup_timeout_ms": 21000,
                    }
                },
            },
        },
    )
    monkeypatch.setattr(
        cli_serve,
        "_extract_model_and_schema_from_parameters",
        lambda *_args, **_kwargs: (tmp_path / "model_parameter", tmp_path / "encoded-schema-description"),
    )
    monkeypatch.setattr(
        cli_serve,
        "_run_http_server_process",
        lambda cmd, **kwargs: captured.update({"cmd": cmd, **kwargs}),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "worker",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-model",
            "--parameter-path",
            "params.zip",
            "--port",
            "8085",
        ],
    )

    cli_main.main()

    assert captured["cmd"][1:3] == ["-m", "hotvect.worker.litserve_server"]
    assert captured["health_timeout_seconds"] == 21


def test_select_cuda_visible_device_tokens_rejects_fractional_count():
    with pytest.raises(ValueError, match="devices numeric value must be an integer"):
        cli_serve._select_cuda_visible_device_tokens(1.5, ["0", "1"])


def test_hv_worker_serve_rejects_unsupported_backend(monkeypatch):
    monkeypatch.setattr(
        cli_common,
        "_load_effective_algorithm_definition",
        lambda *_args, **_kwargs: {"algorithm_parameters": {"backend": "example"}},
    )
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "worker",
            "serve",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "example-model",
            "--parameter-path",
            "params.zip",
            "--port",
            "18080",
        ],
    )

    with pytest.raises(ValueError, match="Unsupported worker backend: 'example'; expected tensorflow"):
        cli_main.main()
