"""Exercise HTTP history, real JAR/ZIP metadata, and recursive export without request input."""
import io
import json
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests

from hotvect.experiment_management.client import ExperimentManagementClient
from hotvect.experiment_management.history import HistoryExporter, _effective_parameters, _latest, export_history
from hotvect.experiment_management.models import HistoryAlgorithm, HistoryParameter, SlotHistory
from hotvect.test.unit.test_training_requests import S3

AT = datetime(2000, 9, 27, tzinfo=timezone.utc)


def definition(name, dependencies=None, **extra):
    return {"algorithm_name": name, "algorithm_version": "1", "dependencies": dependencies or {}, **extra}


def code(name, mode="REQUIRED"):
    return HistoryAlgorithm(
        algorithm_name=name, algorithm_version="1", parameter_mode=mode, absolute_s3_jar_path="s3://test/algorithms.jar"
    )


def parameter(name, suffix, cutoff=AT, created=AT, **extra):
    return HistoryParameter(
        algorithm_name=name,
        algorithm_version="1",
        algorithm_parameter_id=f"training_cutoff_time_{cutoff:%Y%m%dT%H%M%SZ}-{suffix}",
        created_at=created,
        training_cutoff_time=cutoff,
        artifact_type="snapshot",
        absolute_s3_path=f"s3://test/{name}-{suffix}.zip",
        **extra,
    )


def slot(name, algorithm, parameters=()):
    return {
        "slot_name": name,
        "from": AT,
        "through": AT + timedelta(days=1),
        "total_number_of_shards": 4,
        "salts": [{"salt": name, "created_at": AT}],
        "variants": [{"variant_id": 1, "created_at": AT, "is_default": True, "is_control": False}],
        "experiments": [],
        "algorithm_changes": [
            {"variant_id": 1, "algorithm_name": algorithm.algorithm_name, "algorithm_version": "1", "created_at": AT}
        ],
        "shard_changes": [],
        "ramp_ups": [],
        "algorithms": [algorithm.model_dump()],
        "parameters": [p.model_dump() for p in parameters],
    }


def zip_bytes(entries):
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for name, content in entries.items():
            archive.writestr(name, json.dumps(content))
    return buffer.getvalue()


@pytest.fixture
def fixture():
    definitions = {
        "root": definition("root", {"private": {}, "state@1": {"scope": "shared"}, "policy-slot": {"scope": "slot"}}),
        "private": definition("private"),
        "state": definition("state", parameter_updates={"snapshot_interval": "P1D", "patch_interval": "PT15M"}),
        "policy": definition("policy", {"rule": {"algorithm_parameters": {"weight": 2}}}),
        "rule": definition("rule"),
    }
    s3 = S3()
    s3.objects["algorithms.jar"] = zip_bytes(
        {name + "-algorithm-definition.json": value for name, value in definitions.items()}
    )
    old = parameter("root", "old")
    new = parameter("root", "new", AT + timedelta(hours=1), AT + timedelta(hours=2))
    late_old = parameter("root", "late-old", AT - timedelta(days=1), AT + timedelta(hours=3))
    for row in (old, new, late_old):
        s3.objects[row.absolute_s3_path.removeprefix("s3://test/")] = zip_bytes(
            {
                name
                + "/algorithm-parameters.json": {
                    "algorithm_name": name,
                    "algorithm_version": "1",
                    "parameter_id": row.algorithm_parameter_id,
                    "training_cutoff_time": row.training_cutoff_time.isoformat(),
                    "algorithm_definition": definitions[name],
                }
                for name in ("root", "private")
            }
        )
    snapshot = parameter("state", "snapshot", AT - timedelta(days=1), AT - timedelta(days=1))
    patch = parameter("state", "patch", AT + timedelta(minutes=15))
    patch.artifact_type = "patch"
    patch.base_training_cutoff_time = snapshot.training_cutoff_time
    histories = {
        "search": slot("search", code("root"), [old, new, late_old]),
        "policy-slot": slot("policy-slot", code("policy", "NONE")),
    }
    calls = []

    class Client:
        def get_slot_history(self, name, *, start, through):
            calls.append(("slot", name, start, through))
            return SlotHistory.model_validate(histories[name])

        def get_algorithm(self, name, version):
            return code(name)

        def get_latest_snapshot(self, name, version, *, through):
            calls.append(("snapshot", through))
            return snapshot if snapshot.training_cutoff_time <= through else None

        def get_parameter_revisions(self, name, version, *, start, through):
            calls.append(("revisions", start, through))
            return [r for r in (snapshot, patch) if start < r.training_cutoff_time <= through]

    return SimpleNamespace(
        client=Client(),
        s3=s3,
        histories=histories,
        definitions=definitions,
        old=old,
        new=new,
        snapshot=snapshot,
        patch=patch,
        calls=calls,
    )


