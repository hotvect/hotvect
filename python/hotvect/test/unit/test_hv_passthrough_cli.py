import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import hotvect.hotvectjar
from hotvect.cli import common as cli_common
from hotvect.cli import main as cli_main
from hotvect.cli import sagemaker as cli_sagemaker
from hotvect.extra.commands.download_data_dependency import DataDependencyCommand


@pytest.mark.parametrize("namespace", [("algorithm", "generate-state"), ("generate-state",)])
@pytest.mark.parametrize("source", ["a,b", '["a","b"]', '{"events":["a","b"]}'])
def test_legacy_generation_preserves_source_arguments(monkeypatch, tmp_path, namespace, source):
    captured = []
    monkeypatch.setattr(
        cli_common, "_tee_subprocess_output_to_metadata_dir", lambda cmd, metadata_dir: captured.extend(cmd)
    )
    assert (
        cli_main.main(
            [
                *namespace,
                "--algorithm-jar",
                "algorithm.jar",
                "--algorithm-name",
                "state",
                "--source-path",
                source,
                "--dest-path",
                "state.bin",
                "--metadata-path",
                str(tmp_path / "meta"),
            ]
        )
        == 0
    )
    assert captured[captured.index("--source") + 1] == source
    assert captured[captured.index("--dest") + 1] == "state.bin"
    assert captured[captured.index("com.hotvect.offlineutils.commandline.Main") + 1] == "generate-state"


@pytest.mark.parametrize("task", ["generate-snapshot", "generate-patch"])
def test_snapshot_cli_routes_request_without_top_level_alias(monkeypatch, tmp_path, task):
    captured = []
    monkeypatch.setattr(
        cli_common,
        "_load_effective_algorithm_definition",
        lambda *args: {task.removeprefix("generate-") + "_generator_factory_classname": "example.FileFactory"},
    )
    monkeypatch.setattr(
        cli_common, "_tee_subprocess_output_to_metadata_dir", lambda cmd, metadata_dir: captured.extend(cmd)
    )
    assert (
        cli_main.main(
            [
                "algorithm",
                task,
                "--algorithm-jar",
                "algorithm.jar",
                "--algorithm-name",
                "state",
                "--request",
                "snapshot.json",
                "--metadata-path",
                str(tmp_path / "meta"),
            ]
        )
        == 0
    )
    assert captured[-2:] == ["--request", "snapshot.json"]
    assert captured[captured.index("com.hotvect.offlineutils.commandline.Main") + 1] == task
    _, canonical, aliases = cli_main._build_parser()
    assert task in canonical
    assert task not in aliases


def test_hv_encode_defaults_to_ordered_output():
    assert cli_common.resolve_local_output_ordering("encode", SimpleNamespace(ordered=False, unordered=False)) == (
        True,
        False,
    )


@pytest.mark.parametrize("sagemaker", [False, True])
def test_hv_composed_audit_uses_composition_parameters(monkeypatch, tmp_path, sagemaker):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "composition.json").write_text("{}")
    captured = {}
    monkeypatch.setattr(cli_common, "_tee_subprocess_output_to_metadata_dir", lambda cmd, _: captured.update(cmd=cmd))
    monkeypatch.setattr(cli_sagemaker, "_submit_one_shot_sagemaker_job", lambda **kwargs: captured.update(kwargs))
    args = [
        "algorithm",
        "audit",
        "--composition",
        "composition.json",
        "--domain-model-jar",
        "domain.jar",
        "--metadata-path",
        str(tmp_path / "meta"),
    ]
    args += (
        ["--sagemaker", "--source-s3-uri", "s3://bucket/source"]
        if sagemaker
        else ["--source-path", "input.jsonl", "--dest-path", str(tmp_path / "output")]
    )
    assert cli_main.main(args) == 0
    if sagemaker:
        assert captured["task"] == "audit"
        assert captured["algorithm_source"].composition_path == Path("composition.json")
    else:
        assert captured["cmd"][captured["cmd"].index("--composition") + 1] == "composition.json"
        assert "--parameters" not in captured["cmd"]


