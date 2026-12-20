import pathlib
import re
from collections.abc import Iterable, Sequence
from typing import Any, Literal

import numpy as np

from hotvect.evaluation.conversion import repack_metrics
from hotvect.evaluation.data_models import EvaluationMetadata, MetricEstimate, MetricEvaluationResult
from hotvect.evaluation.metrics import (
    MetricDiversity,
    MetricMap,
    MetricMeanReward,
    MetricMeanScore,
    MetricNdcg,
    MetricPenalisedNdcg,
    MetricPrAuc,
    MetricRocAuc,
)
from hotvect.prediction_reader import MissingRewardPolicy, PredictionReader, PredictionRow, ReadStats

_SEED = 6948


def standard_metric_names(ks=None, diversity_ks=None, mean_reward_ks=None) -> set[str]:
    ks = ks or [10, 50, 100]
    diversity_ks = diversity_ks or [5, 10, 30]
    return (
        {"roc_auc", "pr_auc", "mean_score"}
        | {f"{metric}_at_{k if k is not None else 'all'}" for metric in ("ndcg", "map") for k in ks}
        | {MetricMeanReward(k).name for k in mean_reward_ks or []}
        | {f"diversity@{k}" for k in diversity_ks}
    )


class EvaluatorBase:
    """Base class for computation of evaluation metrics from predictions."""

    def __init__(self, missing_reward_policy: MissingRewardPolicy) -> None:
        self._missing_reward_policy = missing_reward_policy
        self._include_empty_rows = False
        self._read_scores = True

    def run(self, path: pathlib.Path) -> tuple[list[MetricEvaluationResult], EvaluationMetadata]:
        kwargs = {"include_empty_rows": True} if self._include_empty_rows else {}
        if not self._read_scores:
            kwargs["read_scores"] = False
        reader = PredictionReader(path, missing_reward_policy=self._missing_reward_policy, **kwargs)
        metrics = self._run(row for row in reader.iter_rows())
        meta = self._build_metadata(reader.get_stats())
        return metrics, meta

    def _build_metadata(self, read_stats: ReadStats) -> EvaluationMetadata:
        meta: EvaluationMetadata = {"evaluation_policy": {"missing_reward_policy": str(self._missing_reward_policy)}}
        total_results = read_stats.total_results
        if self._missing_reward_policy != MissingRewardPolicy.ERROR:
            missing_reward_count = read_stats.missing_reward_count
            meta["missing_reward"] = {
                "total_examples": read_stats.total_examples,
                "examples_with_missing_reward": read_stats.examples_with_missing_reward,
                "total_results": read_stats.total_results,
                "missing_reward_count": read_stats.missing_reward_count,
                "judged_result_count": total_results - missing_reward_count,
                "missing_reward_rate": 0.0 if total_results == 0 else missing_reward_count / total_results,
                "judged_result_rate": 0.0
                if total_results == 0
                else (total_results - missing_reward_count) / total_results,
            }
        if total_results == 0 and not (self._include_empty_rows and read_stats.total_examples):
            meta["skipped"] = "This algorithm always returns empty results. No metrics can be calculated."
        return meta

    def _run(self, rows: Iterable[PredictionRow]) -> list[MetricEvaluationResult]:
        raise NotImplementedError


