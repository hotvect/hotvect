from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock
from zipfile import ZipFile

import pytest

from hotvect.input_revisions import Generation
from hotvect.parameter_store import inspect_archive
from hotvect.schedule.admission import discover_committed_targets
from hotvect.source_uri import file_path
from hotvect.test.unit.test_generator_only_pipeline import _pipeline
from hotvect.test.unit.test_training_admission import Registry, jar
from hotvect.test.unit.test_training_input_generations import NOW, definition
from hotvect.training.sources import CommittedInputs, CommittedSourceUnavailable, definition_sources

TABLE = "table:catalog.schema.offers"
READINESS = {"readiness": {"stream": "offers"}}
STEP = timedelta(minutes=5)
VERSION = "%Y%m%d%H%M"


def state_source(uri, **settings):
    state = definition(window="PT10M", lag="PT5M")
    source = state["source_data"]["events"]
    del source["data_prefix"]
    source.update(uri=uri, **settings)
    state["parameter_updates"] = {"snapshot_interval": "PT5M", "patch_interval": "PT5M"}
    return state


def test_static_table_generation_is_complete_without_a_partition_window():
    generation = Generation(NOW, "snapshot", {}, static_inputs={"offers": TABLE})
    generation.require_complete()

    empty = Generation(NOW, "snapshot", {})
    with pytest.raises(ValueError, match="no completed partitions"):
        empty.require_complete()


def test_static_tables_discover_daily_snapshots_and_contiguous_quarter_hour_patches():
    state = state_source(TABLE)
    state["source_data"] = {"offers": {"uri": TABLE}}
    state["parameter_updates"] = {"snapshot_interval": "P1D", "patch_interval": "PT15M"}
    inputs = CommittedInputs(None, data_environment="production")
    midnight = NOW.replace(hour=0, minute=0, second=0, microsecond=0)
    through = midnight + timedelta(minutes=31)
    for latest_only in (True, False):
        snapshots = inputs.opportunities(state, until=through, latest_only=latest_only)
        assert [g.training_cutoff_time for g in snapshots] == [midnight]
    patches = inputs.patch_opportunities(state, until=through, after=midnight)
    assert [(g.base_training_cutoff_time, g.training_cutoff_time) for g in patches] == [
        (midnight, midnight + timedelta(minutes=15)),
        (midnight + timedelta(minutes=15), midnight + timedelta(minutes=30)),
    ]
    assert all(g.static_inputs == {"offers": TABLE} and not g.inputs for g in [*snapshots, *patches])


class Publications:
    """A readiness provider that names its ready partitions by minute."""

    def __init__(self, *versions):
        self.versions = set(versions)
        self.status_calls = []
        self.history_calls = 0

    def ready(self, readiness, labels):
        assert readiness == READINESS["readiness"]
        self.status_calls.append([label.strftime(VERSION) for label in labels])
        return {label for label in labels if label.strftime(VERSION) in self.versions}

    def published(self, readiness):
        assert readiness == READINESS["readiness"]
        self.history_calls += 1
        return {datetime.strptime(version, VERSION).replace(tzinfo=timezone.utc) for version in self.versions}


