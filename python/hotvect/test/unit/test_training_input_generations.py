from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from hotvect.training.execution import generation_data_paths, input_generations
from hotvect.training.sources import CommittedInputs, CommittedSourceUnavailable, definition_sources, snapshot_target

NOW = datetime(2000, 9, 22, 10, 30, tzinfo=timezone.utc)


class S3:
    def __init__(self):
        self.objects = {}
        self.calls = []

    def marker(self, label, *, root="inputs/events"):
        key = root.rstrip("/") + "/" + label.strftime("dt=%Y-%m-%d/hour=%H/minute=%M/_SUCCESS")
        self.objects[key] = {"Key": key, "LastModified": label + timedelta(minutes=5), "ETag": str(label)}

    def get_paginator(self, operation):
        assert operation == "list_objects_v2"

        def paginate(**request):
            self.calls.append(request)
            if request.get("Delimiter") == "/":
                prefix = request["Prefix"]
                yield {
                    "CommonPrefixes": [
                        {"Prefix": directory}
                        for directory in sorted(
                            {
                                prefix + key[len(prefix) :].split("/", 1)[0] + "/"
                                for key in self.objects
                                if key.startswith(prefix)
                            }
                        )
                    ]
                }
                return
            yield {
                "Contents": [value for key, value in sorted(self.objects.items()) if key.startswith(request["Prefix"])]
            }

        return SimpleNamespace(paginate=paginate)


def definition(*, window="PT15M", lag="PT5M", partition_duration="PT5M", partition=None, environment="test"):
    source = {
        "data_prefix": "events",
        "window": window,
        "lag": lag,
        "partition_duration": partition_duration,
        "uri": {environment: "s3://test/inputs/events/"},
    }
    if partition is not None:
        source["partition"] = partition
    return {
        "algorithm_name": "state",
        "algorithm_version": "1.0.0",
        "hotvect_version": "12.0.0",
        "snapshot_generator_factory_classname": "example.Generator",
        "patch_generator_factory_classname": "example.PatchGenerator",
        "source_data": {"events": source},
        "parameter_updates": {"snapshot_interval": "P1D", "patch_interval": "PT15M"},
    }


def reader(s3):
    return CommittedInputs(s3, data_environment="test")


def model_definition(*, test_window="PT10M", test_lag="PT0S"):
    source = definition(window="PT5M", lag="PT0S")["source_data"]["events"]
    return {
        "train_data_spec": source,
        "test_data_spec": {**source, "window": test_window, "lag": test_lag},
        "parameter_updates": {"snapshot_interval": "PT5M"},
    }


def test_held_out_duration_extends_forward_without_changing_training_or_cutoff():
    inputs = reader(S3())
    first = inputs.selection(model_definition(), NOW)
    longer = inputs.selection(model_definition(test_window="PT20M"), NOW)
    assert first.training_cutoff_time == longer.training_cutoff_time == NOW
    assert first.inputs["train"] == longer.inputs["train"]
    assert first.inputs["train"].end == NOW
    assert first.inputs["test"].start == longer.inputs["test"].start == NOW
    assert first.inputs["test"].end == NOW + timedelta(minutes=10)
    assert longer.inputs["test"].end == NOW + timedelta(minutes=20)
    assert [p.label for p in first.inputs["test"].partitions] == [NOW, NOW + timedelta(minutes=5)]


def test_test_only_discovery_waits_for_forward_partitions_and_keeps_original_cutoff():
    s3 = S3()
    configured = model_definition()
    del configured["train_data_spec"]
    s3.marker(NOW)
    with pytest.raises(CommittedSourceUnavailable):
        reader(s3).generation(configured, NOW)
    s3.marker(NOW + timedelta(minutes=5))
    opportunities = reader(s3).opportunities(configured, until=NOW + timedelta(minutes=10))
    ready = next(item for item in opportunities if item.training_cutoff_time == NOW)
    assert ready.inputs["test"].start == NOW
    assert ready.inputs["test"].end == NOW + timedelta(minutes=10)


def test_state_source_named_test_still_uses_backward_training_windows():
    configured = definition(window="PT5M", lag="PT0S")
    configured["source_data"]["test"] = configured["source_data"].pop("events")
    window = reader(S3()).selection(configured, NOW).inputs["test"]
    assert (window.start, window.end) == (NOW - timedelta(minutes=5), NOW)


def test_model_tests_reject_nonzero_lag():
    with pytest.raises(ValueError, match=r"test_data_spec.lag must be PT0S"):
        reader(S3()).selection(model_definition(test_lag="PT5M"), NOW)


