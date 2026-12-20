from datetime import date

import pytest

from hotvect.algorithm_definition_overrides import (
    apply_algorithm_definition_override,
    merge_algorithm_definition_override_fragments,
    parse_effective_algorithm_definition_payload,
)
from hotvect.backtest import attach_input_data_config_for_dependencies
from hotvect.input_revisions import Generation
from hotvect.pyhotvect import DataDependency
from hotvect.schedule.slots import SlotEvaluationSlot, request_source
from hotvect.source_uri import file_path, resolved_source_uri, source_uri, table_name
from hotvect.test.unit.test_generator_only_pipeline import _definition, _pipeline
from hotvect.test.unit.test_slot_evaluation import evaluation_settings
from hotvect.training.execution import (
    TrainingJobPlan,
    dependency_input_channels,
    generation_input_channels,
    input_window_paths,
)
from hotvect.training.sources import definition_sources, parse_input_source


@pytest.mark.parametrize(
    "uri, identifier",
    [
        ("table:offers", "offers"),
        ("table:default.offers", "default.offers"),
        ("table:example_catalog.prod.offers", "example_catalog.prod.offers"),
        ("table:%60sales%20facts%60.%60offers%2520archive%60", "`sales facts`.`offers%20archive`"),
        ("table:%60a%60%60b%60.%60offers%23eu%60", "`a``b`.`offers#eu`"),
    ],
)
def test_table_identifiers_decode_once(uri, identifier):
    assert source_uri(uri) == uri
    assert table_name(uri) == identifier


@pytest.mark.parametrize(
    "uri",
    [
        "table://example_catalog/prod/offers",
        "table:",
        "table:a..b",
        "table:foo/bar",
        "table:offers?latest",
        "table:offers#v",
        "table:%60bad%2",
        "table:%60%FF%60",
        "table:offers%00",
        "table:`raw quotes`",
        "file://remote/tmp/data",
        "file:relative/data",
        "file:///tmp/a%00b",
        "file:///tmp/raw space",
        "https://example.org/data",
    ],
)
def test_invalid_sources_fail_before_execution(uri):
    with pytest.raises(ValueError):
        source_uri(uri)


def test_declaration_replaces_location_and_preserves_other_environments(tmp_path):
    spec = {"uri": {"local": "s3://example/fixtures", "test": "s3://example/test", "production": "s3://example/offers"}}
    local = (tmp_path / "samples %20").as_uri()
    base = {"source_data": {"offers": spec}}
    override = {"source_data": {"offers": {"uri": {"local": local, "production": "table:catalog.prod.offers"}}}}
    effective = apply_algorithm_definition_override(base, override)["source_data"]["offers"]
    assert set(effective) == {"uri"}
    assert resolved_source_uri(effective, "test", "offers") == "s3://example/test/"
    assert resolved_source_uri(effective, "production", "offers") == "table:catalog.prod.offers"
    assert file_path(resolved_source_uri(effective, "local", "offers")) == tmp_path / "samples %20"
    assert base["source_data"]["offers"]["uri"]["local"] == "s3://example/fixtures"
    with pytest.raises(ValueError, match="Missing uri environment 'missing'.*local.*production.*test"):
        resolved_source_uri(effective, "missing", "offers")


@pytest.mark.parametrize("alongside_uri", [False, True])
@pytest.mark.parametrize("field", ["train_data_spec", "test_data_spec", "prediction_spec", "performance_data_spec"])
def test_retired_input_key_is_rejected_in_base_and_override(field, alongside_uri):
    spec = {"s3_uri": "s3://example/events", **({"uri": "table:events"} if alongside_uri else {})}
    diagnostic = rf"{field}.*s3_uri is unsupported.*use uri"
    with pytest.raises(ValueError, match=diagnostic):
        apply_algorithm_definition_override({field: spec}, {field: {"uri": "table:events"}})
    with pytest.raises(ValueError, match=diagnostic):
        apply_algorithm_definition_override({field: {"uri": "table:events"}}, {field: spec})


