"""Exercise the JVM metadata/prediction boundary through the complete Python report worker."""

import copy
import json
import os
import subprocess
from pathlib import Path
from zipfile import ZipFile

import orjson
import pytest

from hotvect import hotvectjar
from hotvect.schedule import evaluation_worker
from hotvect.test.unit.test_slot_evaluation_worker import configured_worker
from hotvect.text_data_files import list_text_data_files


def replay_fixture(tmp_path, algorithm_type):
    source = Path(__file__).with_name("fixtures") / "SlotReplayFixture.java"
    classes = tmp_path / "classes"
    classes.mkdir()
    compiled = subprocess.run(
        ["javac", "-cp", str(hotvectjar.HOTVECT_JAR_PATH), "-d", str(classes), str(source)],
        capture_output=True,
        text=True,
    )
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    factory, decoder = {
        "ranker": ("Factory", "Decoder"),
        "search": ("SearchFactory", "SearchDecoder"),
    }[algorithm_type]
    jar = tmp_path / "replay.jar"
    with ZipFile(jar, "w") as archive:
        for compiled in classes.rglob("*.class"):
            archive.write(compiled, str(compiled.relative_to(classes)))
        for name, dependencies in (
            ("root", {"child-slot": {"scope": "slot"}}),
            ("child", {"leaf_with_Underscore": {}}),
            ("leaf_with_Underscore", {}),
        ):
            archive.writestr(
                f"{name}-algorithm-definition.json",
                json.dumps(
                    {
                        "algorithm_name": name,
                        "algorithm_version": "1",
                        "algorithm_factory_classname": f"fixture.SlotReplayFixture${factory}",
                        "decoder_factory_classname": f"fixture.SlotReplayFixture${decoder}",
                        "reward_function_factory_classname": "fixture.SlotReplayFixture$Reward",
                        "dependencies": dependencies,
                    }
                ),
            )

    states = []
    for index, (root_variant, child_variant) in enumerate(((1, 11), (2, 11), (1, 12))):
        state = {"algorithms": {}, "slots": {}}
        for slot, algorithm, variant in (
            ("search", "root", root_variant),
            ("child-slot", "child", child_variant),
        ):
            state["slots"][slot] = {
                "slot_salt": slot,
                "total_number_of_shards": 1,
                "default_variant": {
                    "variant_id": variant,
                    "algorithm": {
                        "algorithm_name": algorithm,
                        "algorithm_version": "1",
                        "absolute_s3_algorithm_jar_path": jar.as_uri(),
                    },
                    "created_at": "2000-09-25T00:00:00Z",
                    "is_default": True,
                },
                "experiments": [],
                "user_forced_assignments": [],
            }
        path = tmp_path / f"state-{index}.json"
        path.write_text(json.dumps(state))
        states.append(path)

    selections_path = tmp_path / "selections.json"
    prepared = subprocess.run(
        [
            "java",
            "-cp",
            os.pathsep.join((str(hotvectjar.HOTVECT_JAR_PATH), str(jar))),
            "fixture.SlotReplayFixture",
            str(selections_path),
            *map(str, states),
        ],
        capture_output=True,
        text=True,
    )
    assert prepared.returncode == 0, prepared.stdout + prepared.stderr
    return jar, states, orjson.loads(selections_path.read_bytes())


