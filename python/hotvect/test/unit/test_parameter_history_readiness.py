"""The scheduler and Java execute the same logical-chain fixtures."""

import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hotvect.parameter_store import ParameterHistoryUnavailable, ParameterStore, make_parameter_id
from hotvect.test.unit.test_training_execution import (
    PREFIX,
    MemoryS3,
    add_object,
    archive,
    definition,
    scheduled_generation,
)

CASES = json.loads(
    (
        Path(__file__).resolve().parents[4] / "hotvect-online-util/src/test/resources/parameter-history-cases.json"
    ).read_text()
)


@pytest.mark.parametrize("patch_count,expected_pages", [(672, 1), (2688, 3)])
@pytest.mark.parametrize("missing_patch", [None, 336])
def test_scheduled_replay_coverage_uses_paginated_listing_only(patch_count, expected_pages, missing_patch):
    class ListingOnlyS3:
        def __init__(self):
            self.pages = 0
            self.keys = []

        def get_paginator(self, operation):
            assert operation == "list_objects_v2"
            return self

        def paginate(self, *, Bucket, Prefix):
            keys = [key for key in self.keys if key.startswith(Prefix)]
            for offset in range(0, len(keys), 1000):
                self.pages += 1
                yield {"Contents": [{"Key": key} for key in keys[offset : offset + 1000]]}

        def get_object(self, **request):
            raise AssertionError("Replay coverage must not read object contents")

        def head_object(self, **request):
            raise AssertionError("Replay coverage must not inspect objects")

    client = ListingOnlyS3()
    store = ParameterStore(PREFIX, client=client)
    expected = definition("state", snapshot_generator_factory_classname="example.Generator")
    expected["parameter_updates"] = {"patch_interval": "PT15M"}
    origin = datetime(2000, 9, 22, tzinfo=timezone.utc)

    for index in range(patch_count + 1):
        if index == missing_patch:
            continue
        target = origin + timedelta(minutes=15 * index)
        parameter_id = make_parameter_id(target, f"attempt-{index}")
        artifact_type = "snapshot" if index == 0 else "patch"
        client.keys.append(f"final/state/1.0.0/{parameter_id}/{parameter_id}-{artifact_type}.zip")

    start = origin + timedelta(minutes=5)
    end = origin + timedelta(minutes=15 * patch_count + 5)
    if missing_patch is None:
        store.require_replay_coverage(expected, start=start, end=end)
    else:
        with pytest.raises(ParameterHistoryUnavailable, match="Incomplete replay history") as error:
            store.require_replay_coverage(expected, start=start, end=end)
        first_gap = origin + timedelta(minutes=15 * missing_patch)
        assert f"at effective time {first_gap.isoformat()}" in str(error.value)

    assert client.pages == expected_pages


@pytest.mark.parametrize("scenario", CASES, ids=lambda value: value["name"])
def test_scheduler_agrees_with_java_replay_coverage(tmp_path, monkeypatch, scenario):
    client = MemoryS3()
    store = ParameterStore(PREFIX, client=client)
    expected = definition("state", snapshot_generator_factory_classname="example.Generator")
    expected["parameter_updates"] = {"patch_interval": "PT5M"}
    origin = datetime(2000, 9, 22, tzinfo=timezone.utc)
    for label, minute, base, produced in scenario["artifacts"]:
        target = origin + timedelta(minutes=minute)
        parameter_id = target.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-") + label
        kind = "snapshot" if base is None else "patch"
        generation = scheduled_generation(
            target, artifact_type=kind, base=origin + timedelta(minutes=base) if base is not None else None
        )
        add_object(
            client,
            archive(
                tmp_path,
                expected,
                parameter_id=parameter_id,
                generation=generation,
                ran_at=(origin + timedelta(seconds=produced)).isoformat(),
            ),
            "state",
            parameter_id,
            artifact_type=kind,
        )

    def no_read(**request):
        raise AssertionError("Replay coverage is decided from the listing")

    monkeypatch.setattr(client, "get_object", no_read)
    start, end, ready = scenario["replay"]
    arguments = dict(start=origin + timedelta(minutes=start), end=origin + timedelta(minutes=end))
    if ready:
        store.require_replay_coverage(expected, **arguments)
    else:
        with pytest.raises(ParameterHistoryUnavailable, match="Incomplete replay history"):
            store.require_replay_coverage(expected, **arguments)


def test_replay_uses_history_with_different_recorded_definition_and_sources(tmp_path):
    client = MemoryS3()
    store = ParameterStore(PREFIX, client=client)
    expected = definition("state", parameter_updates={"patch_interval": "PT5M"})
    recorded = {**expected, "algorithm_parameters": {"recorded": True}}
    origin = datetime(2000, 9, 22, tzinfo=timezone.utc)
    for minute in (0, 5):
        target = origin + timedelta(minutes=minute)
        kind = "snapshot" if minute == 0 else "patch"
        generation = scheduled_generation(target, artifact_type=kind, base=origin if minute else None)
        generation = replace(
            generation,
            inputs={"events": replace(generation.inputs["events"], source_uri=f"s3://recorded-{minute}/events/")},
        )
        parameter_id = target.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-recorded")
        add_object(
            client,
            archive(tmp_path, recorded, parameter_id=parameter_id, generation=generation),
            "state",
            parameter_id,
            artifact_type=kind,
        )

    store.require_replay_coverage(expected, start=origin + timedelta(minutes=5), end=origin + timedelta(minutes=15))
    snapshot = store.localize_replay_history(
        expected, end=origin + timedelta(minutes=15), destination=tmp_path / "history"
    )
    assert snapshot.is_file()
    assert len(list((tmp_path / "history").rglob("*.zip"))) == 2


def test_latest_snapshot_cutoff_comes_from_the_listing(tmp_path, monkeypatch):
    client = MemoryS3()
    expected = definition("state", parameter_updates={"patch_interval": "PT5M"})
    origin = datetime(2000, 9, 22, tzinfo=timezone.utc)
    for minute, kind in ((0, "snapshot"), (5, "patch"), (10, "snapshot"), (15, "snapshot")):
        target = origin + timedelta(minutes=minute)
        parameter_id = target.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-") + kind
        generation = scheduled_generation(
            target, artifact_type=kind, base=target - timedelta(minutes=5) if kind == "patch" else None
        )
        add_object(
            client,
            archive(tmp_path, expected, parameter_id=parameter_id, generation=generation),
            "state",
            parameter_id,
            artifact_type=kind,
        )

    def no_read(**request):
        raise AssertionError("The latest snapshot is located from the listing")

    monkeypatch.setattr(client, "get_object", no_read)
    store = ParameterStore(PREFIX, client=client)
    assert store.latest_snapshot_cutoff(expected, until=origin + timedelta(minutes=14)) == origin + timedelta(
        minutes=10
    )
    assert store.latest_snapshot_cutoff(expected, until=origin - timedelta(minutes=1)) is None
