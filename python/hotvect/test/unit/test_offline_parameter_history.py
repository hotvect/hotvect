import copy
import json
import zipfile
from datetime import datetime, timedelta, timezone

import pytest

from hotvect.offline.parameter_history import prepare_composition, prepare_history_document, prepare_source
from hotvect.offline.source_manifest import materialize_offline_algorithm_source, stage_offline_algorithm_source
from hotvect.offline.task import EmsHistorySource, FixedCompositionSource
from hotvect.parameter_store import ParameterHistoryUnavailable, ParameterRequirement, ParameterStore
from hotvect.test.unit.test_offline_source_manifest import StagingUploads
from hotvect.test.unit.test_training_execution import MemoryS3, archive, definition, scheduled_generation

START = datetime(2000, 9, 22, tzinfo=timezone.utc)


@pytest.fixture(params=["file", "s3"])
def history_store(request, tmp_path):
    client = MemoryS3()
    prefix = (tmp_path / "parameters").as_uri() if request.param == "file" else "s3://test/final"
    store = ParameterStore(prefix, client=client)
    state = definition("state", parameter_updates={"patch_interval": "PT15M"})
    for minute, kind, suffix in [(0, "snapshot", "a"), (15, "patch", "a"), (15, "patch", "b"), (30, "snapshot", "a")]:
        cutoff = START + timedelta(minutes=minute)
        generation = scheduled_generation(cutoff, artifact_type=kind, base=START if kind == "patch" else None)
        parameter_id = cutoff.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-") + suffix
        path = archive(tmp_path, state, parameter_id=parameter_id, generation=generation)
        store.publish(path, ParameterRequirement(state, cutoff, generation=generation))
    jar = tmp_path / "state.jar"
    with zipfile.ZipFile(jar, "w") as output:
        output.writestr("state-algorithm-definition.json", json.dumps(state))
    document = {
        "root": "ranker@1",
        "slot_bindings": {},
        "parameter_store": prefix,
        "algorithms": {"ranker@1": {"jar_uri": jar.as_uri()}, "state@1.0.0": {"jar_uri": jar.as_uri()}},
    }
    return store, state, document


def test_file_and_s3_discover_same_history_once_and_only_inspect_selected_period(history_store, monkeypatch):
    store, state, document = history_store
    calls = []
    original = ParameterStore._objects

    def list_objects(self, prefix):
        calls.append(prefix)
        yield from original(self, prefix)

    monkeypatch.setattr(ParameterStore, "_objects", list_objects)
    original_inspect = ParameterStore.inspect

    def inspect(self, uri):
        assert "T003000Z" not in uri, "Do not inspect archives after the requested period"
        return original_inspect(self, uri)

    monkeypatch.setattr(ParameterStore, "inspect", inspect)
    prepared = prepare_composition(
        document, client=store.client, start=START + timedelta(minutes=5), end=START + timedelta(minutes=30)
    )
    revisions = prepared["parameter_revisions"]["state@1.0.0"]
    assert len(calls) == 1
    assert len(revisions) == 3  # Preserve aliases; the shared Java index chooses one transition.
    assert prepared["algorithms"]["state@1.0.0"]["parameter"]["uri"] == revisions[0]["absolute_s3_path"]
    assert "parameter_store" not in prepared
    assert "parameter_store" in document


