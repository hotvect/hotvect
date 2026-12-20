from datetime import datetime, timedelta, timezone

import pytest

from hotvect.input_revisions import Generation, InputWindow, SourcePartition, duration

END = datetime(2000, 9, 22, 10, 15, tzinfo=timezone.utc)


def partition(label=END - timedelta(minutes=5), source="events"):
    return SourcePartition(
        source,
        label,
        "s3://test/events/" + label.strftime("dt=%Y-%m-%d/hour=%H/minute=%M/"),
    )


def generation(target=END, *, kind="snapshot", base=None):
    item = partition(target - timedelta(minutes=5))
    start = target - timedelta(minutes=10) if kind == "snapshot" else base - timedelta(minutes=5)
    window = InputWindow(start, target - timedelta(minutes=5), (item,), "events", "s3://test/events/")
    return Generation(target, kind, {"events": window}, base)


@pytest.mark.parametrize(
    "value,expected",
    [("PT5M", timedelta(minutes=5)), ("PT1H30M", timedelta(minutes=90)), ("P4D", timedelta(days=4))],
)
def test_fixed_duration(value, expected):
    assert duration(value) == expected


@pytest.mark.parametrize("value", ["P1M", "P1Y", "PT", "", "5m"])
def test_rejects_calendar_or_malformed_duration(value):
    with pytest.raises(ValueError):
        duration(value)


def test_snapshot_round_trips_with_provenance():
    item = generation()
    assert Generation.from_dict(item.to_dict()) == item
    window = item.to_dict()["inputs"]["events"]
    assert window["source_uri"] == "s3://test/events/"
    assert [partition["label"] for partition in window["partitions"]] == ["2000-09-22T10:10:00+00:00"]


def test_patch_requires_a_strictly_earlier_base():
    assert generation(kind="patch", base=END - timedelta(minutes=15)).artifact_type == "patch"
    with pytest.raises(ValueError, match="requires an aware logical base"):
        Generation(END, "patch", generation().inputs)
    with pytest.raises(ValueError, match="precede"):
        Generation(END, "patch", generation().inputs, END)


def test_generation_requires_completed_input_partitions():
    empty = InputWindow(END - timedelta(minutes=10), END - timedelta(minutes=5), (), "events", "s3://test/events/")
    with pytest.raises(ValueError, match="no completed partitions"):
        Generation(END, "snapshot", {"events": empty}).require_complete()