def test_table_snapshot_and_patch_freeze_logical_windows_without_object_storage():
    state = state_source({"test": "s3://staging/fixture", "production": TABLE}, **READINESS)
    state["source_data"]["metadata"] = {"uri": {"test": "s3://staging/skus", "production": "table:catalog.schema.skus"}}
    assert definition_sources(state, "test")["events"].data_prefix == "events"
    client = Publications("200009221015", "200009221020")
    inputs = CommittedInputs(None, data_environment="production", readiness=client)
    snapshot = inputs.generation(state, NOW)
    window = snapshot.inputs["events"]
    assert list(snapshot.inputs) == ["events"]
    assert window.source_uri == TABLE
    assert (window.start, window.end) == (NOW - 3 * STEP, NOW - STEP)
    assert [part.label for part in window.partitions] == [NOW - 3 * STEP, NOW - 2 * STEP]
    assert [part.duration for part in window.partitions] == [STEP, STEP]
    assert [part.data_uri for part in window.partitions] == [None, None]
    assert client.status_calls == [["200009221015", "200009221020"]]
    serialized = snapshot.to_dict()
    assert serialized["static_inputs"] == {"metadata": "table:catalog.schema.skus"}
    assert all(set(row) == {"source", "label", "duration"} for row in serialized["inputs"]["events"]["partitions"])
    assert Generation.from_dict(serialized) == snapshot
    patch = inputs.generation(state, NOW, artifact_type="patch", base_training_cutoff_time=NOW - STEP)
    assert patch.static_inputs == snapshot.static_inputs
    assert patch.inputs["events"].partitions == window.partitions[-1:]
    assert Generation.from_dict(patch.to_dict()) == patch
    assert inputs.opportunities(state, until=NOW, latest_only=True) == [snapshot]
    assert not client.history_calls
    with pytest.raises(CommittedSourceUnavailable, match="events is not ready for partition 2000-09-22T10:25"):
        inputs.generation(state, NOW + STEP)


def test_mixed_state_archives_the_resolved_static_table(tmp_path):
    state = state_source(TABLE)
    state["algorithm_name"] = "generated-state"
    state["source_data"]["metadata"] = {"uri": {"test": "s3://staging/skus", "production": "table:catalog.prod.skus"}}
    pipeline = _pipeline(tmp_path, state)
    output = Path(pipeline.state_output_path())
    output.mkdir(parents=True, exist_ok=True)
    (output / "state.txt").write_text("generated state")
    packaged = pipeline.package_predict_parameters(materialize_parameter_package=True)
    with ZipFile(packaged["package"]) as archive:
        metadata = inspect_archive(archive, uri=packaged["package"]).metadata["generated-state"]
    generation = Generation.from_dict(metadata)
    assert generation.static_inputs == {"metadata": "table:catalog.prod.skus"}
    assert generation.inputs["events"].source_uri == TABLE


def test_static_source_revalidation_rejects_changed_and_missing_bindings_before_checking_readiness():
    state = state_source(TABLE, **READINESS)
    state["source_data"]["metadata"] = {"uri": {"test": "s3://staging/skus", "production": "table:catalog.prod.skus"}}
    prod = CommittedInputs(None, data_environment="production")
    frozen = prod.selection(state, NOW)
    stage = CommittedInputs(None, data_environment="test")
    assert stage.selection(state, NOW).static_inputs == {"metadata": "s3://staging/skus/"}
    with pytest.raises(ValueError, match="declared static inputs"):
        stage.validate_generation(state, frozen)
    document = frozen.to_dict()
    del document["static_inputs"]
    with pytest.raises(ValueError, match="declared static inputs"):
        prod.validate_generation(state, Generation.from_dict(document))
    del state["source_data"]["metadata"]
    with pytest.raises(ValueError, match="declared static inputs"):
        prod.validate_generation(state, frozen)


def test_table_latest_snapshot_and_bounded_patches_separate_history_from_exact_checks():
    state = state_source(TABLE, **READINESS)
    client = Publications("200009221005", "200009221010", "200009221015", "200010010000")
    inputs = CommittedInputs(None, data_environment="test", readiness=client)
    [latest] = inputs.opportunities(state, until=NOW, latest_only=True, published_snapshot=lambda: None)
    assert latest.training_cutoff_time == NOW - STEP
    assert client.history_calls == 1
    assert inputs.opportunities(state, until=NOW, latest_only=True) == [latest]
    assert client.history_calls == 1

    client = Publications("200009221010", "200009221020")
    inputs = CommittedInputs(None, data_environment="test", readiness=client)
    patches = inputs.patch_opportunities(state, until=NOW, after=NOW - 3 * STEP)
    assert [(g.base_training_cutoff_time, g.training_cutoff_time) for g in patches] == [
        (NOW - 3 * STEP, NOW - 2 * STEP),
        (NOW - STEP, NOW),
    ]
    assert client.status_calls == [["200009221020", "200009221015", "200009221010"]]
    assert client.history_calls == 0


