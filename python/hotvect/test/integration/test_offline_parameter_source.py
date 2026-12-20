import json
import subprocess
import zipfile
from datetime import timedelta
from pathlib import Path

import pytest

from hotvect import hotvectjar
from hotvect.cli.main import main
from hotvect.parameter_store import ParameterRequirement, ParameterStore
from hotvect.test.unit.test_offline_parameter_history import START
from hotvect.test.unit.test_training_execution import archive, scheduled_generation
from hotvect.text_data_files import list_text_data_files


@pytest.mark.parametrize(
    "historical,task",
    [
        (False, "encode"),
        (False, "predict"),
        (True, "predict"),
        (False, "performance-test"),
        (True, "performance-test"),
    ],
)
def test_unregistered_state_cli_uses_candidate_history_without_ems_or_logged_id_override(tmp_path, historical, task):
    fixture = Path(__file__).with_name("fixtures") / "OfflineHistoryFixture.java"
    classes = tmp_path / "classes"
    classes.mkdir()
    subprocess.run(["javac", "-cp", str(hotvectjar.HOTVECT_JAR_PATH), "-d", str(classes), str(fixture)], check=True)
    state = {
        "algorithm_name": "state",
        "algorithm_version": "1.0.0",
        "algorithm_factory_classname": "fixture.OfflineHistoryFixture$State",
        "parameter_updates": {"snapshot_interval": "P1D", "patch_interval": "PT15M"},
    }
    root = {
        "algorithm_name": "ranker",
        "algorithm_version": "1.0.0",
        "algorithm_factory_classname": "fixture.OfflineHistoryFixture$Factory",
        "transformer_factory_classname": "fixture.OfflineHistoryFixture$Features",
        "encoder_factory_classname": "fixture.OfflineHistoryFixture$Encoder",
        "decoder_factory_classname": "fixture.OfflineHistoryFixture$Decoder",
        "reward_function_factory_classname": "fixture.OfflineHistoryFixture$Reward",
        "dependencies": {"state@1.0.0": {"scope": "shared"}},
    }
    jar = tmp_path / "candidate.jar"
    with zipfile.ZipFile(jar, "w") as output:
        for item in classes.rglob("*.class"):
            output.write(item, str(item.relative_to(classes)))
        for definition in (state, root):
            output.writestr(definition["algorithm_name"] + "-algorithm-definition.json", json.dumps(definition))
    store = ParameterStore((tmp_path / "parameters").as_uri())
    ids = []
    for minute, suffix, value in [(0, "snapshot", 10), (15, "a", 2), (15, "b", 2)]:
        cutoff = START + timedelta(minutes=minute)
        generation = scheduled_generation(
            cutoff, artifact_type="patch" if minute else "snapshot", base=START if minute else None
        )
        parameter_id = cutoff.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ-") + suffix
        path = archive(tmp_path, state, parameter_id=parameter_id, generation=generation, model=str(value).encode())
        store.publish(path, ParameterRequirement(state, cutoff, generation=generation))
        ids.append(parameter_id)
    composition = tmp_path / "composition.json"
    composition.write_text(
        json.dumps(
            {
                "root": "ranker@1.0.0",
                "slot_bindings": {},
                "algorithms": {"ranker@1.0.0": {"jar_uri": jar.as_uri()}, "state@1.0.0": {"jar_uri": jar.as_uri()}},
            }
        )
    )
    arguments = ["--composition", str(composition), "--parameter-store", store.prefix]
    if historical:
        start, end = [(START + timedelta(minutes=value)).isoformat() for value in (5, 30)]
        state_document = {
            "algorithms": {},
            "slots": {
                "search": {
                    "slot_salt": "search",
                    "total_number_of_shards": 1,
                    "experiments": [],
                    "user_forced_assignments": [],
                    "default_variant": {
                        "variant_id": 1,
                        "created_at": start,
                        "is_default": True,
                        "algorithm": {
                            "algorithm_name": "ranker",
                            "algorithm_version": "1.0.0",
                            "absolute_s3_algorithm_jar_path": jar.as_uri(),
                        },
                    },
                }
            },
        }
        history = tmp_path / "history.json"
        history.write_text(
            json.dumps(
                {
                    "root_slot": "search",
                    "from": start,
                    "through": end,
                    "captured_at": end,
                    "periods": [{"from": start, "through": end, "state": state_document}],
                }
            )
        )
        arguments += [
            "--algorithm-jar",
            str(jar),
            "--algorithm-name",
            "ranker",
            "--ems-slot",
            "search",
            "--ems-history",
            str(history),
            "--request-time-json-pointer",
            "/at",
            "--assignment-key-json-pointer",
            "/customer",
        ]
    requests = tmp_path / "requests.jsonl"
    requests.write_text(
        "\n".join(
            json.dumps({"at": (START + timedelta(minutes=minute)).isoformat(), "pid": pid, "customer": "test-user"})
            for minute, pid in [(19, ids[-1]), (21, ids[0])]
        )
        + "\n"
    )
    output = tmp_path / "predictions"
    if task == "performance-test":
        arguments += ["--samples", "2", "--sample-pool-size", "2", "--target-throughput-fraction", "0"]
    assert (
        main(
            [
                "algorithm",
                task,
                *arguments,
                "--source-path",
                str(requests),
                "--dest-path",
                str(output),
                "--metadata-path",
                str(tmp_path / "metadata"),
            ]
        )
        == 0
    )
    if task == "performance-test":
        return
    if task == "encode":
        assert sorted(float(line) for path in output.glob("*.txt") for line in path.read_text().splitlines()) == [
            10.0,
            12.0,
        ]
        return
    rows = [json.loads(line) for path in list_text_data_files(output) for line in path.read_text().splitlines()]
    assert sorted(row["result"][0]["score"] for row in rows) == [10.0, 12.0]
