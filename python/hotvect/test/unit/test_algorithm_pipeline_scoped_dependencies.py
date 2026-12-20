import re
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from hotvect.offline.task import DirectAlgorithmSource, EmsHistorySource, EmsSnapshotSource, FixedCompositionSource
from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext


def _context(tmp_path: Path) -> AlgorithmPipelineContext:
    return AlgorithmPipelineContext(
        algorithm_jar_path=tmp_path / "algorithm.jar",
        data_base_path=tmp_path / "data",
        metadata_base_path=tmp_path / "metadata",
        output_base_path=tmp_path / "output",
    )


def _definition(name: str, version: str, dependencies: dict[str, dict] | list[str] | None = None) -> dict:
    definition = {
        "algorithm_name": name,
        "algorithm_version": version,
        "algorithm_factory_classname": "example.Factory",
    }
    if dependencies is not None:
        definition["dependencies"] = dependencies
    return definition


@pytest.mark.parametrize("source_kind", ["fixed", "ems", "history"])
def test_child_scoring_inherits_source_and_binds_its_own_parameters(tmp_path, monkeypatch, source_kind):
    (tmp_path / "composition.json").write_text("{}")
    source = (
        FixedCompositionSource(tmp_path / "composition.json")
        if source_kind == "fixed"
        else EmsSnapshotSource("root-slot", tmp_path / "state.json", "/customer")
        if source_kind == "ems"
        else EmsHistorySource("root-slot", tmp_path / "history.json", "/time")
    )
    child_definition = _definition("child", "1", {"policy-slot": {"scope": "slot"}})
    monkeypatch.setattr("hotvect.pyhotvect.read_algorithm_definition_from_jar", lambda **_: child_definition)
    pipeline = AlgorithmPipeline(
        algorithm_pipeline_context=_context(tmp_path)._replace(algorithm_source=source),
        algorithm_definition=_definition("parent", "1", {"child": {}}),
        training_cutoff_time=datetime(2000, 8, 14, tzinfo=timezone.utc),
        evaluation_func=None,
    )
    child = pipeline.dependency_pipelines["child"]
    assert child.algorithm_pipeline_context.algorithm_source is source
    monkeypatch.setattr(child, "materialize_predict_parameter_package", lambda: str(tmp_path / "fresh-child.zip"))
    Path(child.metadata_path()).mkdir(parents=True)
    command = child._base_command("predict", str(tmp_path / "metadata"))
    assert command[command.index("--parameters") + 1] == str(tmp_path / "fresh-child.zip")
    assert {"fixed": "--composition", "ems": "--ems-state", "history": "--ems-history"}[source_kind] in command


def test_ems_slot_dependent_encoding_is_rejected_before_training(tmp_path):
    definition = _definition("root", "1", {"policy-slot": {"scope": "slot"}})
    definition["training_command"] = "train"
    with pytest.raises(ValueError, match="slot-dependent encoding"):
        AlgorithmPipeline(
            algorithm_pipeline_context=_context(tmp_path)._replace(
                algorithm_source=EmsSnapshotSource("root", tmp_path / "state.json", "/customer")
            ),
            algorithm_definition=definition,
            training_cutoff_time=datetime(2000, 8, 14, tzinfo=timezone.utc),
            evaluation_func=None,
        )


def test_history_resolves_shared_scoring_dependencies_without_child_training(tmp_path):
    pipeline = AlgorithmPipeline(
        algorithm_pipeline_context=_context(tmp_path)._replace(
            algorithm_source=EmsHistorySource("search", tmp_path / "history.json", "/time")
        ),
        algorithm_definition=_definition("root", "2", {"state@1": {"scope": "shared"}}),
        training_cutoff_time=datetime(2000, 8, 14, tzinfo=timezone.utc),
        evaluation_func=None,
    )
    assert pipeline.dependency_pipelines == {}