def test_daily_partitions_reject_intraday_boundaries():
    with pytest.raises(ValueError, match="partition_duration grid"):
        reader(S3()).selection(definition(window="P1D", lag="PT0S", partition_duration="P1D"), NOW)


def test_manual_incremental_snapshot_uses_patch_cadence_not_snapshot_cadence():
    inputs = reader(S3())
    configured = definition(lag="PT0S")
    with pytest.raises(ValueError, match="targets must align with parameter_updates.patch_interval"):
        inputs.selection(configured, NOW.replace(minute=10))
    assert inputs.selection(configured, NOW.replace(minute=15)).training_cutoff_time == NOW.replace(minute=15)
    del configured["parameter_updates"]["patch_interval"]
    assert inputs.selection(configured, NOW.replace(minute=10)).training_cutoff_time == NOW.replace(minute=10)


@pytest.mark.parametrize("source_field", ["source_data", "train_data_spec", "test_data_spec"])
@pytest.mark.parametrize("legacy_field", ["number_of_days", "lag_days"])
def test_ordinary_planning_rejects_mixed_source_fields(source_field, legacy_field):
    configured = definition(lag="PT0S")
    del configured["parameter_updates"]
    source = configured["source_data"]["events"]
    source[legacy_field] = 2
    if source_field != "source_data":
        del configured["snapshot_generator_factory_classname"]
        del configured["source_data"]
        configured[source_field] = source
    pipeline = SimpleNamespace(
        algorithm_id_slug=lambda: "state@1.0.0", algorithm_definition=configured, dependency_pipelines={}
    )

    with pytest.raises(ValueError, match="legacy number_of_days/lag_days"):
        input_generations(pipeline, NOW, reader(S3()))


@pytest.mark.parametrize("source_field", ["source_data", "train_data_spec", "test_data_spec"])
def test_scheduled_sources_require_partition_duration(source_field):
    configured = definition(lag="PT0S")
    source = configured["source_data"]["events"]
    if source_field != "source_data":
        del configured["snapshot_generator_factory_classname"]
        del configured["source_data"]
        configured[source_field] = source

    [selected] = definition_sources(configured, "test").values()
    assert selected.partition_duration == timedelta(minutes=5)

    del source["partition_duration"]
    with pytest.raises(ValueError, match="requires partition_duration"):
        definition_sources(configured, "test")


@pytest.mark.parametrize(
    "partition_duration, partition",
    [
        ("P1D", "dt=%Y-%m-%d"),
        ("PT1H", "dt=%Y-%m-%d/hour=%H"),
        ("PT5M", "dt=%Y-%m-%d/hour=%H/minute=%M"),
        ("PT1S", "dt=%Y-%m-%d/hour=%H/minute=%M/second=%S"),
    ],
)
def test_partition_duration_determines_the_standard_directory_layout(partition_duration, partition):
    [selected] = definition_sources(definition(partition_duration=partition_duration), "test").values()
    assert selected.partition == partition


def test_snapshot_selects_whole_start_labelled_partitions_with_lag():
    s3 = S3()
    labels = [NOW - timedelta(minutes=offset) for offset in (35, 30, 25)]
    for label in [*labels, NOW.replace(minute=10)]:
        s3.marker(label)
    item = reader(s3).generation(definition(), NOW.replace(minute=15))
    window = item.inputs["events"]
    assert window.start == NOW.replace(minute=55, hour=9)
    assert window.end == NOW.replace(minute=10)
    # [09:55, 10:10) is covered by the partitions starting at 09:55, 10:00 and 10:05; 10:10 starts at the end.
    assert [(partition.label.hour, partition.label.minute) for partition in window.partitions] == [
        (9, 55),
        (10, 0),
        (10, 5),
    ]
    assert item.inputs["events"].source_uri == "s3://test/inputs/events/"


def test_patch_selects_only_the_base_to_target_advance():
    s3 = S3()
    for minute in (10, 15, 20, 25):
        s3.marker(NOW.replace(minute=minute))
    item = reader(s3).generation(
        definition(),
        NOW,
        artifact_type="patch",
        base_training_cutoff_time=NOW.replace(minute=15),
    )
    assert item.base_training_cutoff_time == NOW.replace(minute=15)
    assert [partition.label.minute for partition in item.inputs["events"].partitions] == [10, 15, 20]