def test_export_uses_registration_time_and_cutoff_order_and_discovers_private_and_slot_children(fixture, tmp_path):
    output = tmp_path / "history.json"
    history = export_history(
        fixture.client, s3=fixture.s3, root_slot="search", start=AT, through=AT + timedelta(days=1), output=output
    )
    assert json.loads(output.read_bytes()) == history
    assert len(history["periods"]) == 2  # Late registration of an older cutoff changes nothing.
    first, second = history["periods"]
    assert first["through"] == second["from"] == (AT + timedelta(hours=2)).isoformat()
    for period, expected in ((first, fixture.old), (second, fixture.new)):
        state = period["state"]
        assert set(state["slots"]) == {"search", "policy-slot"}
        assert (
            state["slots"]["search"]["default_variant"]["algorithm"]["latest_algorithm_parameter"]
            == expected.algorithm_parameter_id
        )
        assert [r["artifact_type"] for r in state["parameter_revisions"]["state@1"]] == ["snapshot", "patch"]
    assert ("snapshot", AT - timedelta(minutes=5)) in fixture.calls
    assert ("revisions", fixture.snapshot.training_cutoff_time, AT + timedelta(days=1)) in fixture.calls
    assert set(fixture.s3.reads) == {"algorithms.jar", "root-old.zip", "root-new.zip"}
    assert first["state"]["parameter_revisions"]["state@1"] is second["state"]["parameter_revisions"]["state@1"]


def test_never_effective_registrations_need_no_archives_or_extra_periods(fixture, monkeypatch):
    registrations = fixture.histories["search"]["parameters"]
    registrations.extend(
        parameter("root", f"obsolete{i}", AT - timedelta(days=1), AT + timedelta(hours=4, seconds=i)).model_dump()
        for i in range(1000)
    )
    # There are deliberately no ZIPs for the obsolete registrations.
    del fixture.s3.objects["root-late-old.zip"]
    exporter = HistoryExporter(fixture.client, fixture.s3, AT, AT + timedelta(days=1))
    document = exporter.document
    periods_built = []

    def record_period(root, at, candidates):
        periods_built.append(at)
        return document(root, at, candidates)

    monkeypatch.setattr(exporter, "document", record_period)
    result = exporter.export("search")
    assert len(result["periods"]) == 2
    assert periods_built == [AT, fixture.new.created_at]
    assert set(fixture.s3.reads) == {"algorithms.jar", "root-old.zip", "root-new.zip"}


def test_simultaneous_registrations_discover_only_the_cutoff_then_bytewise_winner(fixture):
    winner = fixture.histories["search"]["parameters"][1]
    winner["algorithm_parameter_id"] = "training_cutoff_time_20000927T010000Z-a"
    losers = [
        parameter("root", "z", AT, fixture.new.created_at).model_dump(),
        parameter("root", "B", fixture.new.training_cutoff_time, fixture.new.created_at).model_dump(),
    ]
    fixture.histories["search"]["parameters"][1:1] = losers
    result = HistoryExporter(fixture.client, fixture.s3, AT, AT + timedelta(days=1)).export("search")
    assert len(result["periods"]) == 2
    assert (
        result["periods"][1]["state"]["slots"]["search"]["default_variant"]["algorithm"]["latest_algorithm_parameter"]
        == winner["algorithm_parameter_id"]
    )
    assert set(fixture.s3.reads) == {"algorithms.jar", "root-old.zip", "root-new.zip"}