class StandardEvaluator(EvaluatorBase):
    """
    Computation of standard evaluation metrics.

    Includes NDCG, MAP, ROC AUC, PR AUC, diversity metrics, and mean score. Online metrics are also
    computed when corresponding data are available.
    """

    def __init__(
        self,
        ks: Sequence[int | None],
        diversity_ks: Sequence[int],
        missing_reward_policy: MissingRewardPolicy,
        metric_names: set[str] | None = None,
        mean_reward_ks: Sequence[int] | None = None,
    ) -> None:
        """
        Initialise.

        Parameters:
        - ks: k values for NDCG and MAP calculations.
        - diversity_ks: k values for diversity calculations.
        - missing_reward_policy: Missing reward policy to be forwarded to the base class.
        """

        super().__init__(missing_reward_policy)
        self._ks = ks
        self._diversity_ks = diversity_ks
        available = standard_metric_names(ks, diversity_ks, mean_reward_ks)
        available.update(name for name in metric_names or () if re.fullmatch(r"mean_reward_at_[1-9][0-9]*", name))
        self._metric_names = available if metric_names is None else metric_names
        if self._metric_names - available:
            raise ValueError(f"Unknown standard metrics: {self._metric_names - available}")
        self._mean_reward = [
            MetricMeanReward(int(name.removeprefix("mean_reward_at_")))
            for name in sorted(self._metric_names)
            if name.startswith("mean_reward_at_")
        ]
        self._include_empty_rows = bool(self._mean_reward)
        self._read_scores = self._metric_names != {metric.name for metric in self._mean_reward}

    def _calculate_metrics(
        self,
        reward_arrays: Sequence[np.ndarray],
        binary_reward_arrays: Sequence[np.ndarray],
        rank_arrays: Sequence[np.ndarray],
        score_arrays: Sequence[np.ndarray],
    ) -> dict[str, MetricEstimate]:
        """
        Calculate multiple evaluation metrics.

        Parameters:
        - reward_arrays: Reward arrays for each example.
        - binary_reward_arrays: Binary reward arrays for each example.
        - rank_arrays: Rankings for each example.
        - score_arrays: Score arrays for each example.

        Returns:
        - Dictionary with calculated metrics.
        """

        evaluate_dict = {}

        for name, calculator, rewards in (
            ("ndcg", MetricNdcg, reward_arrays),
            ("map", MetricMap, binary_reward_arrays),
        ):
            ks = [k for k in self._ks if f"{name}_at_{k if k is not None else 'all'}" in self._metric_names]
            if ks:
                evaluate_dict.update(calculator(k=ks).compute(rewards, rank_arrays))

        if self._metric_names & {"roc_auc", "pr_auc", "mean_score"}:
            all_scores = np.concatenate(score_arrays)
            if self._metric_names & {"roc_auc", "pr_auc"}:
                all_rewards = np.concatenate(binary_reward_arrays)
                # A replayed composition may have only one reward class; AUC is undefined.
                if np.unique(all_rewards).size == 2:
                    if "roc_auc" in self._metric_names:
                        evaluate_dict.update(MetricRocAuc().compute(all_rewards, all_scores))
                    if "pr_auc" in self._metric_names:
                        evaluate_dict.update(MetricPrAuc(seed=_SEED).compute(all_rewards, all_scores))
            if "mean_score" in self._metric_names:
                evaluate_dict.update(MetricMeanScore().compute(all_scores))

        return evaluate_dict

    def _calculate_all_metrics(
        self,
        reward_arrays: Sequence[np.ndarray],
        binary_reward_arrays: Sequence[np.ndarray],
        rank_arrays: Sequence[np.ndarray],
        score_arrays: Sequence[np.ndarray],
        categories: Sequence[np.ndarray],
        dimensions: dict[str, dict[Literal["ranks", "scores"], Sequence[np.ndarray]]],
    ) -> list[MetricEvaluationResult]:
        if len(rank_arrays) == 0 and len(reward_arrays) == 0 and len(score_arrays) == 0:
            return []

        metrics_dict = self._calculate_metrics(reward_arrays, binary_reward_arrays, rank_arrays, score_arrays)
        diversity_ks = [k for k in self._diversity_ks if f"diversity@{k}" in self._metric_names]
        if categories and diversity_ks:
            diversity_calculator = MetricDiversity(k=diversity_ks)
            metrics_dict.update(diversity_calculator.compute(rank_arrays, categories))

        metrics = [
            MetricEvaluationResult(name=name, is_online=False, estimate=estimate)
            for name, estimate in metrics_dict.items()
        ]

        if dimensions:
            # Only complete dimensions must be included
            for dim_name, dim_dict in dimensions.items():
                ranks = dim_dict["ranks"]
                scores = dim_dict["scores"]
                metrics_dict = self._calculate_metrics(reward_arrays, binary_reward_arrays, ranks, scores)
                for name, estimate in metrics_dict.items():
                    metrics.append(
                        MetricEvaluationResult(
                            name=name,
                            is_online=True,
                            dimension=dim_name,
                            estimate=estimate,
                        )
                    )
        return metrics

    def _run(self, rows: Iterable[PredictionRow]) -> list[MetricEvaluationResult]:
        rewards = []
        binary_rewards = []
        ranks = []
        scores = []
        categories = []
        dimensions = {}

        mean_rewards = []
        mean_ranks = []
        for prediction in rows:
            reward_array = np.asarray(prediction.rewards)
            rank_array = np.asarray(prediction.ranks)
            if self._mean_reward:
                mean_rewards.append(reward_array)
                mean_ranks.append(rank_array)
                if not prediction.num_actions:
                    continue
            rewards.append(reward_array)
            binary_rewards.append(np.asarray(prediction.binary_rewards))
            ranks.append(rank_array)
            scores.append(np.asarray(prediction.scores))
            if prediction.categories is not None:
                categories.append(np.asarray(prediction.categories))
            for dimension_name in prediction.online_ranks:
                if dimension_name not in dimensions:
                    dimensions[dimension_name] = {
                        "ranks": [],
                        "scores": [],
                    }
                dimensions[dimension_name]["ranks"].append(np.asarray(prediction.online_ranks[dimension_name]))
                dimensions[dimension_name]["scores"].append(np.asarray(prediction.online_scores[dimension_name]))

        complete_online_dimensions = {
            name for name, dim_data in dimensions.items() if len(dim_data["ranks"]) == len(rewards)
        }
        dimensions = {name: data for name, data in dimensions.items() if name in complete_online_dimensions}

        result = self._calculate_all_metrics(rewards, binary_rewards, ranks, scores, categories, dimensions)
        if mean_rewards:
            for metric in self._mean_reward:
                for name, estimate in metric.compute(mean_rewards, mean_ranks).items():
                    result.append(MetricEvaluationResult(name=name, is_online=False, estimate=estimate))
        return result