@pytest.mark.parametrize("alongside_uri", [False, True])
def test_raw_and_nested_inputs_reject_retired_key_before_planning(alongside_uri):
    spec = {"s3_uri": "s3://example/offers", **({"uri": "table:offers"} if alongside_uri else {})}
    child = {"snapshot_generator_factory_classname": "Example", "source_data": {"offers": spec}}
    embedded = {"dependencies": {"child": {"dependencies": {"leaf": child}}}}
    path = r"dependencies\.child\.dependencies\.leaf\.source_data\.offers.*s3_uri is unsupported"
    for definition in (apply_algorithm_definition_override, merge_algorithm_definition_override_fragments):
        with pytest.raises(ValueError, match=path):
            definition(embedded, None)
        with pytest.raises(ValueError, match=path):
            definition({}, embedded)
    with pytest.raises(ValueError, match=path):
        parse_effective_algorithm_definition_payload(embedded)
    with pytest.raises(ValueError, match=path):
        definition_sources(embedded, "production")
    with pytest.raises(ValueError, match=r"source_data\.offers.*s3_uri"):
        definition_sources(child, "production")
    for resolve in (
        lambda: resolved_source_uri(spec, "production", "offers"),
        lambda: parse_input_source("offers", spec, "production"),
    ):
        with pytest.raises(ValueError, match=r"offers.*s3_uri is unsupported"):
            resolve()


def test_uri_validation_is_scoped_to_inputs():
    params = {"s3_uri": "s3://outputs/archive", "source_data": {"job": {"s3_uri": "s3://arbitrary/value"}}}
    definition = {"algorithm_parameters": params, "dependencies": {"child": {"algorithm_parameters": params}}}
    assert apply_algorithm_definition_override(definition, None) == definition


def test_request_uses_table_intervals_and_exact_file_paths(tmp_path):
    root = tmp_path / "offer samples"
    selected = root / "dt=2000-09-06/hour=23/minute=45"
    selected.mkdir(parents=True)
    (selected / "_SUCCESS").touch()
    fixed = tmp_path / "lookup"
    fixed.mkdir()
    interval = {"window": "PT15M", "lag": "PT0S", "partition_duration": "PT15M"}
    definition = _definition()
    definition["source_data"] = {
        "rows": {"uri": root.as_uri(), **interval},
        "offers": {
            "uri": "table:catalog.prod.offers",
            **interval,
            "readiness": {"stream": "offers"},
        },
        "brands": {"uri": "table:catalog.prod.brands"},
        "lookup": {"uri": fixed.as_uri()},
    }
    pipeline = _pipeline(tmp_path, definition)
    output = str(tmp_path / "out")
    request = pipeline.state_generation_request(output)
    assert request["destination_dir"] == output
    start = "2000-09-06T23:45:00+00:00"
    assert request["sources"] == {
        "rows": {
            "root": str(root),
            "partition_duration": "PT15M",
            "partitions": [{"start": start, "path": str(selected)}],
        },
        "offers": {"table": "catalog.prod.offers", "partition_duration": "PT15M", "partitions": [{"start": start}]},
        "brands": {"table": "catalog.prod.brands"},
        "lookup": {"root": str(fixed)},
    }
    assert {dep.data_prefix for dep in pipeline.data_dependencies()} == set(definition["source_data"])
    with pytest.raises(ValueError, match="requires the hotvect-spark JAR task"):
        pipeline.generate_states()
    with pytest.raises(ValueError, match="SageMaker"):
        generation_input_channels([pipeline._generation()])


def test_sagemaker_refuses_static_table_before_constructing_a_job():
    plan = TrainingJobPlan(
        "state",
        None,
        "s3://artifacts/params",
        {
            "state": {
                "source_data": {
                    "offers": {"uri": "table:catalog.prod.offers"},
                }
            }
        },
        {"state": None},
        "production",
    )
    with pytest.raises(ValueError, match="SageMaker.*offers"):
        plan.committed_input_channels()