@pytest.mark.parametrize("store_setting", ["config", "document", "cli"])
def test_directory_discovery_preserves_explicit_parameter_bindings(history_store, monkeypatch, store_setting):
    from hotvect.extra import config as hv_config
    from hotvect.training import invocation

    store, state, document = history_store
    _, revisions = store.history_revisions(state)
    pinned = {"uri": revisions[-1]["absolute_s3_path"]}
    document["algorithms"]["state@1.0.0"]["parameter"] = pinned
    document.pop("parameter_store")
    monkeypatch.setattr(hv_config, "try_load_config", lambda: {})
    if store_setting == "document":
        document["parameter_store"] = store.prefix
    elif store_setting == "config":
        monkeypatch.setattr(hv_config, "try_load_config", lambda: {"parameter_store": store.prefix})

    def unexpected_discovery(*args):
        pytest.fail("An explicit binding must not need directory discovery or AWS credentials")

    monkeypatch.setattr(ParameterStore, "_objects", unexpected_discovery)
    monkeypatch.setattr(invocation, "aws_session", unexpected_discovery)
    prepared = prepare_composition(document, parameter_store=store.prefix if store_setting == "cli" else None)
    assert prepared["algorithms"]["state@1.0.0"]["parameter"] == pinned
    assert "state@1.0.0" not in prepared["parameter_revisions"]


@pytest.mark.parametrize("has_default_store", [False, True])
def test_mixed_history_rejects_individual_incremental_archive(history_store, tmp_path, monkeypatch, has_default_store):
    from hotvect.extra import config as hv_config

    store, state, composition = history_store
    _, revisions = store.history_revisions(state)
    composition["algorithms"]["state@1.0.0"]["parameter"] = {"uri": revisions[0]["absolute_s3_path"]}
    composition.pop("parameter_store")
    monkeypatch.setattr(
        hv_config, "try_load_config", lambda: {"parameter_store": store.prefix} if has_default_store else {}
    )
    comp_path = tmp_path / "composition.json"
    comp_path.write_text(json.dumps(composition))
    history_path = tmp_path / "history.json"
    history_path.write_text(json.dumps({"from": START.isoformat(), "through": (START + timedelta(days=1)).isoformat()}))

    def unexpected_listing(*args):
        pytest.fail("Do not replace an explicit binding with directory discovery")

    monkeypatch.setattr(ParameterStore, "_objects", unexpected_listing)
    with pytest.raises(ValueError, match="state@1.0.0 requires a parameter_store directory with EMS history"):
        prepare_history_document(
            EmsHistorySource("search", history_path, "/time", composition_path=comp_path), client=store.client
        )


@pytest.mark.parametrize("updates", [{}, {"snapshot_interval": "P1D"}])
def test_mixed_history_keeps_ordinary_and_snapshot_only_archive_bindings(tmp_path, monkeypatch, updates):
    from hotvect.extra import config as hv_config

    monkeypatch.setattr(hv_config, "try_load_config", lambda: {"parameter_store": "s3://unused/default"})
    jar = tmp_path / "model.jar"
    with zipfile.ZipFile(jar, "w") as output:
        output.writestr("model-algorithm-definition.json", json.dumps(definition("model", parameter_updates=updates)))
    uri = (tmp_path / "model-snapshot.zip").as_uri()
    composition_path = tmp_path / "composition.json"
    composition_path.write_text(
        json.dumps(
            {
                "root": "ranker@1",
                "slot_bindings": {},
                "algorithms": {"model@1.0.0": {"jar_uri": jar.as_uri(), "parameter": {"uri": uri}}},
            }
        )
    )
    history_path = tmp_path / "history.json"
    history_path.write_text(
        json.dumps(
            {
                "from": START.isoformat(),
                "through": (START + timedelta(days=1)).isoformat(),
                "periods": [{"state": {"algorithms": {}}}],
            }
        )
    )
    prepared = prepare_history_document(
        EmsHistorySource("search", history_path, "/time", composition_path=composition_path)
    )
    assert prepared["periods"][0]["state"]["algorithms"]["model@1.0.0"]["absoluteS3AlgorithmParameterPath"] == uri


