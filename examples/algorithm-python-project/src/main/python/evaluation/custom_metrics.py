"""Example metric aggregating rewards computed by the Java reward function."""

import gzip
import json
from pathlib import Path


def sum_reward(prediction_path: Path, multiplier: float = 1.0) -> dict:
    files = sorted(prediction_path.rglob("*")) if prediction_path.is_dir() else [prediction_path]
    total = 0.0
    for path in files:
        if not path.is_file() or path.name.startswith((".", "_")):
            continue
        opener = gzip.open if path.suffix == ".gz" else open
        with opener(path, "rt") as source:
            for line in source:
                example = json.loads(line)
                total += sum(result["reward"] for result in example["result"])
    return {"sum_reward": {"value": total * multiplier}}
