from datetime import timedelta

import pytest

from hotvect.input_revisions import Generation
from hotvect.parameter_store import ParameterRequirement, ParameterStore
from hotvect.test.unit.test_physical_input_channels import generation
from hotvect.test.unit.test_training_execution import PREFIX, MemoryS3, archive
from hotvect.test.unit.test_training_input_generations import NOW, S3, definition, reader
from hotvect.training.execution import generation_input_channels


def patch_definition():
    configured = definition(window="PT15M", lag="PT0S")
    configured["parameter_updates"] = {"snapshot_interval": "P1D", "patch_interval": "PT15M"}
    return configured


def test_patch_republication_verifies_remote_artifact_with_missing_mount(tmp_path):
    configured = patch_definition()
    selected = reader(S3()).selection(
        configured, NOW, artifact_type="patch", base_training_cutoff_time=NOW - timedelta(minutes=15)
    )
    requirement = ParameterRequirement(configured, NOW, generation=selected)
    output = archive(
        tmp_path, configured, parameter_id="training_cutoff_time_20000922T103000Z-retry", generation=selected
    )
    client = MemoryS3()
    binding = ParameterStore(PREFIX, client=client).publish(output, requirement)
    worker = ParameterStore(PREFIX, client=client, local_root=tmp_path / "mount")
    assert worker.publish(output, requirement) == binding
    assert not worker.local_root.exists()


@pytest.mark.parametrize("committed", [False, True])
def test_patch_discovery_distinguishes_scaffolding_from_malformed_commit(committed):
    s3 = S3()
    for offset in range(1, 4):
        s3.marker(NOW - timedelta(minutes=5 * offset))
    key = "inputs/events/_temporary/task/" + ("_SUCCESS" if committed else "part")
    s3.objects[key] = {"Key": key}
    if committed:
        with pytest.raises(ValueError):
            reader(s3).patch_opportunities(patch_definition(), until=NOW)
    else:
        assert [
            item.training_cutoff_time for item in reader(s3).patch_opportunities(patch_definition(), until=NOW)
        ] == [NOW]


def test_snapshot_and_patch_inputs_share_physical_channel_not_local_name():
    snapshot = generation("s3://test/inputs/train/", "snapshot_input")
    selected = generation("s3://test/inputs/train/", "changes")
    patch = Generation(NOW, "patch", selected.inputs, NOW - timedelta(minutes=5))
    other = generation("s3://other/inputs/train/", "changes")
    channels = generation_input_channels([snapshot, patch, other])
    assert len(channels) == 2
    assert set(channels.values()) == {
        snapshot.inputs["snapshot_input"].partitions[0].data_uri,
        other.inputs["changes"].partitions[0].data_uri,
    }


def test_graph_candidates_keep_snapshot_patch_and_logical_base_filters(tmp_path):
    configured = patch_definition()
    sources = reader(S3())
    client = MemoryS3()
    store = ParameterStore(PREFIX, client=client)
    snapshot = sources.selection(configured, NOW)
    patch = sources.selection(
        configured, NOW, artifact_type="patch", base_training_cutoff_time=NOW - timedelta(minutes=15)
    )
    earlier = sources.selection(
        configured,
        NOW - timedelta(minutes=15),
        artifact_type="patch",
        base_training_cutoff_time=NOW - timedelta(minutes=30),
    )
    expected = {}
    for selected, suffix in ((snapshot, "snapshot"), (patch, "patch"), (earlier, "earlier")):
        parameter_id = selected.training_cutoff_time.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-") + suffix
        requirement = ParameterRequirement(configured, selected.training_cutoff_time, generation=selected)
        store.publish(archive(tmp_path, configured, parameter_id=parameter_id, generation=selected), requirement)
        expected[suffix] = parameter_id
    for selected, suffix in ((snapshot, "snapshot"), (patch, "patch")):
        requirement = ParameterRequirement(configured, NOW, generation=selected)
        assert [binding.parameter_id for binding in store.candidates(requirement)] == [expected[suffix]]
        bindings, aliases, producing = store.resolve_graph("state@1.0.0", requirement, produce={}, rebuild=set())
        assert bindings["state@1.0.0"].parameter_id == expected[suffix]
        assert not aliases and not producing
    different_base = Generation(NOW, "patch", patch.inputs, NOW - timedelta(minutes=30))
    requirement = ParameterRequirement(configured, NOW, generation=different_base)
    assert store.candidates(requirement) == []
    assert store.resolve_graph("state@1.0.0", requirement, produce={}, rebuild=set()) is None
