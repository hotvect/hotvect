"""Exercise real parameter packaging and explicit reuse, including nested state and its report."""

import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from hotvect.test.unit.test_generator_only_pipeline import _definition, _pipeline


@pytest.mark.parametrize(
    "files",
    [
        {"state.bin": b"flat"},
        {
            "root.bin": b"root",
            "shard_0/data.bin": b"first",
            "shard_1/data.bin": b"second",
            "embeddings/layer_0/checkpoint/weights.bin": b"deep",
        },
    ],
)
def test_real_state_packaging_and_parameter_reuse(tmp_path, monkeypatch, files):
    definition = _definition()
    first = tmp_path / "first"
    first.mkdir()
    pipeline = _pipeline(first, definition)
    calls = []

    def generate(*, stage, cmd):
        request = json.loads(Path(cmd[cmd.index("--request") + 1]).read_text())
        destination = Path(request["destination_dir"])
        destination.mkdir(parents=True, exist_ok=True)
        for name, content in files.items():
            output = destination / name
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(content)
        Path(pipeline._stage_metadata_file(stage)).write_text(json.dumps({"records": len(files)}))
        calls.append(stage)

    monkeypatch.setattr(pipeline, "_stream_output_to_stage_log", generate)
    result = pipeline.run_all()
    assert calls == ["generate-state"]
    package = Path(result["package_predict_params"]["package"])
    with ZipFile(package) as archive:
        for name, content in files.items():
            assert archive.read(f"generated-state/{name}") == content
        assert json.loads(archive.read("generated-state/generate-state-metadata.json")) == {"records": len(files)}
    second = tmp_path / "second"
    second.mkdir()
    definition["hotvect_execution_parameters"] = {"with_parameter": str(package)}
    restored = _pipeline(second, definition)

    def forbidden(**kwargs):
        raise AssertionError("Parameter reuse must not start the generator")

    monkeypatch.setattr(restored, "_stream_output_to_stage_log", forbidden)
    restored.run_all()
    for name, content in files.items():
        assert (Path(restored.state_output_path()) / name).read_bytes() == content
    assert json.loads(Path(restored._stage_metadata_file("generate-state")).read_text()) == {"records": len(files)}
