import json
import runpy
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hotvect.experiment_management import commands as exp_commands
from hotvect.extra import config as hv_config
from hotvect.sagemaker.config import resolve_template_path


@pytest.fixture(scope="module")
def main():
    executable = Path(__file__).resolve().parents[3] / "bin" / "hv"
    return runpy.run_path(str(executable))["main"]


def write(path, value):
    path.write_text(json.dumps(value))
    return path


@pytest.mark.parametrize("wrapped", [False, True])
def test_selected_file_replaces_default_and_selection_ends_with_invocation(
    main, tmp_path, monkeypatch, capsys, wrapped
):
    home_config = {"directories": {"output_base_dir": "home"}, "only_home": True}
    selected_config = {"directories": {"output_base_dir": "selected"}}
    home = write(tmp_path / "home.json", {"config": home_config} if wrapped else home_config)
    selected = write(tmp_path / "selected.json", {"config": selected_config} if wrapped else selected_config)
    monkeypatch.setattr(hv_config, "DEFAULT_CONFIG_PATH", home)
    assert main(["--config-path", str(selected), "config", "show"]) == 0
    assert json.loads(capsys.readouterr().out)["config"] == {"directories": {"output_base_dir": "selected"}}
    assert main(["config", "show"]) == 0
    assert json.loads(capsys.readouterr().out)["config"]["only_home"] is True


@pytest.mark.parametrize(
    "document, expected",
    [
        ({"config": {"nested": True}, "outer": True}, {"nested": True}),
        ({"config": {}, "outer": True}, {}),
        ({"config": None, "outer": True}, {"config": None, "outer": True}),
        ({"config": [], "outer": True}, {"config": [], "outer": True}),
        ({"config": {"config": {"nested": True}}}, {"config": {"nested": True}}),
    ],
)
def test_config_wrapper_preserves_baseline_shape_semantics(tmp_path, monkeypatch, document, expected):
    path = write(tmp_path / "config.json", document)
    monkeypatch.setattr(hv_config, "DEFAULT_CONFIG_PATH", path)
    assert hv_config.load_config() == expected
    with hv_config.use_config_path(path):
        assert hv_config.load_config() == expected


@pytest.fixture
def exp_client(monkeypatch):
    client = MagicMock()
    client.get_slots.return_value = []
    factory = MagicMock(return_value=client)
    monkeypatch.setattr(exp_commands, "ExperimentManagementClient", factory)
    monkeypatch.setattr(exp_commands, "CommandTokenProvider", MagicMock())
    return factory


@pytest.mark.parametrize("placement", ["global", "exp"])
@pytest.mark.parametrize("wrapped", [False, True])
def test_exp_config_selector_uses_selected_settings_and_restores_default(
    main, tmp_path, monkeypatch, exp_client, capsys, placement, wrapped
):
    home = write(
        tmp_path / "home.json",
        {"experiment_management": {"url": "https://default.invalid", "token_provider_command": "default-token"}},
    )
    config = {
        "experiment_management": {
            "url": "https://selected.invalid",
            "token_provider_command": "selected-token",
            "connect_timeout_seconds": 6.0,
            "read_timeout_seconds": 17.5,
        }
    }
    selected = write(tmp_path / "selected.json", {"config": config} if wrapped else config)
    monkeypatch.setattr(hv_config, "DEFAULT_CONFIG_PATH", home)
    selector = ["--config-path", str(selected)]
    arguments = [*selector, "exp"] if placement == "global" else ["exp", *selector]

    assert main([*arguments, "slot", "list"]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "slots": []}
    assert exp_client.call_args.kwargs["base_url"] == "https://selected.invalid"
    assert exp_client.call_args.kwargs["connect_timeout"] == 6.0
    assert exp_client.call_args.kwargs["read_timeout"] == 17.5
    exp_commands.CommandTokenProvider.assert_called_once_with(command="selected-token", ttl_seconds=3600.0)
    assert hv_config.get_config_path() == home
    assert main(["exp", "slot", "list"]) == 0
    assert exp_client.call_args.kwargs["base_url"] == "https://default.invalid"


