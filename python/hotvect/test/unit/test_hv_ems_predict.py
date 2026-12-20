import sys
from pathlib import Path

import pytest

from hotvect.cli import common as cli_common
from hotvect.cli import main as cli_main


def _base_args(tmp_path: Path) -> list[str]:
    return [
        "hv",
        "predict",
        "--ems-slot",
        "product-ranking",
        "--assignment-key-json-pointer",
        "/shared/user_id",
        "--source-path",
        "requests.jsonl",
        "--dest-path",
        "predictions",
        "--metadata-path",
        str(tmp_path / "metadata"),
    ]


@pytest.mark.parametrize("task", ["predict", "performance-test"])
def test_direct_source_passes_domain_model_jars(monkeypatch, tmp_path: Path, task: str) -> None:
    captured = {}

    def capture(cmd, metadata_dir, env=None):
        captured.update(cmd=cmd, metadata_dir=metadata_dir, env=env)

    monkeypatch.setattr(cli_common, "_tee_subprocess_output_to_metadata_dir", capture)
    monkeypatch.setattr(cli_common, "_enable_file_logging", lambda _path: None)
    args = [
        "hv",
        task,
        "--algorithm-jar",
        "algorithm.jar",
        "--algorithm-name",
        "ranker",
        "--domain-model-jar",
        "domain-a.jar",
        "--domain-model-jar",
        "domain-b.jar",
        "--source-path",
        "requests.jsonl",
        "--metadata-path",
        str(tmp_path / "metadata"),
    ]
    if task == "predict":
        args.extend(["--dest-path", "predictions"])
    monkeypatch.setattr(sys, "argv", args)

    cli_main.main()

    cmd = captured["cmd"]
    assert cmd[cmd.index("--algorithm-jar") : cmd.index("--metadata-path")] == [
        "--algorithm-jar",
        "algorithm.jar",
        "--algorithm-definition",
        "ranker",
        "--domain-model-jar",
        "domain-a.jar",
        "--domain-model-jar",
        "domain-b.jar",
    ]


def test_synthetic_ems_predict_passes_only_snapshot_arguments(monkeypatch, tmp_path: Path) -> None:
    captured = {}

    def capture(cmd, metadata_dir, env=None):
        captured.update(cmd=cmd, metadata_dir=metadata_dir, env=env)

    monkeypatch.setattr(cli_common, "_tee_subprocess_output_to_metadata_dir", capture)
    monkeypatch.setattr(cli_common, "_enable_file_logging", lambda _path: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            *_base_args(tmp_path),
            "--ems-state",
            "synthetic-ems.json",
            "--domain-model-jar",
            "product-domain.jar",
            "--domain-model-jar",
            "shared-types.jar",
            "--ordered",
        ],
    )

    cli_main.main()

    cmd = captured["cmd"]
    assert cmd[cmd.index("--ems-slot") : cmd.index("--ems-slot") + 8] == [
        "--ems-slot",
        "product-ranking",
        "--ems-state",
        "synthetic-ems.json",
        "--assignment-key-json-pointer",
        "/shared/user_id",
        "--domain-model-jar",
        "product-domain.jar",
    ]
    assert cmd.count("--domain-model-jar") == 2
    assert "--algorithm-jar" not in cmd
    assert "--algorithm-definition" not in cmd
    assert "--parameters" not in cmd
    assert captured["env"] is None


def test_pinned_ems_predict_does_not_load_ems_config_or_token(monkeypatch, tmp_path: Path) -> None:
    captured = {}
    from hotvect.experiment_management import auth, hotvect_config

    monkeypatch.setattr(
        hotvect_config,
        "load_experiment_management_hotvect_config",
        lambda: (_ for _ in ()).throw(AssertionError("prediction must not load EMS config")),
    )
    monkeypatch.setattr(
        auth,
        "CommandTokenProvider",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("prediction must not obtain an EMS token")),
    )
    monkeypatch.setattr(cli_common, "_enable_file_logging", lambda _path: None)

    def capture(cmd, metadata_dir, env=None):
        captured.update(cmd=cmd, metadata_dir=metadata_dir, env=env)

    monkeypatch.setattr(cli_common, "_tee_subprocess_output_to_metadata_dir", capture)
    monkeypatch.setattr(sys, "argv", [*_base_args(tmp_path), "--ems-state", "pinned-ems.json"])

    cli_main.main()

    cmd = captured["cmd"]
    assert "--ems-uri" not in cmd
    assert "--ems-connect-timeout-seconds" not in cmd
    assert "--ems-read-timeout-seconds" not in cmd
    assert captured["env"] is None


def test_ems_predict_requires_pinned_state(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(sys, "argv", _base_args(tmp_path))

    with pytest.raises(ValueError, match="--ems-state is required"):
        cli_main.main()


@pytest.mark.parametrize("task", ["predict", "encode"])
def test_fixed_composition_passes_no_ems_or_local_root_arguments(monkeypatch, tmp_path: Path, task: str) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "fixed-product-ranking.json").write_text("{}")
    captured = {}

    def capture(cmd, metadata_dir, env=None):
        captured.update(cmd=cmd, metadata_dir=metadata_dir, env=env)

    monkeypatch.setattr(cli_common, "_tee_subprocess_output_to_metadata_dir", capture)
    monkeypatch.setattr(cli_common, "_enable_file_logging", lambda _path: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            task,
            "--composition",
            "fixed-product-ranking.json",
            "--source-path",
            "requests.jsonl",
            "--dest-path",
            "predictions",
            "--metadata-path",
            str(tmp_path / "metadata"),
            "--domain-model-jar",
            "product-domain.jar",
        ],
    )

    cli_main.main()

    cmd = captured["cmd"]
    assert cmd[cmd.index("--composition") : cmd.index("--composition") + 4] == [
        "--composition",
        "fixed-product-ranking.json",
        "--domain-model-jar",
        "product-domain.jar",
    ]
    assert "--ems-slot" not in cmd
    assert "--assignment-key-json-pointer" not in cmd
    assert "--algorithm-jar" not in cmd
    assert "--algorithm-definition" not in cmd
    assert captured["env"] is None


