import argparse

import pytest

from hotvect.cli.offline import GeneratePatchCommand, GenerateSnapshotCommand, GenerateStateCommand


@pytest.mark.parametrize("option", ["--samples", "--max-threads", "--parameter-path", "--sagemaker"])
def test_legacy_generation_does_not_advertise_ignored_options(option):
    parser = argparse.ArgumentParser()
    GenerateStateCommand().add_arguments(parser)
    assert option not in parser.format_help()
    with pytest.raises(SystemExit):
        parser.parse_args([option, "1"])


@pytest.mark.parametrize("command", [GenerateSnapshotCommand, GeneratePatchCommand])
@pytest.mark.parametrize(
    "option", ["--samples", "--max-threads", "--parameter-path", "--source-path", "--dest-path", "--sagemaker"]
)
def test_generation_request_commands_only_accept_request_and_runtime_options(command, option):
    parser = argparse.ArgumentParser()
    command().add_arguments(parser)
    assert option not in parser.format_help()
    with pytest.raises(SystemExit):
        parser.parse_args(["--request", "request.json", option, "1"])
    args = parser.parse_args(["--request", "request.json", "--algorithm-name", "state", "--algorithm-jar", "state.jar"])
    assert args.request == "request.json"