def test_exp_config_selector_overrides_global_without_reading_or_merging_it(main, tmp_path, exp_client):
    global_path = tmp_path / "global.json"
    global_path.write_text("not json")
    selected = write(
        tmp_path / "selected.json",
        {"experiment_management": {"url": "https://selected.invalid", "token_provider_command": "selected-token"}},
    )
    assert main(["--config-path", str(global_path), "exp", "--config-path", str(selected), "slot", "list"]) == 0
    assert exp_client.call_args.kwargs["base_url"] == "https://selected.invalid"


def test_direct_exp_config_path_selects_connection_and_online_results_defaults(tmp_path, exp_client):
    global_path = write(tmp_path / "global.json", {"directories": {"output_base_dir": "/global-output"}})
    output_path = tmp_path / "selected-output"
    selected = write(
        tmp_path / "selected.json",
        {
            "config": {
                "directories": {"output_base_dir": str(output_path)},
                "experiment_management": {
                    "url": "https://selected.invalid",
                    "token_provider_command": "selected-token",
                    "online_results": {"slots": {"slot-a": {"s3_base_prefix": "s3://selected/results/"}}},
                },
            }
        },
    )
    args = SimpleNamespace(config_path=str(selected), output_base_dir="", s3_base_prefix="")
    exp_client.return_value.get_slots.return_value = [SimpleNamespace(name="slot-a")]
    exp_client.return_value.get_experiments.return_value = [SimpleNamespace(experiment_id=1304)]
    with hv_config.use_config_path(global_path):
        client = exp_commands._create_client_from_args(args)
        assert exp_client.call_args.kwargs["base_url"] == "https://selected.invalid"
        assert (
            exp_commands._resolve_online_results_root_from_args(args) == output_path / "meta/online-evaluation-results"
        )
        assert (
            exp_commands._resolve_online_results_s3_base_prefix_from_args(args, client=client, experiment_id=1304)
            == "s3://selected/results/"
        )
        assert hv_config.get_config_path() == global_path

    args.output_base_dir = str(tmp_path / "cli-output")
    args.s3_base_prefix = "s3://cli/results/"
    assert (
        exp_commands._resolve_online_results_root_from_args(args)
        == tmp_path / "cli-output/meta/online-evaluation-results"
    )
    assert (
        exp_commands._resolve_online_results_s3_base_prefix_from_args(args, experiment_id=1304) == "s3://cli/results/"
    )


@pytest.mark.parametrize("contents", [None, "not json", "[]"])
def test_exp_config_selector_fails_when_consumed_and_restores_default(main, tmp_path, monkeypatch, contents):
    home = tmp_path / "absent-default.json"
    monkeypatch.setattr(hv_config, "DEFAULT_CONFIG_PATH", home)
    selected = tmp_path / "invalid.json"
    if contents is not None:
        selected.write_text(contents)
    with pytest.raises(FileNotFoundError if contents is None else ValueError):
        main(["exp", "--config-path", str(selected), "slot", "list"])
    assert hv_config.get_config_path() == home
    assert hv_config.try_load_config() is None


def test_config_init_writes_only_selected_file(main, tmp_path, monkeypatch, capsys):
    home = write(tmp_path / "home.json", {"untouched": True})
    selected = tmp_path / "selected.json"
    monkeypatch.setattr(hv_config, "DEFAULT_CONFIG_PATH", home)
    assert (
        main(
            [
                "--config-path",
                str(selected),
                "config",
                "init",
                "--data-base-dir",
                "/data",
                "--output-base-dir",
                "/output",
                "--scratch-dir",
                "/scratch",
            ]
        )
        == 0
    )
    assert json.loads(home.read_text()) == {"untouched": True}
    assert json.loads(selected.read_text())["directories"]["data_base_dir"] == "/data"


@pytest.mark.parametrize("contents", [None, "not json"])
def test_commands_without_config_inputs_do_not_read_the_file(main, tmp_path, capsys, contents):
    path = tmp_path / "unused.json"
    if contents is not None:
        path.write_text(contents)
    assert main(["--config-path", str(path), "qa", "criteria", "list"]) == 0
    assert "criteria" in json.loads(capsys.readouterr().out)