def test_ems_performance_test_passes_only_snapshot_arguments(monkeypatch, tmp_path: Path) -> None:
    captured = {}

    def capture(cmd, metadata_dir, env=None):
        captured.update(cmd=cmd, metadata_dir=metadata_dir, env=env)

    monkeypatch.setattr(cli_common, "_tee_subprocess_output_to_metadata_dir", capture)
    monkeypatch.setattr(cli_common, "_enable_file_logging", lambda _path: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "performance-test",
            "--ems-slot",
            "product-ranking",
            "--ems-state",
            "synthetic-ems.json",
            "--assignment-key-json-pointer",
            "/shared/user_id",
            "--source-path",
            "requests.jsonl",
            "--metadata-path",
            str(tmp_path / "metadata"),
        ],
    )

    cli_main.main()

    cmd = captured["cmd"]
    assert "performance-test" in cmd
    assert cmd[cmd.index("--ems-slot") : cmd.index("--ems-slot") + 6] == [
        "--ems-slot",
        "product-ranking",
        "--ems-state",
        "synthetic-ems.json",
        "--assignment-key-json-pointer",
        "/shared/user_id",
    ]
    assert "--algorithm-jar" not in cmd
    assert "--algorithm-definition" not in cmd
    assert "--parameters" not in cmd
    assert captured["env"] is None


def test_fixed_composition_performance_test_passes_no_ems_or_local_root_arguments(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "fixed-product-ranking.json").write_text("{}")
    captured = {}

    def capture(cmd, metadata_dir, env=None):
        captured.update(cmd=cmd, metadata_dir=metadata_dir, env=env)

    monkeypatch.setattr(cli_common, "_tee_subprocess_output_to_metadata_dir", capture)
    monkeypatch.setattr(cli_common, "_enable_file_logging", lambda _path: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "performance-test",
            "--composition",
            "fixed-product-ranking.json",
            "--source-path",
            "requests.jsonl",
            "--metadata-path",
            str(tmp_path / "metadata"),
        ],
    )

    cli_main.main()

    cmd = captured["cmd"]
    assert "performance-test" in cmd
    assert cmd[cmd.index("--composition") : cmd.index("--composition") + 2] == [
        "--composition",
        "fixed-product-ranking.json",
    ]
    assert "--ems-slot" not in cmd
    assert "--algorithm-jar" not in cmd
    assert "--algorithm-definition" not in cmd
    assert "--parameters" not in cmd
    assert captured["env"] is None


@pytest.mark.parametrize(
    "extra_args, message",
    [
        (["--ems-state", "state.json", "--algorithm-jar", "algo.jar"], "cannot be combined"),
        (["--ems-state", "state.json", "--parameter-path", "params.zip"], "cannot be combined"),
    ],
)
def test_ems_predict_rejects_direct_algorithm_options(
    monkeypatch, tmp_path: Path, extra_args: list[str], message: str
) -> None:
    monkeypatch.setattr(sys, "argv", [*_base_args(tmp_path), *extra_args])

    with pytest.raises(ValueError, match=message):
        cli_main.main()


@pytest.mark.parametrize(
    "extra_args, message",
    [
        (["--ems-slot", "product-ranking"], "mutually exclusive"),
        (["--algorithm-jar", "algo.jar"], "cannot be combined"),
        (["--parameter-path", "params.zip"], "cannot be combined"),
    ],
)
def test_fixed_composition_predict_rejects_other_source_modes(
    monkeypatch, tmp_path: Path, extra_args: list[str], message: str
) -> None:
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "predict",
            "--composition",
            "composition.json",
            "--source-path",
            "requests.jsonl",
            "--dest-path",
            "predictions",
            "--metadata-path",
            str(tmp_path / "metadata"),
            *extra_args,
        ],
    )

    with pytest.raises(ValueError, match=message):
        cli_main.main()


def test_history_predict_passes_replay_pointers_without_live_ems_access(monkeypatch, tmp_path):
    captured = {}
    monkeypatch.setattr(
        cli_common,
        "_tee_subprocess_output_to_metadata_dir",
        lambda cmd, metadata_dir, env=None: captured.update(cmd=cmd),
    )
    monkeypatch.setattr(cli_common, "_enable_file_logging", lambda _path: None)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "algorithm",
            "predict",
            "--ems-slot",
            "search",
            "--ems-history",
            "history.json",
            "--request-time-json-pointer",
            "/time",
            "--debug-data-json-pointer",
            "/debug",
            "--assignment-key-json-pointer",
            "/key",
            "--source-path",
            "requests",
            "--dest-path",
            "predictions",
            "--metadata-path",
            str(tmp_path),
        ],
    )

    cli_main.main()

    command = captured["cmd"]
    for key, value in (
        ("--ems-history", "history.json"),
        ("--request-time-json-pointer", "/time"),
        ("--debug-data-json-pointer", "/debug"),
        ("--assignment-key-json-pointer", "/key"),
    ):
        assert command[command.index(key) + 1] == value
    assert "--ems-state" not in command