def test_daily_target_reads_the_previous_day_partition():
    s3 = S3()
    key = "inputs/events/dt=2000-09-21/_SUCCESS"
    s3.objects[key] = {"Key": key}
    configured = definition(window="P1D", lag="PT0S", partition_duration="P1D")
    target = NOW.replace(hour=0, minute=0)

    generation = reader(s3).generation(configured, target)

    assert [partition.label for partition in generation.inputs["events"].partitions] == [target - timedelta(days=1)]


def test_patch_discovery_waits_until_the_last_start_labelled_partition_closes():
    s3 = S3()
    start = NOW.replace(minute=0)
    for minute in range(0, 30, 5):
        s3.marker(start + timedelta(minutes=minute), root="inputs/events/raw")
    configured = raw_definition()

    before = reader(s3).patch_opportunities(configured, until=start + timedelta(minutes=29))
    at_close = reader(s3).patch_opportunities(configured, until=start + timedelta(minutes=30))

    assert [item.training_cutoff_time for item in before] == [start + timedelta(minutes=15)]
    assert [item.training_cutoff_time for item in at_close] == [
        start + timedelta(minutes=15),
        start + timedelta(minutes=30),
    ]


def test_patch_selection_keeps_every_logical_boundary():
    inputs = reader(None)
    configured = definition()
    with pytest.raises(ValueError, match="exactly one parameter_updates.patch_interval"):
        inputs.selection(
            configured,
            NOW,
            artifact_type="patch",
            base_training_cutoff_time=NOW - timedelta(minutes=30),
        )
    with pytest.raises(ValueError, match="align with parameter_updates.patch_interval"):
        inputs.selection(
            configured,
            NOW + timedelta(minutes=1),
            artifact_type="patch",
            base_training_cutoff_time=NOW - timedelta(minutes=14),
        )
    del configured["parameter_updates"]["patch_interval"]
    with pytest.raises(ValueError, match="requires parameter_updates.patch_interval"):
        inputs.selection(
            configured,
            NOW,
            artifact_type="patch",
            base_training_cutoff_time=NOW - timedelta(minutes=15),
        )


def raw_definition():
    return definition(
        window="PT15M",
        lag="PT0S",
        partition_duration="PT5M",
        partition="raw/dt=%Y-%m-%d/hour=%H/minute=%M",
    )


def test_snapshot_and_patch_use_one_raw_layout_across_midnight(tmp_path):
    s3 = S3()
    midnight = NOW.replace(hour=0, minute=0)
    labels = [midnight + timedelta(minutes=offset) for offset in (-15, -10, -5, 0, 5, 10)]
    for label in labels:
        s3.marker(label, root="inputs/events/raw")
        directory = tmp_path / "raw" / label.strftime("dt=%Y-%m-%d/hour=%H/minute=%M")
        directory.mkdir(parents=True)
        (directory / "_SUCCESS").touch()
    inputs = reader(s3)
    configured = raw_definition()
    snapshot = inputs.generation(configured, midnight)
    patch = next(
        item
        for item in inputs.patch_opportunities(configured, until=midnight + timedelta(minutes=15))
        if item.training_cutoff_time == midnight + timedelta(minutes=15)
    )
    assert [p.label for p in snapshot.inputs["events"].partitions] == labels[:3]
    assert [p.label for p in patch.inputs["events"].partitions] == labels[3:]
    root = "s3://test/inputs/events/"
    assert snapshot.inputs["events"].source_uri == patch.inputs["events"].source_uri == root
    pipeline = SimpleNamespace(
        algorithm_pipeline_context=SimpleNamespace(input_data_channels={root: str(tmp_path)}),
        algorithm_is_state=True,
        algorithm_definition=configured,
    )
    for generation, expected in ((snapshot, labels[:3]), (patch, labels[3:])):
        assert [Path(path) for path in generation_data_paths(pipeline, generation, "events")] == [
            tmp_path / "raw" / label.strftime("dt=%Y-%m-%d/hour=%H/minute=%M") for label in expected
        ]
    assert all(call["Prefix"].startswith("inputs/events/raw/") for call in s3.calls)

    # An empty committed bucket has only its marker. A missing marker blocks the patch.
    missing = "inputs/events/raw/" + labels[4].strftime("dt=%Y-%m-%d/hour=%H/minute=%M/_SUCCESS")
    del s3.objects[missing]
    with pytest.raises(CommittedSourceUnavailable, match="2000-09-22T00:05:00"):
        reader(s3).generation(
            configured, midnight + timedelta(minutes=15), artifact_type="patch", base_training_cutoff_time=midnight
        )
    assert reader(s3).generation(configured, midnight) == snapshot