@pytest.mark.parametrize(
    "arguments",
    [
        ["--config", "unused.json", "config", "show"],
        ["schedule", "training", "tick", "--config", "unused.json"],
    ],
)
def test_unsupported_command_specific_and_abbreviated_selectors_are_rejected(main, arguments):
    with pytest.raises(SystemExit) as error:
        main(arguments)
    assert error.value.code == 2


def test_missing_explicit_file_fails_when_consumed_and_restores_default(main, tmp_path, monkeypatch):
    home = tmp_path / "absent-default.json"
    monkeypatch.setattr(hv_config, "DEFAULT_CONFIG_PATH", home)
    assert hv_config.try_load_config() is None
    with pytest.raises(FileNotFoundError):
        main(["--config-path", str(tmp_path / "missing.json"), "config", "show"])
    assert hv_config.get_config_path() == home
    with hv_config.use_config_path(tmp_path / "missing.json"):
        with pytest.raises(FileNotFoundError):
            hv_config.try_load_config()


@pytest.mark.parametrize("contents", ["not json", "[]"])
def test_invalid_explicit_file_fails_when_consumed(main, tmp_path, contents):
    selected = tmp_path / "invalid.json"
    selected.write_text(contents)
    with pytest.raises(ValueError):
        main(["--config-path", str(selected), "config", "show"])


def test_train_uses_selected_directory_defaults_and_cli_overrides(main, tmp_path, monkeypatch):
    from hotvect import pyhotvect

    selected = write(
        tmp_path / "selected.json",
        {
            "directories": {
                "data_base_dir": str(tmp_path / "data"),
                "output_base_dir": str(tmp_path / "config-output"),
            },
        },
    )
    context_factory = MagicMock()
    pipeline_factory = MagicMock()
    monkeypatch.setattr(pyhotvect, "AlgorithmPipelineContext", context_factory)
    monkeypatch.setattr(pyhotvect, "AlgorithmPipeline", pipeline_factory)
    assert (
        main(
            [
                "--config-path",
                str(selected),
                "algorithm",
                "train",
                "--algorithm-name",
                "example",
                "--algorithm-jar",
                str(tmp_path / "example.jar"),
                "--training-cutoff-time",
                "2000-04-14T00:00:00Z",
                "--output-base-dir",
                str(tmp_path / "cli-output"),
            ]
        )
        == 0
    )
    assert context_factory.call_args.kwargs["data_base_path"] == tmp_path / "data"
    assert context_factory.call_args.kwargs["output_base_path"] == tmp_path / "cli-output"
    pipeline_factory.return_value.run_all.assert_called_once_with()


def test_sagemaker_and_qa_defaults_use_same_selected_file(tmp_path):
    selected = write(
        tmp_path / "config.json",
        {
            "sagemaker": {"sagemaker_config_template": "/selected/template.json"},
            "qa": {"run": {"defaults": {"marker": "selected"}}},
        },
    )
    with hv_config.use_config_path(selected):
        assert resolve_template_path(None).path == Path("/selected/template.json")
        assert resolve_template_path("/explicit/template.json").path == Path("/explicit/template.json")
        assert hv_config.load_qa_run_defaults() == {"marker": "selected"}
        with ThreadPoolExecutor(max_workers=1) as pool:
            assert pool.submit(hv_config.get_config_path).result() == selected


def test_qa_child_process_inherits_absolute_selection_when_working_directory_changes(tmp_path, monkeypatch):
    from hotvect.qa.commands import run

    selected = write(tmp_path / "selected.json", {"from_parent": True})
    child_dir = tmp_path / "child"
    child_dir.mkdir()
    monkeypatch.chdir(tmp_path)

    def execute_child(cmd, *, log_path, cwd, env):
        result = subprocess.run(cmd, cwd=cwd, env=env, capture_output=True, text=True, check=True)
        return json.loads(result.stdout)

    monkeypatch.setattr(run, "_run_logged_command", execute_child)
    with hv_config.use_config_path(Path("selected.json")):
        result = run._run_hv(args=["config", "show"], log_path=tmp_path / "unused.log", cwd=child_dir)
    assert result["config"] == {"from_parent": True}
    assert result["config_path"] == str(selected)