def test_legacy_parameter_history_uses_stored_inferred_cutoff_and_bytewise_ties():
    def legacy(parameter_id, created):
        return HistoryParameter(
            algorithm_name="legacy",
            algorithm_version="1",
            algorithm_parameter_id=parameter_id,
            created_at=created,
            training_cutoff_time=created.replace(hour=0, minute=0, second=0, microsecond=0),
            artifact_type="snapshot",
            absolute_s3_path="s3://test/legacy.zip",
        ).model_dump()

    old = legacy("old", AT)
    # At equal inferred daily cutoffs, bytewise ID wins rather than registration/input order.
    newest = legacy("z", AT + timedelta(hours=1))
    rows = _effective_parameters([old, newest, legacy("B", AT + timedelta(hours=1))])
    assert rows == [old, newest]
    assert _latest(rows, AT + timedelta(minutes=30)) is old
    assert _latest(rows, AT + timedelta(hours=1)) is newest
    assert all(row["training_cutoff_time"] is not None for row in rows)


def test_parameter_lookup_uses_prepared_transitions_without_rescanning_history(monkeypatch):
    from hotvect.experiment_management import history

    rows = _effective_parameters(
        parameter("root", str(i), AT + timedelta(minutes=i), AT + timedelta(minutes=i)).model_dump()
        for i in range(1024)
    )
    visits = []
    time = history._time

    def count_time(row):
        visits.append(row)
        return time(row)

    monkeypatch.setattr(history, "_time", count_time)
    assert _latest(rows, AT + timedelta(minutes=512)) is rows[512]
    assert _latest(rows, AT + timedelta(minutes=512, seconds=1)) is rows[512]
    assert len(visits) <= 22
    assert _latest(rows, AT) is rows[0]
    assert _latest(rows, AT + timedelta(days=1)) is rows[-1]
    with pytest.raises(ValueError, match="No parameter registered"):
        _latest(rows, AT - timedelta(seconds=1))
    with pytest.raises(ValueError, match="No parameter registered"):
        _latest([], AT)


def test_export_includes_dependencies_introduced_by_candidate_without_loading_it(fixture, tmp_path):
    candidate = definition("candidate", {"candidate-private": {}})
    private = definition("candidate-private", {"new-policy-slot": {"scope": "slot"}})
    jar = tmp_path / "candidate.jar"
    jar.write_bytes(
        zip_bytes(
            {"candidate-algorithm-definition.json": candidate, "candidate-private-algorithm-definition.json": private}
        )
    )
    fixture.histories["new-policy-slot"] = slot("new-policy-slot", code("policy", "NONE"))
    row = {"algorithm_name": "candidate", "algorithm_version": "1", "absolute_s3_jar_path": jar.as_uri()}
    result = HistoryExporter(fixture.client, fixture.s3, AT, AT + timedelta(days=1)).export(
        "search", [(row, candidate)]
    )
    assert all("new-policy-slot" in period["state"]["slots"] for period in result["periods"])
    assert all(
        period["state"]["slots"]["search"]["default_variant"]["algorithm"]["algorithm_name"] == "root"
        for period in result["periods"]
    )  # The reusable environment does not replace its original root.