@pytest.mark.parametrize("partition", ["raw/dt=%Y-%m-%d/hour=%H/minute=%M", "date=%Y%m%d/batch=%H%M"])
def test_committed_listing_cache_keeps_only_keys_and_reuses_paginated_listings(monkeypatch, partition):
    s3 = S3()
    configured = raw_definition()
    configured["source_data"]["events"]["partition"] = partition
    boundary = NOW.replace(hour=0, minute=0)
    labels = [boundary + timedelta(minutes=offset) for offset in (-15, -10, -5)]
    for label in labels:
        directory = "inputs/events/" + label.strftime(partition) + "/"
        for filename in ("_SUCCESS", "rows.json"):
            key = directory + filename
            s3.objects[key] = {"Key": key, "LastModified": NOW, "ETag": filename, "Size": 100}
    s3.objects["inputs/unrelated/broken/_SUCCESS"] = {"Key": "inputs/unrelated/broken/_SUCCESS"}
    paginator = s3.get_paginator("list_objects_v2")

    def paginate(**request):
        for page in paginator.paginate(**request):
            field = "CommonPrefixes" if request.get("Delimiter") else "Contents"
            entries = page[field]
            yield {}
            for entry in reversed(entries):
                yield {field: [entry]}
            if field == "Contents" and entries:
                yield {field: [{**entries[0], "ETag": "duplicate-page-entry"}]}

    monkeypatch.setattr(s3, "get_paginator", lambda _: SimpleNamespace(paginate=paginate))
    inputs = reader(s3)
    generation = inputs.generation(configured, boundary)
    assert [item.label for item in generation.inputs["events"].partitions] == labels
    assert generation == inputs.selection(configured, boundary)
    assert inputs.opportunities(configured, until=boundary) == [generation]
    assert inputs.generation(configured, boundary) == generation
    assert inputs._listings
    assert all(isinstance(key, str) for listing in inputs._listings.values() for key in listing)
    if partition.startswith("raw/"):
        assert s3.calls == [
            {"Bucket": "test", "Prefix": "inputs/events/raw/dt=2000-09-21/"},
            {"Bucket": "test", "Prefix": "inputs/events/raw/", "Delimiter": "/"},
        ]
    else:
        assert s3.calls == [{"Bucket": "test", "Prefix": "inputs/events/date="}]


@pytest.mark.parametrize("entrypoint", ["generation", "opportunities"])
@pytest.mark.parametrize("directory", ["hour=10/minute=5", "hour=99/minute=25"])
def test_cached_completed_markers_still_reject_malformed_partition_labels(entrypoint, directory):
    s3 = S3()
    key = "inputs/events/dt=2000-09-22/" + directory + "/_SUCCESS"
    s3.objects[key] = {"Key": key}
    inputs = reader(s3)
    with pytest.raises(ValueError):
        if entrypoint == "generation":
            inputs.generation(definition(), NOW)
        else:
            inputs.opportunities(definition(), until=NOW)


def test_discovery_rejects_completion_markers_under_malformed_day_directories():
    s3 = S3()
    key = "inputs/events/dt=invalid/hour=10/minute=25/_SUCCESS"
    s3.objects[key] = {"Key": key}
    with pytest.raises(ValueError):
        reader(s3).opportunities(definition(), until=NOW)


def test_ten_patch_intervals_are_discovered_without_a_snapshot_or_contiguous_input_history():
    s3 = S3()
    start = NOW.replace(hour=0, minute=0)
    for offset in range(30):
        s3.marker(start + timedelta(minutes=5 * offset), root="inputs/events/raw")
    until = start + timedelta(minutes=150)
    patches = reader(s3).patch_opportunities(raw_definition(), until=until)
    assert [item.training_cutoff_time for item in patches] == [
        start + timedelta(minutes=15 * offset) for offset in range(1, 11)
    ]
    assert [item.base_training_cutoff_time for item in patches] == [
        start + timedelta(minutes=15 * offset) for offset in range(10)
    ]

    missing = (start + timedelta(minutes=70)).strftime("dt=%Y-%m-%d/hour=%H/minute=%M/_SUCCESS")
    del s3.objects["inputs/events/raw/" + missing]
    remaining = reader(s3).patch_opportunities(raw_definition(), until=until)
    assert [item.training_cutoff_time for item in remaining] == [
        item.training_cutoff_time for item in patches if item.training_cutoff_time != start + timedelta(minutes=75)
    ]