@pytest.mark.parametrize("command", [("algorithm", "audit"), ("audit",)])
def test_hv_audit_accepts_explicit_passthrough_after_double_dash(monkeypatch, tmp_path: Path, command: tuple[str, ...]):
    captured = {}

    monkeypatch.setattr(hotvect.hotvectjar, "HOTVECT_JAR_PATH", Path("/tmp/offline.jar"))

    def _capture_run(cmd, metadata_dir: Path, env=None):
        captured["cmd"] = cmd
        captured["metadata_dir"] = metadata_dir

    monkeypatch.setattr(cli_common, "_tee_subprocess_output_to_metadata_dir", _capture_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            *command,
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--source-path",
            "input.jsonl",
            "--dest-path",
            "out.jsonl",
            "--metadata-path",
            str(tmp_path / "meta"),
            "--",
            "-Xmx2g",
            "-Dfoo=bar",
        ],
    )

    cli_main.main()

    assert captured["cmd"][:3] == ["java", "-Xmx2g", "-Dfoo=bar"]
    assert captured["cmd"][captured["cmd"].index("com.hotvect.offlineutils.commandline.Main") + 1] == "audit"


def test_hv_data_dependencies_routes_to_canonical_command(monkeypatch):
    captured = {}

    def _capture_execute(self, args):
        captured["args"] = args

    monkeypatch.setattr(DataDependencyCommand, "execute_canonical", _capture_execute)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "data",
            "dependencies",
            "inspect",
            "--repo-url",
            "https://github.com/example/algorithm.git",
            "--git-reference",
            "main",
            "--scratch-dir",
            "/tmp/scratch",
            "--training-cutoff-time",
            "2000-01-07T00:00:00Z",
        ],
    )

    assert cli_main.main() == 0
    assert captured["args"].dependency_command == "inspect"
    assert captured["args"]._jvm_args == []


def test_hv_audit_uses_default_runtime_jvm_args_without_passthrough(monkeypatch, tmp_path: Path):
    captured = {}

    monkeypatch.setattr(hotvect.hotvectjar, "HOTVECT_JAR_PATH", Path("/tmp/offline.jar"))

    def _capture_run(cmd, metadata_dir: Path, env=None):
        captured["cmd"] = cmd

    monkeypatch.setattr(cli_common, "_tee_subprocess_output_to_metadata_dir", _capture_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "audit",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--source-path",
            "input.jsonl",
            "--dest-path",
            "out.jsonl",
            "--metadata-path",
            str(tmp_path / "meta"),
        ],
    )

    cli_main.main()

    assert captured["cmd"][1:3] == ["-XX:MaxRAMPercentage=80", "-XX:+ExitOnOutOfMemoryError"]


def test_hv_audit_rejects_conflicting_heap_caps(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(hotvect.hotvectjar, "HOTVECT_JAR_PATH", Path("/tmp/offline.jar"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "audit",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--source-path",
            "input.jsonl",
            "--dest-path",
            "out.jsonl",
            "--metadata-path",
            str(tmp_path / "meta"),
            "--",
            "-Xmx2g",
            "-XX:MaxRAMPercentage=80",
        ],
    )

    with pytest.raises(ValueError, match="Specify either -Xmx"):
        cli_main.main()


def test_hv_rejects_implicit_passthrough_without_double_dash(monkeypatch, capsys):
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
            "-Xmx2g",
        ],
    )

    with pytest.raises(SystemExit) as excinfo:
        cli_main.main()

    captured = capsys.readouterr()
    assert excinfo.value.code == 2
    assert "unrecognized arguments: -Xmx2g" in captured.err


def test_hv_rejects_passthrough_for_train(monkeypatch, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "train",
            "--algorithm-name",
            "demo-algo",
            "--algorithm-jar",
            "algo.jar",
            "--training-cutoff-time",
            "2000-01-07T00:00:00Z",
            "--",
            "-Xmx2g",
        ],
    )

    with pytest.raises(SystemExit) as excinfo:
        cli_main.main()

    captured = capsys.readouterr()
    assert excinfo.value.code == 2
    assert "does not accept passthrough arguments after '--'" in captured.err


def test_hv_rejects_unknown_flag_in_strict_mode(monkeypatch, capsys):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "train",
            "--algorithm-name",
            "demo-algo",
            "--algorithm-jar",
            "algo.jar",
            "--training-cutoff-time",
            "2000-01-07T00:00:00Z",
            "--dat-base-dir",
            "/tmp/data",
        ],
    )

    with pytest.raises(SystemExit) as excinfo:
        cli_main.main()

    captured = capsys.readouterr()
    assert excinfo.value.code == 2
    assert "unrecognized arguments: --dat-base-dir /tmp/data" in captured.err


