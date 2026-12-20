"""Candidate prediction uses the historical environment without replaying its original root."""

import copy
import json
from zipfile import ZipFile

import pytest

from hotvect.cli.main import main
from hotvect.test.integration.test_slot_evaluation_worker import replay_fixture
from hotvect.text_data_files import list_text_data_files


@pytest.mark.parametrize("add_slot,task", [(False, "predict"), (True, "predict"), (False, "performance-test")])
def test_candidate_cli_preserves_dependency_assignments_and_applies_root_override(tmp_path, add_slot, task):
    jar, states, selections = replay_fixture(tmp_path, "ranker")
    candidate = tmp_path / "candidate.jar"
    with ZipFile(jar) as source, ZipFile(candidate, "w") as target:
        for name in source.namelist():
            data = source.read(name)
            if name == "root-algorithm-definition.json":
                definition = json.loads(data)
                definition["algorithm_version"] = "2"
                if add_slot:
                    definition["dependencies"]["new-slot"] = {"scope": "slot"}
                data = json.dumps(definition).encode()
            target.writestr(name, data)
    bounds = ["2000-09-26T00:00:00Z", "2000-09-26T12:00:00Z", "2000-09-27T00:00:00Z"]
    periods = []
    for i, index in enumerate((0, 2)):
        state = json.loads(states[index].read_text())
        if add_slot:
            # Both variants are active, but EMS would assign 99: the existing logged variant must win.
            slot = state["slots"]["child-slot"]
            other = copy.deepcopy(slot["default_variant"])
            other.update(variant_id=99, is_default=False, is_control=True, shard_allocation_ratio=1)
            slot["experiments"] = [
                {
                    "experiment_id": 1,
                    "experiment_name": "other-child",
                    "created_at": bounds[0],
                    "ramp_up_percentage": 100,
                    "shards": [{"shard_id": 1, "created_at": bounds[0]}],
                    "variants": [other],
                }
            ]
            state["slots"]["new-slot"] = copy.deepcopy(slot)
            state["slots"]["new-slot"]["slot_salt"] = "new-slot"
        periods.append({"from": bounds[i], "through": bounds[i + 1], "state": state})
    history = tmp_path / "history.json"
    history.write_text(
        json.dumps(
            {
                "root_slot": "search",
                "from": bounds[0],
                "through": bounds[-1],
                "captured_at": bounds[-1],
                "periods": periods,
            }
        )
    )
    requests = tmp_path / "requests.jsonl"
    requests.write_text(
        "\n".join(
            json.dumps(row)
            for row in [
                {"at": "2000-09-26T02:00:00Z", "customer": "abc", "__serving_selection": selections[1]},
                {"at": "2000-09-26T14:00:00Z", "customer": "abc", "__serving_selection": selections[2]},
                {"at": "2000-09-26T14:00:00Z", "customer": "abc"},
            ]
        )
        + "\n"
    )
    override = tmp_path / "override.json"
    override.write_text(json.dumps({"algorithm_parameters": {"positive_score": 0.7}}))
    output = tmp_path / "predictions"
    assert (
        main(
            [
                "algorithm",
                task,
                "--algorithm-jar",
                str(candidate),
                "--algorithm-name",
                "root",
                "--algorithm-override",
                str(override),
                "--ems-slot",
                "search",
                "--ems-history",
                str(history),
                "--request-time-json-pointer",
                "/at",
                "--assignment-key-json-pointer",
                "/customer",
                "--source-path",
                str(requests),
                *(
                    ["--dest-path", str(output)]
                    if task == "predict"
                    else [
                        "--samples",
                        "3",
                        "--sample-pool-size",
                        "3",
                        "--target-throughput-fraction",
                        "0",
                    ]
                ),
                "--metadata-path",
                str(tmp_path / "metadata"),
            ]
        )
        == 0
    )
    if task == "performance-test":
        metadata = json.loads((tmp_path / "metadata" / "metadata.json").read_text())
        assert metadata["samples"] == 3
        assert metadata["workload_mode"] == "realtime"
        assert metadata["execution_defaults_algorithm"] == "root@2"
        assert metadata["max_threads"] > 0
        assert metadata["batch_size"] == 32
        assert metadata["queue_length"] == metadata["max_threads"] * 4
        assert metadata["ems_state_source"].endswith("#from=2000-09-26T12:00:00Z")
        return
    rows = [json.loads(line) for path in list_text_data_files(output) for line in path.read_text().splitlines()]
    assert len(rows) == 3
    for row in rows:
        selected = row["candidate_selection"]
        assert (
            selected["runtimeId"]["algorithm"]["hyperparameterizedAlgorithmId"]["algorithmId"]["algorithmVersion"]
            == "2"
        )
        assert "replayed_selection" not in row
        assert row["result"][0]["score"] == 0.7
    assert sum(row.get("selection_estimated", False) for row in rows) == (3 if add_slot else 1)
    logged = [row for row in rows if row["recorded_selection"] is not None]
    assert {row["candidate_selection"]["assignments"]["child-slot"]["variantId"] for row in logged} == {"11", "12"}
    assert {row["recorded_selection"]["assignments"]["search"]["variantId"] for row in logged} == {"1", "2"}
    if add_slot:
        assert {row["candidate_selection"]["assignments"]["new-slot"]["variantId"] for row in rows} == {"99"}