def test_raw_snapshot_discovery_can_find_an_older_ready_snapshot():
    s3 = S3()
    old = NOW.replace(day=21, hour=0, minute=0)
    for offset in (-15, -10, -5):
        s3.marker(old + timedelta(minutes=offset), root="inputs/events/raw")
    ready, waiting = reader(s3).opportunities(raw_definition(), until=NOW)
    assert ready.training_cutoff_time == NOW.replace(day=21, hour=0, minute=0)
    assert waiting.training_cutoff_time == NOW.replace(hour=0, minute=0)


def test_source_cannot_override_its_layout_for_patches():
    configured = raw_definition()
    configured["source_data"]["events"]["patch"] = {"partition_duration": "PT15M"}
    with pytest.raises(ValueError, match="remove its patch override"):
        definition_sources(configured, "test")


def test_trainable_definition_requires_scheduled_inputs():
    with pytest.raises(ValueError, match="requires train_data_spec or test_data_spec"):
        definition_sources({"training": {"command": "train"}}, "test")


@pytest.mark.parametrize("source", [model_definition()["train_data_spec"], {"data_prefix": "events"}])
def test_trainable_source_data_accepts_only_static_uris(source):
    with pytest.raises(ValueError, match="Trainable source_data.events accepts only uri and data_prefix"):
        definition_sources({**model_definition(), "source_data": {"events": source}}, "test")


def test_old_partition_field_is_rejected_even_with_new_field():
    configured = raw_definition()
    configured["source_data"]["events"]["partition_interval"] = "PT5M"
    with pytest.raises(ValueError, match="uses partition_duration"):
        definition_sources(configured, "test")


def test_missing_first_partition_is_waiting_not_an_empty_selection():
    s3 = S3()
    s3.marker(NOW.replace(minute=20))
    with pytest.raises(CommittedSourceUnavailable, match="Missing completed partition"):
        reader(s3).generation(
            definition(),
            NOW,
            artifact_type="patch",
            base_training_cutoff_time=NOW.replace(minute=15),
        )


def test_input_selection_does_not_require_raw_data_to_still_exist():
    s3 = S3()
    selected = reader(s3).selection(definition(), NOW)
    assert [item.label.minute for item in selected.inputs["events"].partitions] == [10, 15, 20]
    assert s3.calls == []


def test_delayed_snapshot_discovery_recovers_previous_ready_target():
    s3 = S3()
    configured = definition(window="PT5M", lag="PT0S")
    configured["parameter_updates"] = {"snapshot_interval": "PT5M"}
    s3.marker(NOW - timedelta(minutes=25))
    ready, waiting = reader(s3).opportunities(configured, until=NOW)
    assert ready.training_cutoff_time == NOW - timedelta(minutes=20)
    assert waiting.training_cutoff_time == NOW


def test_discovery_keeps_older_complete_targets_when_current_inputs_are_ready():
    s3 = S3()
    configured = definition(window="PT5M", lag="PT0S")
    configured["parameter_updates"] = {"snapshot_interval": "PT5M"}
    cutoffs = [NOW - timedelta(minutes=20), NOW - timedelta(minutes=5), NOW]
    for cutoff in cutoffs:
        s3.marker(cutoff - timedelta(minutes=5))
    assert [item.training_cutoff_time for item in reader(s3).opportunities(configured, until=NOW)] == cutoffs


def test_missing_partition_inside_window_is_waiting():
    s3 = S3()
    for minute in (10, 20):
        s3.marker(NOW.replace(minute=minute))
    incomplete = "inputs/events/dt=2000-09-22/hour=10/minute=15/part-00000.json"
    s3.objects[incomplete] = {"Key": incomplete, "LastModified": NOW, "ETag": "partial"}
    with pytest.raises(CommittedSourceUnavailable, match="2000-09-22T10:15:00"):
        reader(s3).generation(
            definition(),
            NOW,
            artifact_type="patch",
            base_training_cutoff_time=NOW.replace(minute=15),
        )


def test_s3_marker_timestamps_do_not_affect_generation_identity_or_order():
    s3 = S3()
    for minute in (10, 15, 20):
        s3.marker(NOW.replace(minute=minute))
    first = reader(s3).generation(
        definition(),
        NOW,
        artifact_type="patch",
        base_training_cutoff_time=NOW.replace(minute=15),
    )
    for value in s3.objects.values():
        value["LastModified"] += timedelta(days=30)
    second = reader(s3).generation(
        definition(),
        NOW,
        artifact_type="patch",
        base_training_cutoff_time=NOW.replace(minute=15),
    )

    assert second == first
    assert "committed_at" not in str(second.to_dict())