def test_hv_predict_passes_ordering_flags_to_java(monkeypatch, tmp_path: Path):
    captured = {}

    monkeypatch.setattr(hotvect.hotvectjar, "HOTVECT_JAR_PATH", Path("/tmp/offline.jar"))

    def _capture_run(cmd, metadata_dir: Path, env=None):
        captured["cmd"] = cmd
        captured["metadata_dir"] = metadata_dir

    monkeypatch.setattr(cli_common, "_tee_subprocess_output_to_metadata_dir", _capture_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "predict",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--parameter-path",
            "params.zip",
            "--source-path",
            "input.jsonl",
            "--dest-path",
            "predictions",
            "--metadata-path",
            str(tmp_path / "meta"),
            "--ordered",
            "--writer-num-shards",
            "1",
        ],
    )

    cli_main.main()

    assert "--ordered" in captured["cmd"]
    assert "--writer-num-shards" in captured["cmd"]
    assert "1" in captured["cmd"]


def test_hv_audit_passes_unordered_flags_to_java(monkeypatch, tmp_path: Path):
    captured = {}

    monkeypatch.setattr(hotvect.hotvectjar, "HOTVECT_JAR_PATH", Path("/tmp/offline.jar"))

    def _capture_run(cmd, metadata_dir: Path, env=None):
        captured["cmd"] = cmd
        captured["metadata_dir"] = metadata_dir

    monkeypatch.setattr(cli_common, "_tee_subprocess_output_to_metadata_dir", _capture_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "audit",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--parameter-path",
            "params.zip",
            "--source-path",
            "input.jsonl",
            "--dest-path",
            "audit-output",
            "--metadata-path",
            str(tmp_path / "meta"),
            "--unordered",
            "--writer-num-shards",
            "8",
        ],
    )

    cli_main.main()

    assert "--unordered" in captured["cmd"]
    assert "--writer-num-shards" in captured["cmd"]
    assert "8" in captured["cmd"]


def test_hv_encode_passes_unordered_flags_to_java(monkeypatch, tmp_path: Path):
    captured = {}

    monkeypatch.setattr(hotvect.hotvectjar, "HOTVECT_JAR_PATH", Path("/tmp/offline.jar"))

    def _capture_run(cmd, metadata_dir: Path, env=None):
        captured["cmd"] = cmd
        captured["metadata_dir"] = metadata_dir

    monkeypatch.setattr(cli_common, "_tee_subprocess_output_to_metadata_dir", _capture_run)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "encode",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--source-path",
            "input.jsonl",
            "--dest-path",
            "encoded-output",
            "--metadata-path",
            str(tmp_path / "meta"),
            "--unordered",
            "--writer-num-shards",
            "8",
        ],
    )

    cli_main.main()

    assert "--unordered" in captured["cmd"]
    assert "--writer-num-shards" in captured["cmd"]
    assert "8" in captured["cmd"]
    assert "--ordered" not in captured["cmd"]


def test_hv_rejects_conflicting_order_flags_for_audit(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "audit",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--parameter-path",
            "params.zip",
            "--source-path",
            "input.jsonl",
            "--dest-path",
            "audit-output",
            "--ordered",
            "--unordered",
        ],
    )

    with pytest.raises(ValueError) as excinfo:
        cli_main.main()

    assert "At most one of --ordered and --unordered may be specified" in str(excinfo.value)


def test_hv_rejects_conflicting_order_flags_for_encode(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "encode",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--source-path",
            "input.jsonl",
            "--dest-path",
            "encoded-output",
            "--ordered",
            "--unordered",
        ],
    )

    with pytest.raises(ValueError) as excinfo:
        cli_main.main()

    assert "At most one of --ordered and --unordered may be specified" in str(excinfo.value)


def test_hv_rejects_multiple_writer_shards_for_ordered_predict(monkeypatch):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "predict",
            "--algorithm-jar",
            "algo.jar",
            "--algorithm-name",
            "demo-algo",
            "--parameter-path",
            "params.zip",
            "--source-path",
            "input.jsonl",
            "--dest-path",
            "prediction-output",
            "--ordered",
            "--writer-num-shards",
            "8",
        ],
    )

    with pytest.raises(ValueError) as excinfo:
        cli_main.main()

    assert "--writer-num-shards > 1 may only be used with --unordered" in str(excinfo.value)
