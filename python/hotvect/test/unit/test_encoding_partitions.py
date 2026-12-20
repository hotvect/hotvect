import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext


def pipeline(tmp_path, monkeypatch, *, setting=None, layout="dt=%Y-%m-%d/", hourly=False, mount=None):
    spec = {
        "data_prefix": "requests",
        "uri": "s3://test/requests/",
        "window": "PT2H" if hourly else "P2D",
        "lag": "PT0S",
        "partition_duration": "PT1H" if hourly else "P1D",
        "partition": layout,
    }
    definition = {
        "algorithm_name": "model",
        "algorithm_version": "1.0.0",
        "algorithm_factory_classname": "example.ModelFactory",
        "training_command": "example-trainer",
        "train_data_spec": spec,
        "test_data_spec": {**spec, "window": spec["partition_duration"]},
    }
    if setting is not None:
        definition["preserve_training_data_partitions"] = setting
    context = AlgorithmPipelineContext(
        tmp_path / "algorithm.jar", tmp_path / "data", tmp_path / "metadata", tmp_path / "output"
    )
    result = AlgorithmPipeline(context, definition, datetime(2000, 10, 29, tzinfo=timezone.utc), evaluation_func=None)
    generation = result._generation()
    channels = {}
    for window in generation.inputs.values():
        for partition in window.partitions:
            relative = partition.data_uri[len(window.source_uri) :]
            if mount == "partition":
                path = tmp_path / "channels" / partition.label.isoformat()
                channels[partition.data_uri] = path
            elif mount == "root":
                root = tmp_path / "channels" / "input-0"
                path = root / relative
                channels[window.source_uri] = root
            else:
                path = tmp_path / "data" / "requests" / relative
            path.mkdir(parents=True, exist_ok=True)
            (path / "_SUCCESS").touch()
            (path / "input.jsonl").write_text(json.dumps({"partition": relative}) + "\n")
    if mount:
        result.algorithm_pipeline_context = context._replace(input_data_channels=channels)
    calls = []

    def execute(*, stage, cmd):
        calls.append(cmd)
        Path(result._stage_metadata_file(stage)).write_text(json.dumps({"executed": True}))

    monkeypatch.setattr(result, "_base_command", lambda task, metadata: ["encode"])
    monkeypatch.setattr(result, "_parameter_arguments", lambda: ["--parameters", "prepared-parameters"])
    monkeypatch.setattr(result, "_stream_output_to_stage_log", execute)
    return result, calls


@pytest.mark.parametrize("mount", [None, "root", "partition"])
@pytest.mark.parametrize("layout,hourly", [("dt=%Y-%m-%d/", False), ("%Y/%m/%d/%H/", True)])
def test_preserves_declared_partitions_in_one_encoding_call(tmp_path, monkeypatch, mount, layout, hourly):
    model, calls = pipeline(tmp_path, monkeypatch, setting=True, layout=layout, hourly=hourly, mount=mount)
    model.algorithm_definition["hotvect_execution_parameters"] = {
        "cache": "partition",
        "cache_base_dir": str(tmp_path / "cache"),
    }
    destination = Path(model.encoded_data_file_path())
    destination.mkdir(parents=True)
    (destination / "stale-flat-shard").touch()

    assert model.encode() == {"executed": True}

    [cmd] = calls
    assert "--source" not in cmd
    mappings = json.loads(Path(cmd[cmd.index("--source-dest-mappings") + 1]).read_text())
    expected_partitions = ["2000/10/28/22", "2000/10/28/23"] if hourly else ["dt=2000-10-27", "dt=2000-10-28"]
    assert [str(Path(mapping["dest"]).relative_to(destination)) for mapping in mappings] == expected_partitions
    assert [mapping["sources"] for mapping in mappings] == [[path] for path in model.training_data_paths()]
    assert not (destination / "stale-flat-shard").exists()
    assert not (tmp_path / "cache").exists()
    assert cmd[cmd.index("--parameters") + 1] == "prepared-parameters"
    assert cmd[cmd.index("--dest-schema-description") + 1] == model.encoded_schema_description_file_path()


@pytest.mark.parametrize("setting", [None, False])
def test_default_and_false_keep_flat_training_output(tmp_path, monkeypatch, setting):
    model, calls = pipeline(tmp_path, monkeypatch, setting=setting)
    model.encode()
    [cmd] = calls
    assert "--source-dest-mappings" not in cmd
    assert cmd[cmd.index("--dest") + 1] == model.encoded_data_file_path()
    assert cmd[cmd.index("--source") + 1].split(",") == model.training_data_paths()


def test_preserving_training_partitions_keeps_held_out_encoding_flat_and_ordered(tmp_path, monkeypatch):
    model, calls = pipeline(tmp_path, monkeypatch, setting=True)
    model.encode_test()
    [cmd] = calls
    assert "--source-dest-mappings" not in cmd
    assert "--ordered" in cmd
    assert cmd[cmd.index("--dest") + 1] == model.encoded_test_data_file_path()
    assert cmd[cmd.index("--source") + 1].split(",") == model.test_data_paths()


def test_partition_option_rejects_string_boolean(tmp_path, monkeypatch):
    with pytest.raises(ValueError, match="preserve_training_data_partitions must be a boolean"):
        pipeline(tmp_path, monkeypatch, setting="false")
