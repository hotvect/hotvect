"""Task-local configuration must reach QA's child commands without user config edits."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from hotvect.extra import config
from hotvect.sagemaker.config import resolve_template_path


def test_task_config_replaces_user_defaults_and_reaches_child_process(monkeypatch, tmp_path):
    user_config = tmp_path / "user.json"
    user_config.write_text(json.dumps({"qa": {"run": {"system_performance": {"trials": 7}}}}))
    task_config = tmp_path / "task.json"
    task_config.write_text(json.dumps({"qa": {"run": {"system_performance": {"trials": 3}}}}))
    monkeypatch.setattr(config, "DEFAULT_CONFIG_PATH", user_config)
    monkeypatch.setenv("HOTVECT_CONFIG", str(task_config))

    assert config.load_qa_run_system_performance() == {"trials": 3}
    child = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json; from hotvect.extra.config import load_qa_run_system_performance; "
            "print(json.dumps(load_qa_run_system_performance()))",
        ],
        cwd=tmp_path.parent,
        check=True,
        capture_output=True,
        text=True,
    )
    assert json.loads(child.stdout) == {"trials": 3}
    assert json.loads(user_config.read_text())["qa"]["run"]["system_performance"]["trials"] == 7


def test_explicit_missing_config_is_not_ignored(monkeypatch, tmp_path):
    monkeypatch.setenv("HOTVECT_CONFIG", str(tmp_path / "missing.json"))
    with pytest.raises(FileNotFoundError, match="missing.json"):
        config.try_load_config()
    with pytest.raises(FileNotFoundError, match="missing.json"):
        resolve_template_path(None)


def test_sagemaker_template_uses_same_task_config(monkeypatch, tmp_path):
    task_config = tmp_path / "task.json"
    template = tmp_path / "sagemaker.json"
    task_config.write_text(json.dumps({"sagemaker": {"sagemaker_config_template": str(template)}}))
    monkeypatch.setenv("HOTVECT_CONFIG", str(task_config))
    assert resolve_template_path(None).path == template


def test_cli_path_overrides_environment_and_reaches_child_commands(monkeypatch, tmp_path):
    environment_config = tmp_path / "environment.json"
    environment_config.write_text(json.dumps({"sagemaker": {"sagemaker_config_template": "environment"}}))
    cli_config = tmp_path / "cli.json"
    cli_config.write_text(json.dumps({"sagemaker": {"sagemaker_config_template": "cli"}}))
    monkeypatch.setenv("HOTVECT_CONFIG", str(environment_config))

    with config.use_config_path(cli_config):
        assert resolve_template_path(None).path == Path("cli")
        child = subprocess.run(
            [sys.executable, str(Path(__file__).parents[3] / "bin/hv"), *config.config_cli_args(), "config", "show"],
            check=True,
            capture_output=True,
            text=True,
        )
        assert json.loads(child.stdout)["config"]["sagemaker"]["sagemaker_config_template"] == "cli"

    assert resolve_template_path(None).path == Path("environment")


@pytest.mark.parametrize("path", ["", "   "])
def test_empty_config_override_is_rejected(monkeypatch, path):
    monkeypatch.setenv("HOTVECT_CONFIG", path)
    with pytest.raises(ValueError, match="HOTVECT_CONFIG"):
        config.try_load_config()