def test_remote_staging_includes_patches_as_well_as_snapshot(history_store, tmp_path, monkeypatch):
    store, _, document = history_store
    path = tmp_path / "composition.json"
    path.write_text(json.dumps(document))
    uploads = StagingUploads(monkeypatch)
    stage_offline_algorithm_source(
        FixedCompositionSource(path),
        destination_prefix="s3://bucket/run/offline-source",
        s3_client=store.client,
        effective_algorithm_definition=None,
        parameter_s3_uri=None,
    )
    staged = uploads.documents["s3://bucket/run/offline-source/composition.json"]
    revisions = staged["parameter_revisions"]["state@1.0.0"]
    assert len(revisions) == 4
    assert all(item["absolute_s3_path"].startswith("s3://") for item in revisions)
    assert len([path for path, _ in uploads.files if path.name.endswith("-patch.zip")]) == (
        2 if store.bucket is None else 0
    )


def test_candidate_history_replaces_only_explicit_dependencies(history_store, tmp_path):
    store, _, composition = history_store
    comp_path = tmp_path / "composition.json"
    comp_path.write_text(json.dumps(composition))
    historical_state = {
        "algorithms": {"state@1.0.0": {"old": True}, "untouched@1": {"original": True}},
        "slots": {"original": {}},
        "parameter_revisions": {"state@1.0.0": [{"old": True}]},
    }
    history = {
        "from": (START + timedelta(minutes=5)).isoformat(),
        "through": (START + timedelta(minutes=30)).isoformat(),
        "periods": [{"state": copy.deepcopy(historical_state)}, {"state": copy.deepcopy(historical_state)}],
    }
    path = tmp_path / "history.json"
    path.write_text(json.dumps(history))
    prepared = prepare_history_document(
        EmsHistorySource("search", path, "/time", composition_path=comp_path), client=store.client
    )
    for period in prepared["periods"]:
        state = period["state"]
        assert state["parameter_overrides"] == ["state@1.0.0"]
        assert state["algorithms"]["state@1.0.0"]["latestAlgorithmParameter"].endswith("T000000Z-a")
        assert state["algorithms"]["untouched@1"] == {"original": True}
        assert state["slots"] == historical_state["slots"]
        assert len(state["parameter_revisions"]["state@1.0.0"]) == 3
    assert (
        prepared["periods"][0]["state"]["parameter_revisions"]["state@1.0.0"]
        is prepared["periods"][1]["state"]["parameter_revisions"]["state@1.0.0"]
    )


@pytest.mark.parametrize("include_encoding", [False, True])
def test_remote_candidate_preserves_encoding_history_and_frozen_scoring_inventory(
    history_store, tmp_path, monkeypatch, include_encoding
):
    from hotvect.extra import config as hv_config
    from hotvect.offline import source_manifest

    store, _, composition = history_store
    comp_path = tmp_path / "composition.json"
    comp_path.write_text(json.dumps(composition))
    history_path = tmp_path / "history.json"
    history_path.write_text(
        json.dumps(
            {
                "from": (START + timedelta(minutes=5)).isoformat(),
                "through": (START + timedelta(minutes=30)).isoformat(),
                "periods": [{"state": {"algorithms": {}, "slots": {}}}],
            }
        )
    )
    uploads = StagingUploads(monkeypatch)
    staged = stage_offline_algorithm_source(
        EmsHistorySource("search", history_path, "/time", composition_path=comp_path),
        destination_prefix="s3://bucket/run/offline-source",
        s3_client=store.client,
        effective_algorithm_definition=None,
        parameter_s3_uri=None,
        include_encoding_composition=include_encoding,
    )
    for path, uri in uploads.files:
        store.client.objects[uri.split("/", 3)[3]] = (path.read_bytes(), {})

    def download(uri, destination, client):
        destination.write_text(json.dumps(uploads.documents[uri]))

    monkeypatch.setattr(source_manifest, "download_s3_file", download)
    restored = materialize_offline_algorithm_source(
        staged.manifest_s3_uri, scratch=tmp_path / "worker", s3_client=store.client
    )
    scoring = json.loads(restored.history_path.read_text())
    if include_encoding:
        encoding = json.loads(restored.composition_path.read_text())
        assert len(encoding["parameter_revisions"]["state@1.0.0"]) == 4
    else:
        assert restored.composition_path is None
        assert not any("T003000Z" in path.name for path, _ in uploads.files)
    assert len(scoring["periods"][0]["state"]["parameter_revisions"]["state@1.0.0"]) == 3

    # A worker's own config must not replace the inventory frozen at submission.
    monkeypatch.setattr(hv_config, "try_load_config", lambda: {"parameter_store": "s3://wrong/environment"})

    def unexpected_listing(*args):
        pytest.fail("Worker must not rediscover a prepared parameter inventory")

    monkeypatch.setattr(ParameterStore, "_objects", unexpected_listing)
    if include_encoding:
        fixed = FixedCompositionSource(restored.composition_path)
        assert prepare_source(fixed, destination=tmp_path / "encoding.json", client=store.client) == fixed
    prepared = prepare_source(restored, destination=tmp_path / "scoring.json", client=store.client)
    assert json.loads(prepared.history_path.read_text()) == scoring
    assert prepared.composition_path is None


