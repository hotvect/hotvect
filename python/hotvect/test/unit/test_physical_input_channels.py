from datetime import timedelta
from types import SimpleNamespace

import pytest

from hotvect.input_revisions import Generation, InputWindow, SourcePartition
from hotvect.test.unit.test_training_input_generations import NOW
from hotvect.training.execution import generation_data_paths, generation_input_channels


def generation(root, name="train", *, target=NOW):
    label = target - timedelta(minutes=5)
    return Generation(
        target,
        "snapshot",
        {
            name: InputWindow(
                target - timedelta(minutes=5),
                target,
                (SourcePartition(name, label, root + label.strftime("dt=%Y-%m-%d/hour=%H/minute=%M/")),),
                name,
                root,
            )
        },
    )


@pytest.mark.parametrize("child_root", ["s3://other/inputs/train/", "s3://test/other/train/"])
def test_grouped_inputs_with_same_local_name_keep_distinct_physical_sources(tmp_path, child_root):
    parent = generation("s3://test/inputs/train/")
    child = generation(child_root)
    channels = generation_input_channels([parent, child])
    assert len(channels) == 2
    assert set(channels.values()) == {item.inputs["train"].partitions[0].data_uri for item in (parent, child)}
    assert generation_input_channels([child, parent]) == channels
    mounts = {}
    for index, uri in enumerate(channels.values()):
        directory = tmp_path / str(index)
        directory.mkdir()
        (directory / "_SUCCESS").touch()
        mounts[uri] = directory
    pipeline = SimpleNamespace(
        algorithm_pipeline_context=SimpleNamespace(input_data_channels=mounts),
        algorithm_is_state=False,
        algorithm_definition={"train_data_spec": {}},
    )
    for item in (parent, child):
        assert generation_data_paths(pipeline, item, "train") == [
            str(mounts[item.inputs["train"].partitions[0].data_uri])
        ]


def test_shared_physical_source_deduplicates_different_local_names_and_windows():
    root = "s3://test/inputs/train/"
    parent = generation(root)
    child = generation(root, "events", target=NOW - timedelta(minutes=5))
    channels = generation_input_channels([parent, child, parent])
    assert len(channels) == 1
    assert list(channels.values()) == [root + NOW.strftime("dt=%Y-%m-%d/hour=%H/")]
