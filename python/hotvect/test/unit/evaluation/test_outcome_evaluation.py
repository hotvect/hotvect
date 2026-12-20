import json
from dataclasses import replace

import pytest
from hotvect_sdk.predictions import PredictionReader

from hotvect.evaluation.configuration import resolve_evaluation
from hotvect.evaluation.evaluation import standard_evaluation
from hotvect.evaluation.metrics import MetricMeanReward
from hotvect.offline.task import DirectAlgorithmSource, OfflineTaskSpec, build_offline_task_main_args


def test_short_and_empty_lists_keep_the_fixed_denominator(tmp_path):
    path = tmp_path / "predictions.jsonl"
    rows = [
        [{"rank": 1, "score": 3, "reward": 30}, {"rank": 0, "score": 1, "reward": 4}],
        [{"rank": 0, "score": 2, "reward": 2}],
        [],
    ]
    path.write_text(
        "".join(json.dumps({"example_id": str(i), "result": actions}) + "\n" for i, actions in enumerate(rows))
    )
    selected, _, args = resolve_evaluation(
        {
            "include_defaults": False,
            "metrics": {"mean_reward_at_2": {}, "mean_reward_at_1": {}, "mean_score": {}},
        }
    )
    result = standard_evaluation(path, metric_names=selected, **args)
    assert result["mean_reward_at_1"]["value"] == 2
    assert result["mean_reward_at_2"]["value"] == 6
    assert result["mean_score"]["value"] == 2
    assert "skipped" not in result

    path.write_text('{"example_id":"empty","result":[]}\n' * 2)
    result = standard_evaluation(path, mean_reward_ks=[3])
    assert result["mean_reward_at_3"] == {"value": 0, "ci95_lower": 0, "ci95_upper": 0}
    assert "mean_score" not in result and "skipped" not in result
    assert "skipped" in standard_evaluation(path)


def test_reward_only_policy_accepts_ranked_results_without_model_scores(tmp_path):
    path = tmp_path / "unscored.jsonl"
    path.write_text('{"result":[{"rank":0,"reward":2}]}\n')
    assert standard_evaluation(path, metric_names={"mean_reward_at_4"})["mean_reward_at_4"]["value"] == 0.5


@pytest.mark.parametrize("themes", [[], [{"result": []}, {"result": [{"rank": 0, "reward": 2}]}]])
def test_multithemed_predictions_require_a_theme_aware_metric(tmp_path, themes):
    path = tmp_path / "predictions.jsonl"
    record = {"example_id": "multi", "themes": themes}
    path.write_text(json.dumps(record) + "\n")
    with pytest.raises(ValueError, match=r"example_id=multi.*theme-aware custom metric.*iter_records"):
        standard_evaluation(path, metric_names={"mean_reward_at_24"})
    assert list(PredictionReader(path).iter_records()) == [record]


@pytest.mark.parametrize("k", [None, -1, 0, True, 1.5])
def test_invalid_fixed_denominator(k):
    with pytest.raises(ValueError, match="positive integer"):
        MetricMeanReward(k)


def test_generation_only_writes_outcomes(tmp_path):
    spec = OfflineTaskSpec(
        "generate-outcome",
        tmp_path / "meta",
        DirectAlgorithmSource(tmp_path / "generator.jar", "g"),
        source_path=tmp_path / "data",
        predictions_path=tmp_path / "predictions",
        outcomes_path=tmp_path / "outcomes.parquet",
    )
    args = build_offline_task_main_args(spec)
    assert args[args.index("--outcomes") + 1] == str(spec.outcomes_path)
    assert {"--reward-function", "--reward-jar", "--dest"}.isdisjoint(args)
    for option in ({"reward_function": "test.Reward"}, {"reward_jar": tmp_path / "p.jar"}, {"dest_path": tmp_path}):
        with pytest.raises(ValueError, match="apply-reward"):
            build_offline_task_main_args(replace(spec, **option))


def test_run_selects_generator_and_reward_independently(tmp_path):
    spec = OfflineTaskSpec(
        "apply-reward",
        tmp_path / "meta",
        DirectAlgorithmSource(tmp_path / "generator.jar", "g"),
        predictions_path=tmp_path / "predictions",
        outcomes_path=tmp_path / "outcomes.parquet",
        dest_path=tmp_path / "rescored",
        reward_function="test.Reward",
        reward_jar=tmp_path / "predictor.jar",
    )
    args = build_offline_task_main_args(spec)
    assert args[args.index("--algorithm-definition") + 1] == "g"
    assert args[args.index("--reward-function") + 1] == "test.Reward"
    assert args[args.index("--reward-jar") + 1] == str(spec.reward_jar)
    assert "--source" not in args