def test_variant_ramp_shard_and_salt_changes_form_time_periods(fixture):
    h = fixture.histories["policy-slot"]
    change = AT + timedelta(hours=12)
    h["experiments"] = [{"experiment_id": 7, "experiment_name": "test", "created_at": AT}]
    h["variants"].append(
        {
            "variant_id": 2,
            "experiment_id": 7,
            "created_at": AT,
            "is_default": False,
            "is_control": True,
            "shard_allocation_ratio": 1,
        }
    )
    h["algorithm_changes"].append(
        {"variant_id": 2, "algorithm_name": "policy", "algorithm_version": "1", "created_at": AT}
    )
    h["ramp_ups"] = [
        {"experiment_id": 7, "created_at": AT, "ramp_up_percentage": 0},
        {"experiment_id": 7, "created_at": change, "ramp_up_percentage": 50},
    ]
    h["shard_changes"] = [
        {"shard_id": 1, "experiment_id": 7, "created_at": AT},
        {"shard_id": 1, "experiment_id": None, "created_at": change},
    ]
    h["salts"][0]["terminated_at"] = change
    h["salts"].append({"salt": "changed", "created_at": change})
    periods = HistoryExporter(fixture.client, fixture.s3, AT, AT + timedelta(days=1)).export("policy-slot")["periods"]
    first, second = [p["state"]["slots"]["policy-slot"] for p in periods]
    assert first["experiments"][0]["ramp_up_percentage"] == 0
    assert len(first["experiments"][0]["shards"]) == 1
    assert second["experiments"][0]["ramp_up_percentage"] == 50
    assert second["experiments"][0]["shards"] == []
    assert second["slot_salt"] == "changed"


def test_rows_registered_one_by_one_take_effect_once_the_variant_or_experiment_is_complete(fixture):
    h = fixture.histories["policy-slot"]
    # EMS stamps each row separately: the default variant precedes its algorithm change, and an experiment
    # precedes its variant, whose algorithm change precedes the experiment's first ramp-up.
    slot_ready, t0, t1, t2, t3 = (AT + timedelta(hours=1, seconds=i) for i in range(5))
    h["algorithm_changes"][0]["created_at"] = slot_ready
    h["experiments"] = [{"experiment_id": 7, "experiment_name": "test", "created_at": t0}]
    h["variants"].append(
        {
            "variant_id": 2,
            "experiment_id": 7,
            "created_at": t1,
            "is_default": False,
            "is_control": True,
            "shard_allocation_ratio": 1,
        }
    )
    h["algorithm_changes"].append(
        {"variant_id": 2, "algorithm_name": "policy", "algorithm_version": "1", "created_at": t2}
    )
    h["ramp_ups"] = [{"experiment_id": 7, "created_at": t3, "ramp_up_percentage": 10}]

    periods = HistoryExporter(fixture.client, fixture.s3, AT, AT + timedelta(days=1)).export("policy-slot")["periods"]

    assert [p["from"] for p in periods] == [slot_ready.isoformat(), t3.isoformat()]
    first, second = [p["state"]["slots"]["policy-slot"] for p in periods]
    assert first["experiments"] == []
    [experiment] = second["experiments"]
    assert experiment["ramp_up_percentage"] == 10
    assert [v["variant_id"] for v in experiment["variants"]] == [2]


def test_mid_period_state_bootstrap_and_explicit_delay(fixture):
    fixture.snapshot.training_cutoff_time = AT - timedelta(hours=1)
    fixture.patch.training_cutoff_time = AT + timedelta(minutes=15)
    fixture.patch.base_training_cutoff_time = fixture.snapshot.training_cutoff_time
    fixture.definitions["state"]["parameter_updates"]["assumed_delay"] = "PT5M"
    fixture.s3.objects["algorithms.jar"] = zip_bytes(
        {name + "-algorithm-definition.json": value for name, value in fixture.definitions.items()}
    )
    through = AT + timedelta(minutes=18)
    result = HistoryExporter(fixture.client, fixture.s3, AT, through).export("search")
    rows = result["periods"][0]["state"]["parameter_revisions"]["state@1"]
    assert rows[0]["algorithm_parameter_id"] == fixture.snapshot.algorithm_parameter_id
    assert [row["algorithm_parameter_id"] for row in rows] == [
        fixture.snapshot.algorithm_parameter_id,
        fixture.patch.algorithm_parameter_id,
    ]
    assert ("snapshot", AT - timedelta(minutes=5)) in fixture.calls
    assert ("revisions", fixture.snapshot.training_cutoff_time, through) in fixture.calls


