"""Custom metric using the Hotvect algorithm SDK."""

from pathlib import Path

from hotvect_sdk.evaluation import MetricEstimate
from hotvect_sdk.predictions import PredictionReader


def sum_reward(prediction_path: Path, multiplier: float = 1.0) -> dict[str, MetricEstimate]:
    records = PredictionReader(prediction_path).iter_records()
    total = sum(action["reward"] for record in records for action in record["result"])
    return {"sum_reward": {"value": total * multiplier}}
