from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from hotvect.schedule import ScheduleConfig, training
from hotvect.test.unit.test_training_cli import document
from hotvect.test.unit.test_training_coordinator import Ledger
from hotvect.test.unit.test_training_input_generations import NOW, S3, definition
from hotvect.test.unit.test_training_jobs import SageMaker
from hotvect.test.unit.test_training_requests import S3 as TrainingS3
from hotvect.test.unit.test_training_requests import algorithm
from hotvect.test.unit.test_training_requests import definition as model_definition
from hotvect.test.unit.test_training_requests import jar, with_registered_definitions
from hotvect.training.execution import generation_data_paths
from hotvect.training.sources import CommittedInputs, CommittedSourceUnavailable

READINESS = {"stream": "offers"}


class Ready:
    """A provider loaded from input_readiness; each test chooses its ready labels."""

    labels: set = set()
    calls: list = []

    def __init__(self, endpoint):
        assert endpoint == "https://example.invalid"

    def ready(self, readiness, labels):
        assert readiness == READINESS
        Ready.calls.append(list(labels))
        return Ready.labels.intersection(labels)


def test_configured_provider_admits_a_registry_target_only_once_ready(monkeypatch):
    s3 = TrainingS3()
    model = model_definition("ranker")
    model["train_data_spec"]["readiness"] = READINESS
    jar(s3, model)
    ems = with_registered_definitions(
        SimpleNamespace(
            get_active_algorithms=lambda: [algorithm("ranker")], get_algorithm=lambda *args: algorithm("ranker")
        ),
        s3,
    )
    raw = document(data_environment="production")
    raw["input_readiness"] = {"provider": f"{__name__}:Ready", "endpoint": "https://example.invalid"}
    config = ScheduleConfig.from_dict(raw)
    label = datetime(2000, 9, 22, 9, tzinfo=timezone.utc)
    for ready in (set(), {label}):
        monkeypatch.setattr(Ready, "labels", ready)
        monkeypatch.setattr(Ready, "calls", [])
        result = training.tick(config, dry_run=True, s3=s3, sagemaker=SageMaker(Ledger()), ems=ems, clock=lambda: NOW)
        assert not result["errors"]
        assert any(a["action"] == "submit" for a in result["actions"]) == bool(ready)
        assert Ready.calls == [[label]]


def source_definition():
    spec = definition(window="PT10M", lag="PT0S")
    spec["source_data"]["events"]["readiness"] = READINESS
    spec["parameter_updates"] = {"snapshot_interval": "PT5M", "patch_interval": "PT5M"}
    return spec


def test_mixed_sources_wait_ask_once_per_tick_and_need_no_extra_marker():
    spec = source_definition()
    spec["source_data"]["catalog"] = {
        **definition(window="PT5M", lag="PT0S")["source_data"]["events"],
        "uri": "s3://test/catalog/",
    }
    s3 = S3()
    s3.marker(NOW - timedelta(minutes=5), root="catalog")
    provider = Mock()
    labels = [NOW - timedelta(minutes=10), NOW - timedelta(minutes=5)]
    provider.ready.return_value = set(labels[:1])
    tick = CommittedInputs(s3, data_environment="test", readiness=provider)
    for _ in range(2):
        with pytest.raises(CommittedSourceUnavailable, match="events is not ready for partition 2000-09-22T10:25"):
            tick.generation(spec, NOW)
    provider.ready.assert_called_once_with(READINESS, labels)
    provider.ready.return_value = set(labels)
    following_tick = CommittedInputs(s3, data_environment="test", readiness=provider)
    assert len(following_tick.generation(spec, NOW).inputs["events"].partitions) == 2
    assert len(s3.calls) == 1 and s3.calls[0]["Prefix"].startswith("catalog/")
    with pytest.raises(CommittedSourceUnavailable, match="Missing completed partition for catalog"):
        CommittedInputs(S3(), data_environment="test", readiness=provider).generation(spec, NOW)
    with pytest.raises(ValueError, match="no input_readiness provider"):
        CommittedInputs(s3, data_environment="test").generation(spec, NOW)


@pytest.mark.parametrize("partition", [None, "raw/%Y%m%d%H%M"])
def test_history_discovers_markerless_snapshots_and_patches_and_skips_unready_partitions(partition):
    spec = source_definition()
    source = spec["source_data"]["events"]
    if partition:
        source["partition"] = partition
    s3 = S3()
    ready = set()
    for offset in (-15, -10, -5):
        label = NOW + timedelta(minutes=offset)
        layout = partition or "dt=%Y-%m-%d/hour=%H/minute=%M"
        key = "inputs/events/" + label.strftime(layout) + "/shard/file"
        s3.objects[key] = {"Key": key}
        if offset != -5:
            ready.add(label)
    provider = Mock()
    provider.ready.side_effect = lambda readiness, labels: ready.intersection(labels)
    inputs = CommittedInputs(s3, data_environment="test", readiness=provider)
    previous = NOW - timedelta(minutes=5)
    assert [g.training_cutoff_time for g in inputs.opportunities(spec, until=NOW, latest_only=True)] == [previous]
    patches = inputs.patch_opportunities(spec, until=NOW, after=NOW - timedelta(minutes=10))
    assert [p.training_cutoff_time for p in patches] == [previous]
    assert s3.calls and all(call["Delimiter"] == "/" for call in s3.calls)


@pytest.mark.parametrize("state", [False, True])
def test_readiness_input_reads_a_mount_without_marker(tmp_path, state):
    spec = source_definition()
    name = "events" if state else "train"
    declared = spec["source_data"]["events"]
    if not state:
        spec = {"train_data_spec": declared}
    generation = CommittedInputs(None, data_environment="test").selection(spec, NOW)
    source = generation.inputs[name]
    for p in source.partitions:
        (tmp_path / p.data_uri[len(source.source_uri) :]).mkdir(parents=True)
    context = SimpleNamespace(input_data_channels={source.source_uri: tmp_path})
    pipeline = SimpleNamespace(algorithm_pipeline_context=context, algorithm_is_state=state, algorithm_definition=spec)
    assert len(generation_data_paths(pipeline, generation, name)) == 2
    del declared["readiness"]
    with pytest.raises(ValueError, match="marker is not mounted"):
        generation_data_paths(pipeline, generation, name)
    declared["readiness"] = READINESS
    (tmp_path / source.partitions[0].data_uri[len(source.source_uri) :]).rmdir()
    with pytest.raises(ValueError, match="Committed input is not mounted"):
        generation_data_paths(pipeline, generation, name)