def test_prepared_history_reports_missing_bootstrap(history_store):
    store, _, document = history_store
    prepared = prepare_composition(document, client=store.client)
    with pytest.raises(ParameterHistoryUnavailable, match="No bootstrap snapshot for state@1.0.0"):
        prepare_composition(prepared, client=store.client, start=START, end=START + timedelta(minutes=30))


def test_local_publication_keeps_original_archive_on_retry(tmp_path):
    state = definition("state")
    requirement = ParameterRequirement(state, START)
    store = ParameterStore((tmp_path / "parameters").as_uri())
    first = archive(tmp_path, state, day=START, parameter_id="training_cutoff_time_20000922T000000Z-a", model=b"first")
    binding = store.publish(first, requirement)
    original = store.localize(requirement, binding, tmp_path / "unused").read_bytes()
    replacement = archive(tmp_path, state, day=START, parameter_id=binding.parameter_id, model=b"second")
    assert store.publish(replacement, requirement) == binding
    assert store.localize(requirement, binding, tmp_path / "unused").read_bytes() == original
    assert store.resolve(requirement) == binding


def test_local_training_publishes_a_retained_archive_not_a_worker_view_symlink(tmp_path, monkeypatch):
    from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext
    from hotvect.training.execution import ProducedParameter, TrainingExecution, TrainingJobPlan

    state = definition(
        "state",
        snapshot_generator_factory_classname="example.SnapshotFactory",
        patch_generator_factory_classname="example.PatchFactory",
        parameter_updates={"snapshot_interval": "P1D", "patch_interval": "PT15M"},
    )
    store = ParameterStore((tmp_path / "parameters").as_uri())
    pipeline = AlgorithmPipeline(
        AlgorithmPipelineContext(tmp_path / "state.jar", tmp_path / "data", tmp_path / "metadata", tmp_path / "output"),
        state,
        START,
        evaluation_func=None,
    )
    identity = pipeline.algorithm_id_slug()
    parameter_id = "training_cutoff_time_20000922T000000Z-local"
    generation = scheduled_generation(START)
    path = archive(tmp_path, state, parameter_id=parameter_id, generation=generation)
    monkeypatch.setattr(pipeline, "materialize_predict_parameter_package", lambda: str(path))
    plan = TrainingJobPlan(
        identity,
        START,
        store.prefix,
        {identity: state},
        {identity: ProducedParameter(parameter_id, True)},
        "test",
        generations={identity: generation},
    )
    execution = TrainingExecution(pipeline, plan, store)
    result = {"run_target": "parameters"}
    execution.complete(pipeline, result)
    [published] = (tmp_path / "parameters").rglob("*.zip")
    assert not published.is_symlink()
    path.unlink()
    assert (
        ParameterStore(store.prefix).inspect(result["published_parameter"]["uri"]).metadata["state"]["parameter_id"]
        == parameter_id
    )