def test_history_scoring_keeps_parameter_store_training_composition(tmp_path, monkeypatch):
    source = EmsHistorySource("search", tmp_path / "history.json", "/time")
    monkeypatch.setattr("hotvect.pyhotvect.read_algorithm_definition_from_jar", lambda **_: _definition("state", "1"))
    definition = _definition("root", "2", {"state@1": {"scope": "shared"}})
    definition["training_command"] = "train"
    pipeline = AlgorithmPipeline(
        algorithm_pipeline_context=_context(tmp_path)._replace(
            algorithm_source=source, shared_algorithm_jars={"state@1": tmp_path / "state.jar"}
        ),
        algorithm_definition=definition,
        training_cutoff_time=datetime(2000, 8, 14, tzinfo=timezone.utc),
        evaluation_func=None,
    )
    Path(pipeline.metadata_path()).mkdir(parents=True)
    monkeypatch.setattr(pipeline, "_write_fixed_composition", lambda _: str(tmp_path / "encoding.json"))
    monkeypatch.setattr(pipeline, "materialize_predict_parameter_package", lambda: str(tmp_path / "candidate.zip"))
    encode = pipeline._base_command("encode", str(tmp_path / "encode"))
    predict = pipeline._base_command("predict", str(tmp_path / "predict"))
    assert "--composition" in encode and "--ems-history" not in encode
    assert "--ems-history" in predict and "--composition" not in predict
    assert predict[predict.index("--parameters") + 1] == str(tmp_path / "candidate.zip")


def test_composed_pipeline_rejects_ambiguous_additional_jars(tmp_path):
    with pytest.raises(ValueError, match="domain_model_jars"):
        AlgorithmPipeline(
            algorithm_pipeline_context=_context(tmp_path)._replace(
                algorithm_source=FixedCompositionSource(tmp_path / "composition.json"),
                additional_jar_files=[tmp_path / "untracked.jar"],
            ),
            algorithm_definition=_definition("root", "1", {}),
            training_cutoff_time=datetime(2000, 8, 14, tzinfo=timezone.utc),
            evaluation_func=None,
        )


@pytest.mark.parametrize("source_kind", ["fixed", "ems", "history"])
def test_composed_training_rejects_a_second_root(tmp_path, source_kind):
    root = DirectAlgorithmSource(tmp_path / "other.jar", "other", tmp_path / "stale.zip")
    source = (
        FixedCompositionSource(tmp_path / "composition.json", root=root)
        if source_kind == "fixed"
        else EmsSnapshotSource("root-slot", tmp_path / "state.json", "/customer", root=root)
        if source_kind == "ems"
        else EmsHistorySource("root-slot", tmp_path / "history.json", "/time", root=root)
    )
    with pytest.raises(ValueError, match="training pipeline selects its own root"):
        AlgorithmPipeline(
            algorithm_pipeline_context=_context(tmp_path)._replace(algorithm_source=source),
            algorithm_definition=_definition("root", "1", {}),
            training_cutoff_time=datetime(2000, 8, 14, tzinfo=timezone.utc),
            evaluation_func=None,
        )


def test_shared_pipeline_uses_explicit_artifact_and_separate_parameter_source(tmp_path, monkeypatch):
    child_jar = tmp_path / "child.jar"

    def read(*, algorithm_name, algorithm_jar_path, **_):
        assert algorithm_jar_path == child_jar
        return _definition(algorithm_name, "2.0.0")

    monkeypatch.setattr("hotvect.pyhotvect.read_algorithm_definition_from_jar", read)
    pipeline = AlgorithmPipeline(
        _context(tmp_path)._replace(shared_algorithm_jars={"shared-child@2.0.0": child_jar}),
        _definition("parent", "1.0.0", {"shared-child@2.0.0": {"scope": "shared"}}),
        date(2000, 8, 14),
        evaluation_func=None,
    )
    child = pipeline.dependency_pipelines["shared-child"]
    assert child.algorithm_version == "2.0.0"
    assert child.parameter_source_path() != pipeline.parameter_source_path()


