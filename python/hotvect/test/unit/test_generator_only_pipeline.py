import json
from datetime import date, datetime, timezone
from pathlib import Path
from zipfile import ZipFile

import pytest

from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext


def _definition():
    return {
        "algorithm_name": "generated-state",
        "algorithm_version": "1.0.0",
        "snapshot_generator_factory_classname": "example.StateGeneratorFactory",
        "source_data": {},
    }


def _pipeline(tmp_path, definition, target="parameters"):
    jar = tmp_path / "algorithm.jar"
    with ZipFile(jar, "w") as archive:
        archive.writestr("generated-state-algorithm-definition.json", json.dumps(definition))
    return AlgorithmPipeline(
        algorithm_pipeline_context=AlgorithmPipelineContext(
            algorithm_jar_path=jar,
            data_base_path=tmp_path / "data",
            metadata_base_path=tmp_path / "metadata",
            output_base_path=tmp_path / "output",
        ),
        algorithm_definition="generated-state",
        training_cutoff_time=datetime(2000, 9, 7, tzinfo=timezone.utc),
        evaluation_func=None,
        run_target=target,
    )


@pytest.mark.parametrize("other_factory", [None, "algorithm_factory_classname", "snapshot_generator_factory_classname"])
def test_old_generator_field_requires_migration_even_with_another_factory(tmp_path, other_factory):
    definition = _definition()
    definition["generator_factory_classname"] = definition.pop("snapshot_generator_factory_classname")
    if other_factory is not None:
        definition[other_factory] = "example.NewFactory"

    with pytest.raises(
        ValueError,
        match="generator_factory_classname was renamed to snapshot_generator_factory_classname in Hotvect v12",
    ):
        _pipeline(tmp_path, definition)


@pytest.mark.parametrize("missing", ["window", "lag", "partition_duration"])
def test_incomplete_window_source_does_not_fall_through_to_static_data(tmp_path, missing):
    definition = _definition()
    source = {
        "data_prefix": "events",
        "uri": "s3://example-bucket/events/",
        "window": "P2D",
        "lag": "PT0S",
        "partition_duration": "P1D",
    }
    del source[missing]
    definition["source_data"] = {"events": source}
    (tmp_path / "data" / "events").mkdir(parents=True)
    pipeline = _pipeline(tmp_path, definition)

    with pytest.raises(ValueError, match=missing):
        pipeline.state_source_data("events")


@pytest.mark.parametrize("windowed", [False, True])
def test_migrated_daily_source_selects_the_same_partitions(tmp_path, windowed):
    definition = _definition()
    source = {"data_prefix": "events"}
    if windowed:
        source.update(uri="s3://example-bucket/events/", window="P2D", lag="PT0S", partition_duration="P1D")
    else:
        source.update(number_of_days=2, lag_days=1)
    definition["source_data"] = {"events": source}
    root = tmp_path / "data" / "events"
    for day in (4, 5, 6, 7):
        directory = root / f"dt=2000-09-{day:02d}"
        directory.mkdir(parents=True)
        (directory / "_SUCCESS").touch()
    pipeline = _pipeline(tmp_path, definition)

    selected = pipeline.state_source_data("events")

    assert {partition["path"] for partition in selected["partitions"]} == {
        str(root / "dt=2000-09-05"),
        str(root / "dt=2000-09-06"),
    }
    assert {partition["start"] for partition in selected["partitions"]} == {
        "2000-09-05T00:00:00+00:00",
        "2000-09-06T00:00:00+00:00",
    }


def test_static_only_local_source_still_passes_its_root(tmp_path):
    definition = _definition()
    definition["source_data"] = {"catalog": {"data_prefix": "catalog"}}
    root = tmp_path / "data" / "catalog"
    root.mkdir(parents=True)

    assert _pipeline(tmp_path, definition).state_source_data("catalog") == {"root": str(root)}