def test_sagemaker_snapshot_mounts_a_state_input_named_test_and_skips_patch_only_table(tmp_path):
    definition = _definition()
    definition["source_data"] = {
        "test": {
            "uri": "s3://samples/offers",
            "read_by": "snapshot",
            "window": "P1D",
            "lag": "PT0S",
            "partition_duration": "P1D",
        },
        "changes": {"uri": "table:shop.offers", "read_by": "patch", "lag": "PT0S", "partition_duration": "PT15M"},
    }
    pipeline = _pipeline(tmp_path, definition)
    job = {}
    attach_input_data_config_for_dependencies(
        algorithm_pipeline=pipeline,
        training_job_definition=job,
        auto_attach_data_default_s3_base=None,
        auto_attach_data_environment="production",
    )
    assert [channel["DataSource"]["S3DataSource"]["S3Uri"] for channel in job["InputDataConfig"]] == [
        "s3://samples/offers/dt=2000-09-06/"
    ]


@pytest.mark.parametrize("kind, dates", [("state", set()), ("train", {date(2000, 12, 1)})])
def test_distinct_inputs_can_share_a_logical_name(kind, dates):
    def dependency(algorithm):
        return DataDependency(algorithm, "1.0.0", "catalog", dates, kind, {"uri": f"s3://samples/{algorithm}/"})

    channels = dependency_input_channels(
        [dependency("alpha"), dependency("beta"), dependency("alpha")], lambda dep: dep.additional_properties["uri"]
    )
    assert channels == {"hv-input-0": "s3://samples/alpha/", "hv-input-1": "s3://samples/beta/"}


@pytest.mark.parametrize("old_root", ["/Volumes/shop/public/catalog", "uc://shop.public.offers"])
def test_old_parameter_zip_provenance_is_readable_without_enabling_a_new_reader(old_root, tmp_path):
    start, end = "2000-12-01T11:00:00+00:00", "2000-12-01T11:15:00+00:00"
    record = {
        "start": start,
        "end": end,
        "source": "offers",
        "source_uri": old_root,
        "partitions": [{"source": "offers", "label": start, "data_uri": old_root + "/part-1"}],
    }
    generation = Generation.from_dict(
        {"artifact_type": "snapshot", "training_cutoff_time": end, "inputs": {"offers": record}}
    )
    window = generation.inputs["offers"]
    assert window.partitions[0].data_uri == old_root + "/part-1/"
    with pytest.raises(ValueError, match="Unsupported input URI"):
        input_window_paths(window, tmp_path, None)


def test_slot_request_selects_an_environment_and_validates_the_evaluation_runner():
    config = evaluation_settings()["slots"]["search"]
    spec = config["request_data_spec"]
    spec["uri"]["production"] = "table:shop.requests"
    slot = SlotEvaluationSlot.parse("search", config, data_environment="test")
    assert request_source(slot.request_data_spec).source_uri == "s3://test/requests/search/"
    with pytest.raises(ValueError, match="SageMaker.*slot search"):
        SlotEvaluationSlot.parse("search", config, data_environment="production")


@pytest.mark.parametrize("alongside_uri", [False, True])
def test_slot_and_resolved_request_data_reject_the_old_spelling(alongside_uri):
    config = evaluation_settings()["slots"]["search"]
    spec = config["request_data_spec"]
    spec["s3_uri"] = spec["uri"] if alongside_uri else spec.pop("uri")
    with pytest.raises(ValueError, match="request_data_spec.*s3_uri is unsupported"):
        SlotEvaluationSlot.parse("search", config, data_environment="test")
    with pytest.raises(ValueError, match="request_data_spec.*s3_uri is unsupported"):
        request_source(spec)
