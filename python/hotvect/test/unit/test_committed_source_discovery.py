from datetime import timedelta

import pytest

from hotvect.test.unit.test_training_input_generations import NOW, S3, definition, reader


def snapshot_definition():
    configured = definition(window="PT5M", lag="PT0S")
    configured["parameter_updates"] = {"snapshot_interval": "PT5M"}
    return configured


@pytest.mark.parametrize("directory", ["_temporary/task", "dt=not-a-date/task"])
def test_snapshot_discovery_ignores_uncommitted_scaffolding_but_keeps_backlog(directory):
    s3 = S3()
    for cutoff in (NOW - timedelta(minutes=20), NOW):
        s3.marker(cutoff - timedelta(minutes=5))
    key = f"inputs/events/{directory}/part"
    s3.objects[key] = {"Key": key}
    assert [item.training_cutoff_time for item in reader(s3).opportunities(snapshot_definition(), until=NOW)] == [
        NOW - timedelta(minutes=20),
        NOW,
    ]


@pytest.mark.parametrize("directory", ["_temporary/task", "dt=not-a-date/task", "dt=2000-09-22/hour=invalid"])
def test_snapshot_discovery_rejects_malformed_completed_markers(directory):
    s3 = S3()
    s3.marker(NOW)
    key = f"inputs/events/{directory}/_SUCCESS"
    s3.objects[key] = {"Key": key}
    with pytest.raises(ValueError):
        reader(s3).opportunities(snapshot_definition(), until=NOW)