@pytest.mark.parametrize("task", ["encode", "audit"])
@pytest.mark.parametrize("scope", ["shared", "slot"])
def test_composed_features_use_root_parameter_source(tmp_path, monkeypatch, task, scope):
    (tmp_path / "composition.json").write_text("{}")
    monkeypatch.setattr("hotvect.pyhotvect.read_algorithm_definition_from_jar", lambda **_: _definition("child", "1"))
    context = _context(tmp_path)._replace(
        shared_algorithm_jars={"child@1": tmp_path / "child.jar"} if scope == "shared" else None,
        algorithm_source=FixedCompositionSource(tmp_path / "composition.json") if scope == "slot" else None,
    )
    definition = _definition("parent", "1", {"child@1" if scope == "shared" else "child": {"scope": scope}})
    definition["training_command"] = "train"
    pipeline = AlgorithmPipeline(context, definition, date(2000, 8, 14), evaluation_func=None, execute_audit=True)
    pipeline.validate_shared_composition()
    monkeypatch.setattr(pipeline, "_write_fixed_composition", lambda task: str(tmp_path / "composition.json"))
    Path(pipeline.metadata_path()).mkdir(parents=True)
    command = pipeline._base_command(task, str(tmp_path / "metadata")) + pipeline._parameter_arguments()
    assert "--composition" in command
    assert command.count("--parameters") == 1
    assert command[command.index("--parameters") + 1] == pipeline.parameter_source_path()


def test_shared_pipeline_rejects_missing_and_wrong_version_artifacts(tmp_path, monkeypatch):
    definition = _definition("parent", "1.0.0", {"shared-child@2.0.0": {"scope": "shared"}})
    with pytest.raises(ValueError, match="independent artifact binding"):
        AlgorithmPipeline(_context(tmp_path), definition, date(2000, 8, 14), evaluation_func=None)
    monkeypatch.setattr(
        "hotvect.pyhotvect.read_algorithm_definition_from_jar", lambda **_: _definition("shared-child", "3.0.0")
    )
    with pytest.raises(ValueError, match="identity differs"):
        AlgorithmPipeline(
            _context(tmp_path)._replace(shared_algorithm_jars={"shared-child@2.0.0": tmp_path / "wrong.jar"}),
            definition,
            date(2000, 8, 14),
            evaluation_func=None,
        )


def test_algorithm_pipeline_ignores_list_dependency_version_offline(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "hotvect.pyhotvect.read_algorithm_definition_from_jar",
        lambda **_: _definition("child", "3.0.0"),
    )

    pipeline = AlgorithmPipeline(
        algorithm_pipeline_context=_context(tmp_path),
        algorithm_definition=_definition("parent", "1.0.0", ["child@2.0.0"]),
        training_cutoff_time=datetime(2000, 8, 14, tzinfo=timezone.utc),
        evaluation_func=None,
    )

    assert set(pipeline.dependency_pipelines) == {"child"}
    assert pipeline.dependency_pipelines["child"].algorithm_version == "3.0.0"


@pytest.mark.parametrize(
    "dependencies",
    [
        {"foo@1": {"scope": "shared"}, "foo": {}},
        {"foo": {}, "foo@1": {"scope": "shared"}},
    ],
)
def test_algorithm_pipeline_rejects_colliding_logical_dependency_names(tmp_path, dependencies):
    with pytest.raises(
        ValueError,
        match=r"Dependencies (foo@1 and foo|foo and foo@1) resolve to the same logical dependency name foo",
    ):
        AlgorithmPipeline(
            algorithm_pipeline_context=_context(tmp_path),
            algorithm_definition=_definition("parent", "1.0.0", dependencies),
            training_cutoff_time=datetime(2000, 8, 14, tzinfo=timezone.utc),
            evaluation_func=None,
        )


def test_algorithm_pipeline_rejects_duplicate_list_dependency_names(tmp_path):
    with pytest.raises(ValueError, match=r"Dependency foo is declared more than once"):
        AlgorithmPipeline(
            algorithm_pipeline_context=_context(tmp_path),
            algorithm_definition=_definition("parent", "1.0.0", ["foo", "foo"]),
            training_cutoff_time=datetime(2000, 8, 14, tzinfo=timezone.utc),
            evaluation_func=None,
        )


@pytest.mark.parametrize(
    ("dependency", "declaration", "message"),
    [
        ("candidate@2", {"scope": "slot"}, "must not declare an algorithm version"),
        ("candidate_slot", {"scope": "slot"}, "must match ^[a-z0-9-]+$"),
        ("private", {"scope": "private"}, "must not declare scope: private"),
        ("candidate", {"scope": "slot", "extra": True}, "must contain only scope: slot and optionally optional"),
        ("candidate", {"scope": "slot", "optional": "yes"}, "optional must be a boolean"),
    ],
)
def test_algorithm_pipeline_rejects_invalid_scoped_dependency_declarations(tmp_path, dependency, declaration, message):
    with pytest.raises(ValueError, match=re.escape(message)):
        AlgorithmPipeline(
            algorithm_pipeline_context=_context(tmp_path),
            algorithm_definition=_definition("parent", "1.0.0", {dependency: declaration}),
            training_cutoff_time=datetime(2000, 8, 14, tzinfo=timezone.utc),
            evaluation_func=None,
        )