def test_feature_history_keeps_alternative_productions_at_one_cutoff(fixture):
    alternative = fixture.patch.model_copy(
        update={"algorithm_parameter_id": fixture.patch.algorithm_parameter_id + "z"}
    )
    fixture.client.get_parameter_revisions = lambda *args, **kwargs: [fixture.patch, alternative]

    result = HistoryExporter(fixture.client, fixture.s3, AT, AT + timedelta(days=1)).export("search")

    for period in result["periods"]:
        assert [row["algorithm_parameter_id"] for row in period["state"]["parameter_revisions"]["state@1"]] == [
            fixture.snapshot.algorithm_parameter_id,
            fixture.patch.algorithm_parameter_id,
            alternative.algorithm_parameter_id,
        ]


def test_same_cutoff_uses_bytewise_id_after_registration(fixture):
    fixture.histories["search"]["parameters"][1]["training_cutoff_time"] = AT
    fixture.histories["search"]["parameters"][1]["algorithm_parameter_id"] = "training_cutoff_time_20000927T000000Z-z"
    result = HistoryExporter(fixture.client, fixture.s3, AT, AT + timedelta(days=1)).export("search")
    assert (
        result["periods"][0]["state"]["slots"]["search"]["default_variant"]["algorithm"]["latest_algorithm_parameter"]
        == fixture.old.algorithm_parameter_id
    )
    assert result["periods"][1]["state"]["slots"]["search"]["default_variant"]["algorithm"][
        "latest_algorithm_parameter"
    ].endswith("-z")


def test_history_before_slot_creation_is_empty(fixture):
    fixture.histories["search"]["variants"] = []
    fixture.histories["search"]["algorithms"] = []
    fixture.histories["search"]["algorithm_changes"] = []
    assert HistoryExporter(fixture.client, fixture.s3, AT, AT + timedelta(days=1)).export("search")["periods"] == []


def test_http_client_parses_history_response_and_encodes_bounds(monkeypatch, fixture):
    def request(**kwargs):
        assert kwargs["url"] == "http://ems/slots/search/history"
        assert kwargs["params"] == {"from": AT.isoformat(), "through": (AT + timedelta(days=1)).isoformat()}
        response = requests.Response()
        response.status_code = 200
        response._content = (
            SlotHistory.model_validate(fixture.histories["search"]).model_dump_json(by_alias=True).encode()
        )
        return response

    monkeypatch.setattr("hotvect.experiment_management.client.requests.request", request)
    client = ExperimentManagementClient(base_url="http://ems", auth=SimpleNamespace())
    result = client.get_slot_history("search", start=AT, through=AT + timedelta(days=1))
    assert isinstance(result, SlotHistory)
    assert result.parameters[0].training_cutoff_time == AT


def test_export_cli_uses_normal_auth_and_accepts_dates(fixture, monkeypatch, tmp_path):
    import argparse

    from hotvect.experiment_management.commands import ExperimentCommand

    command = ExperimentCommand()
    parser = argparse.ArgumentParser()
    command.register_parser(parser)
    args = parser.parse_args(
        [
            "history",
            "export",
            "--root-slot",
            "search",
            "--from",
            "2000-09-27",
            "--through",
            "2000-09-28",
            "--output",
            str(tmp_path / "history.json"),
        ]
    )
    monkeypatch.setattr("hotvect.experiment_management.commands._create_client_from_args", lambda args: fixture.client)
    monkeypatch.setattr(
        "hotvect.extra.config.try_load_config", lambda: {"aws": {"profile": "history-reader", "region": "eu-west-1"}}
    )

    def session(*, profile_name, region_name):
        assert (profile_name, region_name) == ("history-reader", "eu-west-1")
        return SimpleNamespace(client=lambda service: fixture.s3)

    monkeypatch.setattr("boto3.Session", session)
    assert command.execute(args) == 0
    assert json.loads((tmp_path / "history.json").read_bytes())["from"] == AT.isoformat()