@pytest.mark.parametrize("snapshot_only", [True, False])
@pytest.mark.parametrize("new_ready", [True, False])
def test_periodic_table_discovery_uses_a_published_snapshot_without_group_history(snapshot_only, new_ready):
    state = state_source(TABLE, **READINESS)
    state["hotvect_version"] = "12.0.0"
    state["parameter_updates"]["snapshot_interval"] = "PT10M"
    if snapshot_only:
        del (state["parameter_updates"]["patch_interval"], state["patch_generator_factory_classname"])
    registry = Registry({"s3://test/state.jar": jar(state)})
    published = NOW - 5 * STEP  # 10:05, between the configured snapshot cutoffs.
    store = Mock()
    store.latest_snapshot_cutoff.return_value = published
    # The 10:20 snapshot needs both 10:05 and 10:10. Its last publication alone is insufficient.
    client = Publications("200009221010", *(["200009221005"] if new_ready else []))
    client.published = Mock(side_effect=AssertionError("the published cutoff bounds discovery"))
    targets = list(
        discover_committed_targets(
            algorithms=[registry.resolve("state", "1.0.0")],
            algorithm_definitions=registry.definitions,
            source_inputs=CommittedInputs(None, data_environment="production", readiness=client),
            parameter_store=store,
            until=NOW,
        )
    )
    snapshots = [target for target in targets if "base_training_cutoff_time" not in target]
    assert snapshots == [
        {"training_cutoff_time": (NOW - 2 * STEP if new_ready else published).isoformat(), "algorithm": "state@1.0.0"}
    ]
    assert client.status_calls[:2] == [
        ["200009221015", "200009221020"],  # current snapshot's full window
        ["200009221010", "200009221000"],  # final publications of the 10:20 and 10:10 candidates
    ]
    client.published.assert_not_called()
    store.latest_snapshot_cutoff.assert_called_once_with(state, until=NOW)


def test_long_table_publication_gap_batches_only_newer_scheduled_candidates():
    state = state_source(TABLE, **READINESS)
    published = NOW - 203 * STEP
    client = Publications()
    inputs = CommittedInputs(None, data_environment="production", readiness=client)
    [fallback] = inputs.opportunities(state, until=NOW, latest_only=True, published_snapshot=lambda: published)
    assert fallback.training_cutoff_time == published
    assert client.history_calls == 0
    # Two cached versions cover the current window. After that, each probe sends up to 100 missing versions.
    assert [len(batch) for batch in client.status_calls] == [2, 99, 100, 2]
    assert client.status_calls[-1][-1] == (published - STEP).strftime("%Y%m%d%H%M")


def test_history_rows_are_candidates_and_do_not_replace_current_status():
    state = state_source(TABLE, **READINESS)
    client = Publications("200009221000", "200009221005")
    client.published = lambda _: {NOW - 3 * STEP, NOW - 5 * STEP, NOW - 6 * STEP}
    inputs = CommittedInputs(None, data_environment="test", readiness=client)
    assert [g.training_cutoff_time for g in inputs.opportunities(state, until=NOW, latest_only=True)] == [
        NOW - 3 * STEP
    ]
    assert "200009221015" in {version for batch in client.status_calls for version in batch}