def test_definition_environment_is_explicit_and_source_registry_is_unnecessary():
    sources = definition_sources(definition(), "test")
    assert sources["events"].source_uri == "s3://test/inputs/events/"
    with pytest.raises(ValueError, match="Missing uri environment"):
        definition_sources(definition(), "production")


@pytest.mark.parametrize("partition", ["date=%Y%m%d/batch=%H%M", "dt=%Y-%m-%d-%H%M"])
def test_nonstandard_partition_format_is_declarative(partition):
    s3 = S3()
    label = NOW.replace(minute=20)
    key = "inputs/events/" + label.strftime(partition + "/_SUCCESS")
    s3.objects[key] = {"Key": key, "LastModified": NOW, "ETag": "one"}
    custom = definition(window="PT5M", partition=partition)
    item = reader(s3).generation(custom, NOW)
    assert item.inputs["events"].partitions[0].label == label
    custom["parameter_updates"] = {"snapshot_interval": "PT5M"}
    opportunities = reader(s3).opportunities(custom, until=NOW + timedelta(minutes=10))
    assert item in opportunities


def test_snapshot_target_is_utc_aligned_and_patch_advances_exactly_one_step():
    s3 = S3()
    target = datetime(2000, 9, 22, 0, 0, tzinfo=timezone.utc)
    for offset in (20, 15, 10):
        s3.marker(target - timedelta(minutes=offset))
    committed = reader(s3)
    [snapshot] = committed.opportunities(definition(), until=target + timedelta(hours=9))
    assert snapshot.training_cutoff_time == target

    for minute in (-5, 0, 5):
        s3.marker(target + timedelta(minutes=minute))
    committed = reader(s3)
    patch = next(
        item
        for item in committed.patch_opportunities(definition(), until=target + timedelta(hours=1))
        if item.training_cutoff_time == target + timedelta(minutes=15)
    )
    assert patch.training_cutoff_time == target + timedelta(minutes=15)
    assert patch.base_training_cutoff_time == target


@pytest.mark.parametrize("entrypoint", ["opportunities", "patch_opportunities", "selection", "snapshot_target"])
@pytest.mark.parametrize(
    "snapshot, patch, message",
    [
        ("P1D", "PT5H", "exact multiple"),
        ("PT15M", "P1D", "exact multiple"),
        ("PT0S", "PT15M", "snapshot_interval must be a positive whole"),
        ("PT0.5S", "PT0.5S", "snapshot_interval must be a positive whole"),
        ("P1D", "PT0S", "patch_interval must be a positive whole"),
        ("P1D", "PT0.5S", "patch_interval must be a positive whole"),
    ],
)
def test_invalid_cadences_fail_before_source_access(entrypoint, snapshot, patch, message):
    configured = definition()
    configured["parameter_updates"] = {"snapshot_interval": snapshot, "patch_interval": patch}
    # No S3 client: invalid definitions must fail even without committed inputs.
    inputs = reader(None)
    with pytest.raises(ValueError, match=message):
        if entrypoint == "snapshot_target":
            snapshot_target(configured, NOW)
        elif entrypoint == "selection":
            inputs.selection(configured, NOW)
        else:
            getattr(inputs, entrypoint)(configured, until=NOW)


def test_independently_discovered_patches_connect_to_snapshot_after_out_of_order_publication(tmp_path):
    from hotvect.parameter_store import ParameterRequirement, ParameterStore
    from hotvect.test.unit.test_training_execution import PREFIX, MemoryS3, archive

    start = NOW.replace(hour=0, minute=0)
    configured = raw_definition()
    sources = S3()
    for offset in range(-3, 6):
        sources.marker(start + timedelta(minutes=5 * offset), root="inputs/events/raw")
    inputs = reader(sources)
    snapshot = inputs.generation(configured, start)
    patches = [
        item
        for item in inputs.patch_opportunities(configured, until=start + timedelta(minutes=30))
        if item.training_cutoff_time > start
    ]
    assert [patch.training_cutoff_time for patch in patches] == [start + timedelta(minutes=m) for m in (15, 30)]

    store = ParameterStore(PREFIX, client=MemoryS3())
    for generation in [*reversed(patches), snapshot]:
        parameter_id = generation.training_cutoff_time.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-test")
        store.publish(
            archive(tmp_path, configured, parameter_id=parameter_id, generation=generation),
            ParameterRequirement(configured, generation.training_cutoff_time.date(), generation=generation),
        )
    store.require_replay_coverage(
        configured,
        start=start + timedelta(minutes=15),
        end=start + timedelta(minutes=45),
    )