def test_ordinary_shared_models_use_historical_registrations_not_current_latest(fixture):
    fixture.definitions["state"].pop("parameter_updates")
    fixture.s3.objects["algorithms.jar"] = zip_bytes(
        {name + "-algorithm-definition.json": value for name, value in fixture.definitions.items()}
    )
    old = parameter("state", "old", AT - timedelta(days=1), AT - timedelta(hours=1))
    new = parameter("state", "new", AT + timedelta(hours=12), AT + timedelta(hours=13))
    late_old = parameter("state", "late-old", AT - timedelta(days=2), AT + timedelta(hours=14))

    def history_request(name, version, *, start, through):
        fixture.calls.append(("parameter-history", name, version, start, through))
        return [old, new, late_old]

    fixture.client.get_parameter_history = history_request
    for row in (old, new, late_old):
        fixture.s3.objects[row.absolute_s3_path.removeprefix("s3://test/")] = zip_bytes(
            {
                "state/algorithm-parameters.json": {
                    "algorithm_name": "state",
                    "algorithm_version": "1",
                    "parameter_id": row.algorithm_parameter_id,
                    "training_cutoff_time": row.training_cutoff_time.isoformat(),
                    "algorithm_definition": fixture.definitions["state"],
                }
            }
        )

    history = HistoryExporter(fixture.client, fixture.s3, AT, AT + timedelta(days=1)).export("search")

    assert [p["state"]["algorithms"]["state@1"]["latestAlgorithmParameter"] for p in history["periods"]] == [
        old.algorithm_parameter_id,
        old.algorithm_parameter_id,
        new.algorithm_parameter_id,
    ]
    assert history["periods"][-1]["from"] == new.created_at.isoformat()
    assert all(p["state"]["parameter_revisions"] == {} for p in history["periods"])
    assert ("parameter-history", "state", "1", AT, AT + timedelta(days=1)) in fixture.calls
    assert {name for name in fixture.s3.reads if name.startswith("state-")} == {
        "state-old.zip",
        "state-new.zip",
    }


def test_http_parameter_history_uses_registration_bounds_and_compact_metadata(monkeypatch):
    old = parameter("shared-model", "old", AT - timedelta(days=7), AT - timedelta(days=6))
    late = parameter("shared-model", "late", AT - timedelta(days=8), AT + timedelta(hours=1))

    def request(**kwargs):
        assert kwargs["url"] == "http://ems/algorithms/shared-model/1/parameter-history"
        assert kwargs["params"] == {"from": AT.isoformat(), "through": (AT + timedelta(days=1)).isoformat()}
        response = requests.Response()
        response.status_code = 200
        response._content = json.dumps([row.model_dump(mode="json") for row in (old, late)]).encode()
        return response

    monkeypatch.setattr("hotvect.experiment_management.client.requests.request", request)
    client = ExperimentManagementClient(base_url="http://ems", auth=SimpleNamespace())
    assert client.get_parameter_history("shared-model", "1", start=AT, through=AT + timedelta(days=1)) == [old, late]


def test_http_empty_snapshot_allows_bootstrap_inside_period(fixture, monkeypatch):
    def request(**kwargs):
        assert kwargs["url"].endswith("/algorithms/state/1/latest-snapshot")
        response = requests.Response()
        response.status_code = 204
        response._content = b""
        return response

    monkeypatch.setattr("hotvect.experiment_management.client.requests.request", request)
    http = ExperimentManagementClient(base_url="http://ems", auth=SimpleNamespace())
    fixture.client.get_latest_snapshot = http.get_latest_snapshot
    fixture.snapshot.training_cutoff_time = AT
    fixture.patch.base_training_cutoff_time = AT
    result = HistoryExporter(fixture.client, fixture.s3, AT, AT + timedelta(days=1)).export("search")
    revisions = result["periods"][0]["state"]["parameter_revisions"]["state@1"]
    assert [r["artifact_type"] for r in revisions] == ["snapshot", "patch"]