@pytest.mark.parametrize("with_runtime_factory", [False, True])
@pytest.mark.parametrize("target", ["parameters", "evaluate"])
@pytest.mark.parametrize("override", [False, True])
def test_generator_targets_produce_state_without_inference(
    tmp_path, monkeypatch, with_runtime_factory, target, override
):
    definition = _definition()
    if with_runtime_factory:
        definition["algorithm_factory_classname"] = "example.StateLoaderFactory"
    pipeline = _pipeline(tmp_path, definition, "parameters" if override else target)
    calls = []

    def run_generator(*, stage, cmd):
        assert stage == "generate-state"
        assert "generate-snapshot" in cmd
        request = json.loads(Path(cmd[cmd.index("--request") + 1]).read_text())
        assert request["training_cutoff_time"] == "2000-09-07T00:00:00+00:00"
        destination_dir = Path(request["destination_dir"])
        destination_dir.mkdir(parents=True, exist_ok=True)
        (destination_dir / "state.txt").write_text("generated lookup table")
        Path(pipeline._stage_metadata_file(stage)).write_text(json.dumps({"records": 1}))
        calls.append(cmd)

    # Exercise real pipeline initialization, target selection and packaging; only the JVM process is replaced.
    monkeypatch.setattr(pipeline, "_stream_output_to_stage_log", run_generator)
    result = pipeline.run_all(**({"target": target} if override else {}))

    assert len(calls) == 1
    assert (Path(pipeline.state_output_path()) / "state.txt").read_text() == "generated lookup table"
    assert result["run_target"] == target
    assert Path(result["package_predict_params"]["package"]).is_file()
    for stage in ("predict", "evaluate", "performance_test", "encode_test", "audit"):
        assert result[stage]["skipped"] == "This algorithm is a state"


@pytest.mark.parametrize("deprecated", [False, True])
def test_state_output_filename_is_deprecated(tmp_path, monkeypatch, caplog, deprecated):
    definition = _definition()
    if deprecated:
        definition["state_output_filename"] = "state"
    pipeline = _pipeline(tmp_path, definition)

    def run_generator(*, stage, cmd):
        request = json.loads(Path(cmd[cmd.index("--request") + 1]).read_text())
        destination_dir = Path(request["destination_dir"])
        destination_dir.mkdir(parents=True, exist_ok=True)
        (destination_dir / "state.txt").write_text("generated lookup table")
        Path(pipeline._stage_metadata_file(stage)).write_text(json.dumps({"records": 1}))

    monkeypatch.setattr(pipeline, "_stream_output_to_stage_log", run_generator)
    with caplog.at_level("WARNING"):
        pipeline.run_all()

    assert ("state_output_filename is deprecated" in caplog.text) is deprecated
    assert (Path(pipeline.state_output_path()) / "state.txt").is_file()


@pytest.mark.parametrize("target", ["predict", "encode-cache"])
def test_generator_only_definition_rejects_runtime_targets(tmp_path, target):
    with pytest.raises(ValueError, match=f"requires algorithm_factory_classname for target '{target}'"):
        _pipeline(tmp_path, _definition(), target)


@pytest.mark.parametrize("target", ["predict", "encode-cache"])
def test_generator_only_pipeline_rejects_runtime_target_override(tmp_path, target):
    pipeline = _pipeline(tmp_path, _definition())
    with pytest.raises(ValueError, match=f"requires algorithm_factory_classname for target '{target}'"):
        pipeline.run_all(target=target)


def test_parameter_target_still_requires_a_construction_entry_point(tmp_path):
    definition = _definition()
    del definition["snapshot_generator_factory_classname"]
    with pytest.raises(
        ValueError,
        match="algorithm_factory_classname or snapshot_generator_factory_classname",
    ):
        _pipeline(tmp_path, definition)


