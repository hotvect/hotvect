"""Exercise runner selection through the normal CLI."""

import json
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from hotvect.cli.main import main


@pytest.fixture
def algorithm(tmp_path):
    jar = tmp_path / "algorithm.jar"
    definition = {
        "algorithm_name": "example",
        "algorithm_version": "1",
        "snapshot_generator_factory_classname": "app.Snapshot",
        "patch_generator_factory_classname": "app.Patch",
        "generator_runtime": "spark",
    }
    with ZipFile(jar, "w") as archive:
        archive.writestr("example-algorithm-definition.json", json.dumps(definition))
    return jar


@pytest.mark.parametrize("kind", ["snapshot", "patch"])
def test_cli_dispatches_spark_runtime_and_request_to_databricks(algorithm, tmp_path, monkeypatch, kind):
    dependency = tmp_path / "dependency.jar"
    config = tmp_path / "config.json"
    raw = {"databricks": {"job_id": 7, "volume_root": "/Volumes/test/demo/state"}}
    config.write_text(json.dumps(raw))
    request = tmp_path / "request.json"
    request.write_text("{}")
    metadata = tmp_path / "meta"
    job = Mock()
    from_config = Mock(return_value=job)
    monkeypatch.setattr("hotvect.databricks_state.DatabricksStateJob.from_config", from_config)
    monkeypatch.setattr("hotvect.cli.common._hotvectjar_module", Mock(side_effect=AssertionError("Spark needs no JVM")))
    args = [
        "--config-path",
        str(config),
        "algorithm",
        "generate-" + kind,
        "--algorithm-name",
        "example",
        "--algorithm-jar",
        str(algorithm),
        "--additional-jars",
        str(dependency),
        "--request",
        str(request),
        "--metadata-path",
        str(metadata),
    ]
    definition_arg = "example"
    if kind == "patch":
        override = tmp_path / "override.json"
        override.write_text(json.dumps({"algorithm_parameters": {"budget": 8}}))
        args += ["--algorithm-override", str(override)]
        definition_arg = metadata / "effective_algorithm_definition.json"
    assert main(args) == 0
    from_config.assert_called_once_with(raw)
    job.generate.assert_called_once_with(
        operation="generate-" + kind,
        algorithm_jar=algorithm,
        algorithm_definition=definition_arg,
        request_path=request,
        metadata_path=metadata,
        additional_jars=(dependency,),
    )
    if kind == "patch":
        effective = json.loads(definition_arg.read_text())
        assert effective["algorithm_parameters"] == {"budget": 8}
        assert effective["algorithm_name"] == "example"


def test_runtime_override_switches_to_local_without_loading_databricks_config(algorithm, tmp_path, monkeypatch):
    dependency = tmp_path / "dependency.jar"
    override = tmp_path / "override.json"
    override.write_text(json.dumps({"generator_runtime": None}))
    metadata = tmp_path / "meta"
    java = Mock()
    monkeypatch.setattr("hotvect.cli.common._tee_subprocess_output_to_metadata_dir", java)
    monkeypatch.setattr("hotvect.extra.config.load_config", Mock(side_effect=AssertionError("local needs no config")))
    assert (
        main(
            [
                "algorithm",
                "generate-snapshot",
                "--algorithm-name",
                "example",
                "--algorithm-jar",
                str(algorithm),
                "--algorithm-override",
                str(override),
                "--additional-jars",
                str(dependency),
                "--request",
                "req.json",
                "--metadata-path",
                str(metadata),
                "--",
                "-cp",
                "my-worker.jar",
            ]
        )
        == 0
    )
    cmd, meta = java.call_args.args
    assert meta == metadata and cmd[cmd.index("-cp") + 1] == "my-worker.jar"
    effective = Path(cmd[cmd.index("--algorithm-definition") + 1])
    assert "generator_runtime" not in json.loads(effective.read_text())
    assert cmd[cmd.index("--additional-jars") + 1] == str(dependency)


def test_remote_jvm_options_are_rejected_before_submission(algorithm, tmp_path):
    with pytest.raises(ValueError, match="JVM arguments after --"):
        main(
            [
                "algorithm",
                "generate-patch",
                "--algorithm-name",
                "example",
                "--algorithm-jar",
                str(algorithm),
                "--request",
                "req.json",
                "--metadata-path",
                str(tmp_path / "meta"),
                "--",
                "-Xmx1g",
            ]
        )


def test_spark_cli_requires_managed_job_configuration(algorithm, tmp_path):
    config = tmp_path / "config.json"
    config.write_text("{}")
    with pytest.raises(ValueError, match=r"databricks\.job_id and either volume_root or workspace_root"):
        main(
            [
                "--config-path",
                str(config),
                "algorithm",
                "generate-patch",
                "--algorithm-name",
                "example",
                "--algorithm-jar",
                str(algorithm),
                "--request",
                "req.json",
                "--metadata-path",
                str(tmp_path / "meta"),
            ]
        )