class PenalisedRewardEvaluator(EvaluatorBase):
    """
    Computation of evaluation metrics with penalisation for negative rewards.

    Only a limited set of metrics is computed.
    """

    def __init__(self, ks: Sequence[int]) -> None:
        """
        Initialise.

        Parameters:
        - ks: k values for NDCG and MAP calculations.
        - missing_reward_policy: Missing reward policy to be forwarded to the base class.
        """

        super().__init__(MissingRewardPolicy.ERROR)
        self._ks = ks

    def _run(self, rows: Iterable[PredictionRow]) -> list[MetricEvaluationResult]:
        rewards = []
        ranks = []

        for prediction in rows:
            current_rewards = np.asarray(prediction.rewards)
            current_ranks = np.asarray(prediction.ranks)
            rewards.append(current_rewards)
            ranks.append(current_ranks)

        ndcg_calculator = MetricPenalisedNdcg(k=self._ks)
        ndcgs = ndcg_calculator.compute(rewards, ranks)
        metrics = [
            MetricEvaluationResult(name=name, is_online=False, estimate=estimate) for name, estimate in ndcgs.items()
        ]

        return metrics


def standard_evaluation(
    path: str | pathlib.Path,
    ks: Sequence[int | None] | None = None,
    diversity_ks: Sequence[int] | None = None,
    missing_reward_policy: MissingRewardPolicy | str = MissingRewardPolicy.ERROR,
    metric_names: set[str] | None = None,
    mean_reward_ks: Sequence[int] | None = None,
) -> dict[str, Any]:
    """Wrapper around StandardEvaluator."""

    if isinstance(path, str):
        path = pathlib.Path(path)
    if not ks:
        ks = [10, 50, 100]
    if not diversity_ks:
        diversity_ks = [5, 10, 30]
    if not isinstance(missing_reward_policy, MissingRewardPolicy):
        missing_reward_policy = MissingRewardPolicy(missing_reward_policy)

    evaluator = StandardEvaluator(
        ks=ks,
        diversity_ks=diversity_ks,
        missing_reward_policy=missing_reward_policy,
        metric_names=metric_names,
        mean_reward_ks=mean_reward_ks,
    )
    metrics, stats = evaluator.run(path)
    return repack_metrics(metrics) | stats


def real_numbers_reward_evaluation(path: str | pathlib.Path, ks: list[int] | None = None) -> dict[str, Any]:
    """Wrapper around PenalisedRewardEvaluator."""

    if isinstance(path, str):
        path = pathlib.Path(path)
    if not ks:
        ks = [10, 50, 100]

    evaluator = PenalisedRewardEvaluator(ks=ks)
    metrics, stats = evaluator.run(path)
    return repack_metrics(metrics) | stats
