import json
import subprocess
import sys
import tomllib
from pathlib import Path
from zipfile import ZipFile


def test_train_evaluates_generated_rewards_and_preserves_artifacts_on_rerun(tmp_path):
    root = Path(__file__).resolve().parents[4]
    version = tomllib.loads((root / "python/pyproject.toml").read_text())["project"]["version"]
    fixture = root / "hotvect-integration-test/target" / f"hotvect-integration-test-{version}.jar"
    factory = "com.hotvect.integrationtest.outcome.ActionLength"
    decoder = "com.hotvect.integrationtest.demoui.DemoUiRankingDecoderFactory"
    definition = {
        "algorithm_name": "length",
        "algorithm_version": "1",
        "outcome_generator_factory_classname": factory,
        "decoder_factory_classname": decoder,
    }
    generator = tmp_path / "length.jar"
    with ZipFile(fixture) as compiled, ZipFile(generator, "w") as jar:
        for name in compiled.namelist():
            if name == factory.replace(".", "/") + ".class" or name.startswith(decoder.replace(".", "/")):
                jar.writestr(name, compiled.read(name))
        jar.writestr("length-algorithm-definition.json", json.dumps(definition))
    composition = tmp_path / "generator.json"
    composition.write_text(
        json.dumps(
            {
                "root": "length@1",
                "algorithms": {"length@1": {"jar_uri": generator.as_uri()}},
                "slot_bindings": {},
            }
        )
    )
    override = tmp_path / "override.json"
    override.write_text(
        json.dumps(
            {
                "test_data_spec": {"data_prefix": "test"},
                "evaluation": {"include_defaults": False, "metrics": {"mean_reward_at_2": {}}},
                "hotvect_execution_parameters": {"performance-test": {"enabled": False}},
            }
        )
    )
    data = tmp_path / "data/test/dt=2000-11-12"
    data.mkdir(parents=True)
    (data / "part.jsonl").write_text('{"example_id":"e","actions":[{"action_id":"abc"}]}\n')
    output = tmp_path / "output"
    runs = []
    for fmt in ("parquet", "tfrecord"):
        subprocess.run(
            [
                sys.executable,
                str(root / "python/bin/hv"),
                "algorithm",
                "train",
                "--algorithm-jar",
                str(fixture),
                "--algorithm-name",
                "demo-ranker",
                "--algorithm-override",
                str(override),
                "--training-cutoff-time",
                "2000-11-12T00:00:00Z",
                "--data-base-dir",
                str(tmp_path / "data"),
                "--output-base-dir",
                str(output),
                "--outcome-composition",
                str(composition),
                "--reward-function",
                factory + "$Reward",
                "--outcome-format",
                fmt,
            ],
            check=True,
        )
        evaluations = [json.loads(path.read_text())["evaluate"] for path in (output / "metadata").rglob("result.json")]
        [result] = [ev for ev in evaluations if ev["outcome_artifacts"]["outcomes"].endswith("." + fmt)]
        assert result["mean_reward_at_2"]["value"] == 1.5
        assert result["evaluation_policy"]["outcome_generation"] == {
            "generator": "length@1",
            "reward_function": factory + "$Reward",
        }
        runs.append(result["outcome_artifacts"])
    scoring_composition = tmp_path / "scoring.json"
    document = json.loads(composition.read_text())
    document["parameter_store"] = (tmp_path / "unavailable").as_uri()
    document["algorithms"]["state@1"] = {"jar_uri": (tmp_path / "unavailable/state.jar").as_uri()}
    scoring_composition.write_text(json.dumps(document))
    for artifacts, fmt in zip(runs, ("parquet", "tfrecord"), strict=True):
        outcomes = Path(artifacts["outcomes"])
        assert outcomes.is_file() and outcomes.suffix == "." + fmt
        prediction = json.loads(next(Path(artifacts["predictions"]).glob("part-*")).read_text())
        assert prediction["dt"] == "2000-11-12"
        assert prediction["result"][0]["reward"] == 3
        rescored = tmp_path / f"rescored-{fmt}"
        subprocess.run(
            [
                sys.executable,
                str(root / "python/bin/hv"),
                "algorithm",
                "apply-reward",
                "--composition",
                str(scoring_composition),
                "--reward-jar",
                str(fixture),
                "--reward-function",
                factory + "$Reward",
                "--outcomes",
                str(outcomes),
                "--predictions",
                artifacts["predictions"],
                "--dest-path",
                str(rescored),
                "--metadata-path",
                str(tmp_path / f"rescore-metadata-{fmt}"),
            ],
            check=True,
        )
        assert json.loads(next(rescored.glob("part-*")).read_text()) == prediction