def test_assumed_delay_is_validated_but_does_not_change_production_targets():
    s3 = S3()
    target = datetime(2000, 9, 22, 0, 0, tzinfo=timezone.utc)
    for offset in (20, 15, 10):
        s3.marker(target - timedelta(minutes=offset))
    configured = definition()
    configured["parameter_updates"]["assumed_delay"] = "PT20M"

    [snapshot] = reader(s3).opportunities(configured, until=target + timedelta(hours=9))

    assert snapshot.training_cutoff_time == target


@pytest.mark.parametrize(
    "updates, message",
    [
        ({"snapshot_interval": "P1D", "patch_interval": "PT15M", "assumed_delay": "soon"}, "ISO-8601"),
        ({"snapshot_interval": "P1D", "assumed_delay": "PT5M"}, "requires patch_interval"),
        ({"snapshot_interval": "P1D", "unexpected": "PT5M"}, "supports"),
    ],
)
def test_invalid_parameter_update_policy_fails_before_input_discovery(updates, message):
    configured = definition()
    configured["parameter_updates"] = updates

    with pytest.raises(ValueError, match=message):
        reader(S3()).opportunities(configured, until=NOW)


def split_definition():
    configured = definition(lag="PT0S")
    configured["source_data"] = {
        "state": {
            "data_prefix": "state",
            "read_by": "snapshot",
            "window": "PT5M",
            "lag": "PT0S",
            "partition_duration": "PT5M",
            "uri": {"test": "s3://test/inputs/state/"},
        },
        "changes": {
            "data_prefix": "changes",
            "read_by": "patch",
            "lag": "PT0S",
            "partition_duration": "PT5M",
            "uri": {"test": "s3://test/inputs/changes/"},
        },
    }
    return configured


def test_patch_planning_accepts_patch_only_source_without_window():
    configured = split_definition()
    pipeline = SimpleNamespace(
        algorithm_id_slug=lambda: "state@1.0.0", algorithm_definition=configured, dependency_pipelines={}
    )
    base = NOW - timedelta(minutes=15)

    generations = input_generations(pipeline, NOW, reader(S3()), base_training_cutoff_time=base)

    generation = generations["state@1.0.0"]
    assert generation.artifact_type == "patch"
    assert [p.label for p in generation.inputs["changes"].partitions] == [
        base,
        base + timedelta(minutes=5),
        base + timedelta(minutes=10),
    ]


def test_sources_can_be_read_by_only_one_artifact_type():
    s3 = S3()
    target = NOW.replace(minute=15)
    s3.marker(target - timedelta(minutes=5), root="inputs/state")
    for minute in (0, 5, 10):
        s3.marker(NOW.replace(minute=minute), root="inputs/changes")
    configured = split_definition()

    snapshot = reader(s3).generation(configured, target)
    patch = reader(s3).generation(
        configured, target, artifact_type="patch", base_training_cutoff_time=NOW.replace(minute=0)
    )

    assert [item.label for item in snapshot.inputs["state"].partitions] == [target - timedelta(minutes=5)]
    assert snapshot.inputs["changes"].start == snapshot.inputs["changes"].end == target
    assert not snapshot.inputs["changes"].partitions
    assert [item.label.minute for item in patch.inputs["changes"].partitions] == [0, 5, 10]
    assert not patch.inputs["state"].partitions
    # Every artifact records the whole source scope, so snapshots and patches stay one chain.
    assert snapshot.inputs["changes"].source_uri == "s3://test/inputs/changes/"
    assert set(patch.inputs) == {"state", "changes"}
    assert [item.training_cutoff_time for item in reader(s3).patch_opportunities(configured, until=target)] == [target]
    snapshot.require_complete()
    patch.require_complete()


@pytest.mark.parametrize(
    "change, message",
    [
        (lambda c: c["source_data"]["state"].update(read_by="later"), "snapshot or patch"),
        (lambda c: c["source_data"]["changes"].update(window="PT5M"), "window exactly"),
        (lambda c: c["source_data"]["state"].pop("window"), "window exactly"),
        (lambda c: c["source_data"]["state"].update(patch_window="PT30M"), "patch_window"),
        (lambda c: c["source_data"].pop("changes"), "read by patches"),
        (lambda c: c["parameter_updates"].pop("patch_interval"), "requires parameter_updates.patch_interval"),
    ],
)
def test_invalid_artifact_source_selection_is_rejected(change, message):
    configured = split_definition()
    change(configured)
    with pytest.raises(ValueError, match=message):
        reader(S3()).opportunities(configured, until=NOW)