@pytest.mark.parametrize("parent_target", ["parameters", "evaluate"])
@pytest.mark.parametrize("child_evaluation_enabled", [False, True])
def test_generator_child_target_is_selected_independently(
    tmp_path, monkeypatch, parent_target, child_evaluation_enabled
):
    child_definition = _definition()
    child_definition["hotvect_execution_parameters"] = {"evaluate": {"enabled": child_evaluation_enabled}}
    parent_definition = {
        "algorithm_name": "parent",
        "algorithm_version": "1.0.0",
        "algorithm_factory_classname": "example.Factory",
        "dependencies": {"generated-state": {}},
    }
    artifact = tmp_path / "parent.jar"
    with ZipFile(artifact, "w") as archive:
        archive.writestr("parent-algorithm-definition.json", json.dumps(parent_definition))
        archive.writestr("generated-state-algorithm-definition.json", json.dumps(child_definition))
    (tmp_path / "data" / "test").mkdir(parents=True)
    parent = AlgorithmPipeline(
        AlgorithmPipelineContext(artifact, tmp_path / "data", tmp_path / "metadata", tmp_path / "output"),
        "parent",
        date(2000, 9, 7),
        evaluation_func=None,
    )
    child = parent.dependency_pipelines["generated-state"]

    def generate(*, stage, cmd):
        assert stage == "generate-state"
        assert "generate-snapshot" in cmd
        request = json.loads(Path(cmd[cmd.index("--request") + 1]).read_text())
        assert request["training_cutoff_time"] == "2000-09-07T00:00:00+00:00"
        destination_dir = Path(request["destination_dir"])
        destination_dir.mkdir(parents=True, exist_ok=True)
        (destination_dir / "state.txt").write_text("generated lookup table")
        Path(child._stage_metadata_file(stage)).write_text(json.dumps({"records": 1}))

    monkeypatch.setattr(child, "_stream_output_to_stage_log", generate)
    result = parent.run_all(target=parent_target)
    child_result = result["dependencies"]["generated-state"]
    assert child_result["run_target"] == ("evaluate" if child_evaluation_enabled else "parameters")
    assert child_result["evaluate"]["skipped"] == "This algorithm is a state"
    assert child_result["package_predict_params"]["package"] is None


def test_patch_requests_use_the_patch_entry_point(tmp_path, monkeypatch):
    definition = _definition()
    definition["algorithm_factory_classname"] = "example.StateFactory"
    definition["parameter_updates"] = {"snapshot_interval": "P1D", "patch_interval": "PT1H"}
    definition["source_data"] = {
        "events": {
            "data_prefix": "events",
            "uri": "s3://test/events/",
            "window": "PT1H",
            "lag": "PT0S",
            "partition_duration": "PT1H",
        }
    }
    definition["patch_generator_factory_classname"] = "example.PatchGeneratorFactory"
    pipeline = _pipeline(tmp_path, definition)
    monkeypatch.setattr(pipeline, "state_source_data", lambda name: {"root": str(tmp_path / name)})
    snapshot_request = pipeline._state_generation_request
    monkeypatch.setattr(
        pipeline,
        "_state_generation_request",
        lambda *args: {**snapshot_request(*args), "base_training_cutoff_time": "2000-09-06T23:45:00+00:00"},
    )
    calls = []

    def run(*, stage, cmd):
        calls.append(cmd)
        Path(pipeline.state_output_path()).mkdir(parents=True)
        Path(pipeline._stage_metadata_file(stage)).write_text(json.dumps({"records": 1}))

    monkeypatch.setattr(pipeline, "_stream_output_to_stage_log", run)
    metadata = pipeline.generate_states()

    [cmd] = calls
    assert "generate-patch" in cmd and "--request" in cmd
    assert metadata == {"records": 1}


def _entry_points(**extra):
    return {
        "algorithm_factory_classname": "example.Factory",
        "snapshot_generator_factory_classname": "example.SnapshotFactory",
        "patch_generator_factory_classname": "example.PatchFactory",
        "parameter_updates": {"snapshot_interval": "P1D", "patch_interval": "PT1H"},
        **extra,
    }


@pytest.mark.parametrize(
    "change, message",
    [
        ({"patch_generator_factory_classname": " "}, "nonblank patch_generator_factory_classname"),
        ({"snapshot_generator_factory_classname": None}, "patch_interval and a snapshot generator"),
        ({"parameter_updates": {"snapshot_interval": "P1D"}}, "patch_interval and a snapshot generator"),
        ({"generator_runtime": "databricks"}, "generator_runtime 'databricks'"),
    ],
)
def test_generation_entry_point_rules(change, message):
    from hotvect.utils import validate_generation_entry_points

    definition = _entry_points(**change)
    for key in [key for key, value in change.items() if value is None]:
        del definition[key]
    with pytest.raises(ValueError, match=message):
        validate_generation_entry_points(definition)


def test_patch_interval_requires_a_patch_entry_point():
    from hotvect.utils import validate_generation_entry_points

    definition = _entry_points()
    del definition["patch_generator_factory_classname"]
    with pytest.raises(ValueError, match="requires patch_generator_factory_classname"):
        validate_generation_entry_points(definition)


def test_generation_entry_points_accept_snapshot_and_patch_factories():
    from hotvect.utils import validate_generation_entry_points

    validate_generation_entry_points(_entry_points())