@pytest.mark.parametrize("optional", [True, False])
def test_algorithm_pipeline_accepts_optional_slot_declarations(tmp_path, optional):
    pipeline = AlgorithmPipeline(
        algorithm_pipeline_context=_context(tmp_path),
        algorithm_definition=_definition("parent", "1.0.0", {"policy-slot": {"scope": "slot", "optional": optional}}),
        training_cutoff_time=date(2000, 8, 14),
        evaluation_func=None,
    )

    assert pipeline.dependency_pipelines == {}


@pytest.mark.parametrize("dependencies", [False, 0, ""])
def test_algorithm_pipeline_rejects_falsy_non_collection_dependencies(tmp_path, dependencies):
    with pytest.raises(
        ValueError, match=f"dependencies must be an array or object but found {type(dependencies).__name__}"
    ):
        AlgorithmPipeline(
            algorithm_pipeline_context=_context(tmp_path),
            algorithm_definition=_definition("parent", "1.0.0", dependencies),
            training_cutoff_time=datetime(2000, 8, 14, tzinfo=timezone.utc),
            evaluation_func=None,
        )


@pytest.mark.parametrize(
    ("dependencies", "message"),
    [
        ([False], "Dependency entries must be strings"),
        ({1: {}}, "Dependency references must be strings"),
        ({"child": False}, "Dependency declaration for child must be a JSON object"),
    ],
)
def test_algorithm_pipeline_rejects_invalid_dependency_entries(tmp_path, dependencies, message):
    with pytest.raises(ValueError, match=message):
        AlgorithmPipeline(
            algorithm_pipeline_context=_context(tmp_path),
            algorithm_definition=_definition("parent", "1.0.0", dependencies),
            training_cutoff_time=datetime(2000, 8, 14, tzinfo=timezone.utc),
            evaluation_func=None,
        )


@pytest.mark.parametrize("dependencies", [["child"], {"child": {}}])
def test_private_state_rejects_patch_configuration_before_training(tmp_path, monkeypatch, dependencies):
    child = _definition("child", "1")
    child["snapshot_generator_factory_classname"] = "example.SnapshotFactory"
    child["patch_generator_factory_classname"] = "example.PatchFactory"
    child["parameter_updates"] = {"snapshot_interval": "P1D", "patch_interval": "PT15M"}
    monkeypatch.setattr("hotvect.pyhotvect.read_algorithm_definition_from_jar", lambda **_: child)
    with pytest.raises(ValueError, match="Private dependency parent/child requires complete snapshots"):
        AlgorithmPipeline(
            _context(tmp_path),
            _definition("parent", "1", dependencies),
            datetime(2000, 10, 26, tzinfo=timezone.utc),
            evaluation_func=None,
        )


def test_shared_patch_producer_can_be_prepared_as_its_own_root(tmp_path, monkeypatch):
    child = _definition("child", "1")
    child["snapshot_generator_factory_classname"] = "example.SnapshotFactory"
    child["patch_generator_factory_classname"] = "example.PatchFactory"
    child["parameter_updates"] = {"snapshot_interval": "P1D", "patch_interval": "PT15M"}
    monkeypatch.setattr("hotvect.pyhotvect.read_algorithm_definition_from_jar", lambda **_: child)
    context = _context(tmp_path)._replace(shared_algorithm_jars={"child@1": tmp_path / "child.jar"})
    pipeline = AlgorithmPipeline(
        context,
        _definition("parent", "1", {"child@1": {"scope": "shared"}}),
        datetime(2000, 10, 26, tzinfo=timezone.utc),
        evaluation_func=None,
    )
    assert (
        pipeline.dependency_pipelines["child"].algorithm_definition["parameter_updates"] == child["parameter_updates"]
    )
    producer = AlgorithmPipeline(context, child, datetime(2000, 10, 26, tzinfo=timezone.utc), evaluation_func=None)
    assert producer.algorithm_name == "child"