def test_patch_window_reads_history_before_the_patch_base():
    s3 = S3()
    configured = definition(lag="PT0S")
    configured["source_data"]["events"]["patch_window"] = "PT30M"
    for minute in range(35, 60, 5):
        s3.marker(NOW.replace(hour=9, minute=minute))
    for minute in (0, 5, 10, 15, 20, 25, 30):
        s3.marker(NOW.replace(minute=minute))

    patch = reader(s3).generation(
        configured, NOW, artifact_type="patch", base_training_cutoff_time=NOW.replace(minute=15)
    )

    window = patch.inputs["events"]
    assert window.start == NOW.replace(minute=0) and window.end == NOW
    assert len(window.partitions) == 6
    configured["source_data"]["events"]["patch_window"] = "PT10M"
    with pytest.raises(ValueError, match="shorter than patch_interval"):
        reader(s3).selection(configured, NOW, artifact_type="patch", base_training_cutoff_time=NOW.replace(minute=15))


def test_iter_opportunities_is_lazy_newest_first_and_prunes_by_all_sources():
    daily = {
        "train_data_spec": {
            "data_prefix": "train",
            "window": "P2D",
            "lag": "P1D",
            "partition_duration": "P1D",
            "uri": {"test": "s3://test/inputs/train/"},
        },
        "test_data_spec": {
            "data_prefix": "test",
            "window": "P1D",
            "lag": "PT0S",
            "partition_duration": "P1D",
            "uri": {"test": "s3://test/inputs/test/"},
        },
        "parameter_updates": {"snapshot_interval": "P1D"},
    }
    until = datetime(2000, 9, 22, 10, 0, tzinfo=timezone.utc)
    # 1. Empty secondary source short-circuits historical discovery without scanning driver history.
    s3 = S3()
    for day in range(10, 22):
        s3.objects[f"inputs/train/dt=2000-09-{day:02d}/_SUCCESS"] = {
            "Key": f"inputs/train/dt=2000-09-{day:02d}/_SUCCESS"
        }
    [waiting] = reader(s3).opportunities(daily, until=until, latest_only=True)
    assert waiting.training_cutoff_time == datetime(2000, 9, 22, 0, 0, tzinfo=timezone.utc)
    listed_train_days = {call["Prefix"] for call in s3.calls if call["Prefix"].startswith("inputs/train/dt=")}
    assert listed_train_days == {"inputs/train/dt=2000-09-19/", "inputs/train/dt=2000-09-20/"}

    # 2. Secondary source with recent days bounds history and lazy iteration stops on first ready cutoff.
    s3 = S3()
    for day in range(10, 22):
        s3.objects[f"inputs/train/dt=2000-09-{day:02d}/_SUCCESS"] = {
            "Key": f"inputs/train/dt=2000-09-{day:02d}/_SUCCESS"
        }
    for day in (19, 20):
        s3.objects[f"inputs/test/dt=2000-09-{day:02d}/_SUCCESS"] = {"Key": f"inputs/test/dt=2000-09-{day:02d}/_SUCCESS"}
    stream = reader(s3).iter_opportunities(daily, until=until)
    first = next(stream)
    second = next(stream)
    assert first.training_cutoff_time == datetime(2000, 9, 22, 0, 0, tzinfo=timezone.utc)
    assert second.training_cutoff_time == datetime(2000, 9, 20, 0, 0, tzinfo=timezone.utc)
    listed_before_exhaust = {call["Prefix"] for call in s3.calls if "dt=" in call["Prefix"]}
    assert "inputs/train/dt=2000-09-10/" not in listed_before_exhaust
    assert "inputs/test/dt=2000-09-19/" not in listed_before_exhaust
    rest = list(stream)
    assert [item.training_cutoff_time for item in rest] == [datetime(2000, 9, 19, 0, 0, tzinfo=timezone.utc)]
    listed_after_exhaust = {call["Prefix"] for call in s3.calls if "dt=" in call["Prefix"]}
    assert all(day not in listed_after_exhaust for day in (f"inputs/train/dt=2000-09-{d:02d}/" for d in range(10, 16)))