def test_http_unknown_snapshot_algorithm_is_not_an_empty_inventory(monkeypatch):
    def request(**kwargs):
        response = requests.Response()
        response.status_code = 404
        response._content = b"unknown algorithm"
        return response

    monkeypatch.setattr("hotvect.experiment_management.client.requests.request", request)
    with pytest.raises(requests.HTTPError):
        ExperimentManagementClient(base_url="http://ems", auth=SimpleNamespace()).get_latest_snapshot(
            "missing", "1", through=AT
        )


def test_export_reads_archived_legacy_s3_uri_definitions_as_stored(fixture):
    fixture.definitions["root"]["test_data_spec"] = {"s3_uri": {"production": "s3://legacy/test/"}}
    fixture.definitions["private"]["train_data_spec"] = {"s3_uri": {"production": "s3://legacy/train/"}}
    fixture.definitions["state"]["source_data"] = {"offers": {"s3_uri": {"production": "s3://legacy/offers/"}}}
    fixture.definitions["policy"]["test_data_spec"] = {"s3_uri": {"production": "s3://legacy/policy/"}}
    fixture.s3.objects["algorithms.jar"] = zip_bytes(
        {name + "-algorithm-definition.json": value for name, value in fixture.definitions.items()}
    )
    for row in (fixture.old, fixture.new):
        fixture.s3.objects[row.absolute_s3_path.removeprefix("s3://test/")] = zip_bytes(
            {
                name
                + "/algorithm-parameters.json": {
                    "algorithm_name": name,
                    "algorithm_version": "1",
                    "parameter_id": row.algorithm_parameter_id,
                    "training_cutoff_time": row.training_cutoff_time.isoformat(),
                    "algorithm_definition": fixture.definitions[name],
                }
                for name in ("root", "private")
            }
        )

    result = HistoryExporter(fixture.client, fixture.s3, AT, AT + timedelta(days=1)).export("search")

    assert len(result["periods"]) == 2
    assert set(result["periods"][0]["state"]["slots"]) == {"search", "policy-slot"}
    assert "state@1" in result["periods"][0]["state"]["parameter_revisions"]


def test_export_still_validates_candidate_private_overrides_and_inputs(fixture, tmp_path):
    candidate = definition("candidate", {"candidate-private": {"dependencies": {"typo": {}}}})
    private = definition("candidate-private", {"policy-slot": {"scope": "slot"}})
    jar = tmp_path / "candidate.jar"
    jar.write_bytes(
        zip_bytes(
            {"candidate-algorithm-definition.json": candidate, "candidate-private-algorithm-definition.json": private}
        )
    )
    row = {"algorithm_name": "candidate", "algorithm_version": "1", "absolute_s3_jar_path": jar.as_uri()}

    with pytest.raises(ValueError, match="Override references unknown dependency: typo"):
        HistoryExporter(fixture.client, fixture.s3, AT, AT + timedelta(days=1)).export("search", [(row, candidate)])

    legacy_candidate = definition("candidate", {"candidate-private": {}})
    legacy_private = definition("candidate-private", train_data_spec={"s3_uri": {"production": "s3://legacy/train/"}})
    legacy_jar = tmp_path / "legacy-candidate.jar"
    legacy_jar.write_bytes(
        zip_bytes(
            {
                "candidate-algorithm-definition.json": legacy_candidate,
                "candidate-private-algorithm-definition.json": legacy_private,
            }
        )
    )
    legacy_row = {"algorithm_name": "candidate", "algorithm_version": "1", "absolute_s3_jar_path": legacy_jar.as_uri()}

    with pytest.raises(ValueError, match="s3_uri is unsupported"):
        HistoryExporter(fixture.client, fixture.s3, AT, AT + timedelta(days=1)).export(
            "search", [(legacy_row, legacy_candidate)]
        )