@pytest.mark.parametrize("algorithm_type", ["ranker", "search"])
def test_real_jvm_replay_produces_strict_report_with_exact_selection_counts(tmp_path, monkeypatch, algorithm_type):
    jar, states, selections = replay_fixture(tmp_path, algorithm_type)
    s3, target = configured_worker(tmp_path, monkeypatch)
    bounds = ["2000-09-26T00:00:00Z", "2000-09-26T08:00:00Z", "2000-09-26T16:00:00Z", "2000-09-27T00:00:00Z"]
    history = {
        "root_slot": "search",
        "from": bounds[0],
        "through": bounds[-1],
        "captured_at": bounds[-1],
        "periods": [
            {"from": bounds[i], "through": bounds[i + 1], "state": json.loads(state.read_bytes())}
            for i, state in enumerate(states)
        ],
    }
    s3.objects[target.history_uri.removeprefix("s3://test/")] = json.dumps(history).encode()
    s3.objects["contracts/domain.jar"] = jar.read_bytes()

    unprepared = copy.deepcopy(selections[0])
    unprepared["assignments"]["search"]["variantId"] = "99"
    stale = copy.deepcopy(selections[0])
    stale["runtimeId"]["algorithm"]["parameterId"] = "not-retained"
    logged = [selections[0], selections[0], selections[2], unprepared, stale]
    rows = [{"metadata": {"debug": {"__serving_selection": selection}}} for selection in logged]
    rows[-1]["occurred_at"] = "2000-09-26T02:00:00Z"
    rows.append({})
    rows.append({"occurred_at": "2000-09-26T08:00:00Z", "customer_id": "customer"})
    (tmp_path / "input/data/requests/part-00000.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))

    # Only the cloud boundary is injected: _run_task, Java Main, grouping and metrics all run.
    evaluation_worker.run_slot_evaluation_from_sagemaker_env()

    report = orjson.loads(s3.objects[target.report_uri.removeprefix("s3://test/")])
    coverage = report["coverage"]
    assert coverage["input_record_count"] == 7
    assert coverage["selected_record_count"] == coverage["retained_example_count"] == 5
    assert coverage["estimated_selection_record_count"] == 2
    assert coverage["skipped_record_count"] == 2
    assert coverage["skip_reasons"] == {"missing_selection": 1, "unprepared_selection": 1}
    assert coverage["decoder_filtered_record_count"] == 0
    assert len(report["selections"]) == 3
    assert len(report["summaries"]) == 1
    assert report["summaries"][0]["algorithm_name"] == "root"
    assert report["summaries"][0]["algorithm_version"] == "1"
    assert report["summaries"][0]["evaluate"]["roc_auc"]["value"] == pytest.approx(1.0)
    for selection, count in zip(selections, (3, 1, 1), strict=True):
        [result] = [item for item in report["selections"] if item["selection"] == selection]
        assert result["record_count"] == count
        if count:
            assert result["evaluation"]["roc_auc"]["value"] == pytest.approx(1.0)
        else:
            assert result["evaluation"] is None
        assert "leaf_with_Underscore" in result["selection"]["runtimeId"]["dependencies"]["child-slot"]["dependencies"]
        assert "child-slot" in result["selection"]["assignments"]

    predictions = [
        orjson.loads(line)
        for path in list_text_data_files(tmp_path / "output/slot-evaluation-output/prediction")
        for line in path.read_bytes().splitlines()
    ]
    assert len(predictions) == 5
    assert sum(len(row["result"]) for row in predictions) == 10
    if algorithm_type == "search":
        for row in predictions:
            assert row["eligible_count"] == 40
            assert row["filters"] == [
                {
                    "control_id": "categories",
                    "label": "Category",
                    "groups": [],
                    "values": [{"value": "110", "label": "Trainers", "count": 12}],
                    "tree": {
                        "nodes": [
                            {"value": "100", "label": "Shoes", "count": 40},
                            {"value": "110", "label": "Trainers", "count": 12, "parent_value": "100"},
                        ],
                        "focus_values": ["110"],
                    },
                }
            ]
    assert sum(row.get("selection_estimated", False) for row in predictions) == 2
    assert next(row for row in predictions if row.get("recorded_selection"))["recorded_selection"] == stale
    for selection, count in zip(selections, (3, 1, 1), strict=True):
        assert sum(row["replayed_selection"] == selection for row in predictions) == count
    metadata = orjson.loads(s3.objects["control/jobs/evaluation/metadata/prediction.json"])
    assert metadata["serving_selection_replay"] == coverage
