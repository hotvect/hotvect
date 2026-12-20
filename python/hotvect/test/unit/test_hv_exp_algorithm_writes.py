"""Initial training CLI; external services are local fakes."""

import argparse
import json
import runpy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hotvect.experiment_management import algorithm_operations as operations
from hotvect.experiment_management.commands import ExperimentCommand
from hotvect.extra import config as hv_config
from hotvect.test.unit.test_training_cli import document

TRAIN_ARGUMENTS = [
    "train",
    "--algorithm-name",
    "parent",
    "--algorithm-version",
    "1.0.0",
    "--training-cutoff-time",
    "2000-09-17T00:00:00Z",
]


def parse(arguments):
    parser = argparse.ArgumentParser()
    ExperimentCommand.register_parser(parser)
    return parser.parse_args(arguments)


def test_train_dispatches_only_the_named_operation(monkeypatch):
    client = object()
    monkeypatch.setattr("hotvect.experiment_management.commands._create_client_from_args", lambda _: client)
    execute = Mock()
    monkeypatch.setattr(operations, "execute", execute)
    args = parse(["algorithm", *TRAIN_ARGUMENTS])
    ExperimentCommand().execute(args)
    execute.assert_called_once_with(args, client)


@pytest.mark.parametrize("explicit_cutoff", [False, True])
def test_train_uses_registered_identity_shared_configuration_and_targeted_runner(
    monkeypatch, tmp_path, explicit_cutoff
):
    config_path = tmp_path / "config.json"
    config = document()
    config["experiment_management"]["worker_token_secret_id"] = "dev/ems/token"
    config_path.write_text(json.dumps(config))
    session = Mock()
    monkeypatch.setattr(operations.boto3, "Session", Mock(return_value=session))
    runtime = SimpleNamespace(train=Mock(return_value={"ok": True}))
    build = Mock(return_value=runtime)
    monkeypatch.setattr(operations, "build_runtime", build)
    client = object()
    with hv_config.use_config_path(config_path):
        arguments = TRAIN_ARGUMENTS if explicit_cutoff else TRAIN_ARGUMENTS[:-2]
        result = operations.train_algorithm(parse(["algorithm", *arguments]), client)
    assert result == {"ok": True}
    operations.boto3.Session.assert_called_once_with(profile_name="training", region_name="eu-central-1")
    assert [call.args[0] for call in session.client.call_args_list] == ["s3", "sagemaker"]
    assert build.call_args.kwargs["ems"] is client
    assert build.call_args.args[0].parameter_store == "s3://test/hotvect/parameters"
    runtime.train.assert_called_once_with(
        {
            "algorithm": "parent@1.0.0",
            **({"training_cutoff_time": "2000-09-17T00:00:00+00:00"} if explicit_cutoff else {}),
        },
        ems_uri="https://ems.invalid",
        token_secret_id="dev/ems/token",
    )


def test_train_requires_worker_credentials_before_aws_access(monkeypatch):
    config = document()
    del config["experiment_management"]["worker_token_secret_id"]
    monkeypatch.setattr(hv_config, "load_config", lambda: config)
    session = Mock(side_effect=AssertionError("No AWS access before checking worker configuration"))
    monkeypatch.setattr(operations, "_session", session)
    with pytest.raises(ValueError, match="worker_token_secret_id"):
        operations.train_algorithm(parse(["algorithm", *TRAIN_ARGUMENTS]), object())
    session.assert_not_called()


def test_public_cli_uses_global_config(monkeypatch, tmp_path):
    main = runpy.run_path(str(Path(__file__).parents[3] / "bin/hv"))["main"]
    config_path = tmp_path / "config.json"
    config_path.write_text(json.dumps(document()))
    client = object()
    monkeypatch.setattr(operations, "execute", lambda _args, _client: None)
    selected = []

    def create_client(_args):
        selected.append(hv_config.load_config()["experiment_management"]["url"])
        return client

    monkeypatch.setattr("hotvect.experiment_management.commands._create_client_from_args", create_client)
    assert main(["--config-path", str(config_path), "exp", "algorithm", *TRAIN_ARGUMENTS]) == 0
    assert selected == ["https://ems.invalid"]


def test_public_cli_uses_the_same_ems_override_for_lookup_and_worker_registration(monkeypatch, tmp_path):
    main = runpy.run_path(str(Path(__file__).parents[3] / "bin/hv"))["main"]
    config_path = tmp_path / "config.json"
    config = document()
    config["experiment_management"]["worker_token_secret_id"] = "dev/ems/token"
    config_path.write_text(json.dumps(config))
    client = Mock()
    monkeypatch.setattr("hotvect.experiment_management.commands.ExperimentManagementClient", client)
    monkeypatch.setattr(operations, "_session", Mock())
    runtime = SimpleNamespace(train=Mock(return_value={"ok": True}))
    build = Mock(return_value=runtime)
    monkeypatch.setattr(operations, "build_runtime", build)

    assert (
        main(
            [
                "--config-path",
                str(config_path),
                "exp",
                "--url",
                "https://selected-ems.invalid",
                "--token-provider-command",
                "print-selected-token",
                "algorithm",
                *TRAIN_ARGUMENTS,
            ]
        )
        == 0
    )

    assert build.call_args.kwargs["ems"] is client.return_value
    assert client.call_args.kwargs["base_url"] == "https://selected-ems.invalid"
    assert runtime.train.call_args.kwargs["ems_uri"] == client.call_args.kwargs["base_url"]
    assert runtime.train.call_args.kwargs["token_secret_id"] == "dev/ems/token"