def test_file_marker_selection_uses_real_paths_and_ignores_uncommitted_directories(tmp_path):
    root = tmp_path / "events with spaces"
    state = state_source(root.as_uri())
    inputs = CommittedInputs(None, data_environment="test")
    dirs = []
    for index in (3, 2, 1):
        directory = root / (NOW - index * STEP).strftime("dt=%Y-%m-%d/hour=%H/minute=%M")
        directory.mkdir(parents=True)
        dirs.append(directory)
    (dirs[0] / "_SUCCESS").touch()
    with pytest.raises(CommittedSourceUnavailable, match="10:20"):
        inputs.generation(state, NOW)
    (dirs[1] / "_SUCCESS").touch()
    snapshot = inputs.generation(state, NOW)
    assert [file_path(part.data_uri) for part in snapshot.inputs["events"].partitions] == dirs[:2]
    assert inputs.opportunities(state, until=NOW + STEP, latest_only=True) == [snapshot]
    patch = inputs.generation(state, NOW, artifact_type="patch", base_training_cutoff_time=NOW - STEP)
    assert [file_path(part.data_uri) for part in patch.inputs["events"].partitions] == [dirs[1]]
    assert Generation.from_dict(patch.to_dict()) == patch


def test_file_readiness_replaces_marker(tmp_path):
    state = state_source(tmp_path.as_uri(), **READINESS)
    client = Publications("200009221015", "200009221020")
    inputs = CommittedInputs(None, data_environment="test", readiness=client)
    for back in (2, 3):
        (tmp_path / (NOW - back * STEP).strftime("dt=%Y-%m-%d/hour=%H/minute=%M")).mkdir(parents=True)
    snapshot = inputs.generation(state, NOW)
    assert all(file_path(part.data_uri).is_dir() for part in snapshot.inputs["events"].partitions)
    assert inputs.opportunities(state, until=NOW + STEP, latest_only=True) == [snapshot]


def test_manual_table_selection_needs_no_publication_but_never_implies_readiness(tmp_path):
    spec = state_source({"local": tmp_path.as_uri(), "production": TABLE}, partition="raw/%Y%m%d/%H%M")
    table_inputs = CommittedInputs(None, data_environment="production")
    table_window = table_inputs.selection(spec, NOW).inputs["events"]
    for part in table_window.partitions:
        assert part.duration == STEP
        assert part.data_uri is None
        assert set(part.to_dict()) == {"source", "label", "duration"}
    patch = table_inputs.selection(spec, NOW, artifact_type="patch", base_training_cutoff_time=NOW - STEP)
    assert Generation.from_dict(patch.to_dict()) == patch
    for check in (
        lambda: table_inputs.generation(spec, NOW),
        lambda: table_inputs.validate_generation(spec, patch),
        lambda: table_inputs.opportunities(spec, until=NOW),
        lambda: table_inputs.patch_opportunities(spec, until=NOW, after=NOW - STEP),
    ):
        with pytest.raises(ValueError, match="requires readiness for scheduled selection"):
            check()

    selected = CommittedInputs(None, data_environment="local").selection(spec, NOW)
    assert [file_path(part.data_uri) for part in selected.inputs["events"].partitions] == [
        tmp_path / "raw/20000922/1015",
        tmp_path / "raw/20000922/1020",
    ]
    encoded = patch.to_dict()
    encoded["inputs"]["events"]["partitions"][0]["data_uri"] = "s3://made-up/data/"
    with pytest.raises(ValueError, match="Table inputs use logical partitions"):
        Generation.from_dict(encoded)


def test_periodic_static_sources_and_invalid_windowed_table_sources():
    state = state_source(TABLE, **READINESS)
    state["source_data"] = {"static": {"uri": TABLE}}
    selected = CommittedInputs(None, data_environment="test").selection(state, NOW)
    assert selected.static_inputs == {"static": TABLE}
    selected.require_complete()
    del state["parameter_updates"]
    assert definition_sources(state, "test") == {}
    invalid = state_source(TABLE, **READINESS)
    del invalid["source_data"]["events"]["lag"]
    with pytest.raises(ValueError, match="requires lag"):
        definition_sources(invalid, "test")
