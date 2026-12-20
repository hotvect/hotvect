# Hotvect Python SDK

Install `hotvect-sdk` in your algorithm project’s locked Python environment to
compute custom metrics from saved Hotvect predictions. The SDK depends only on
`orjson` and can also be used from a standalone Python script.

```python
from pathlib import Path

from hotvect_sdk.evaluation import MetricEstimate
from hotvect_sdk.predictions import PredictionReader


def sum_reward(prediction_path: Path) -> dict[str, MetricEstimate]:
    rows = PredictionReader(prediction_path).iter_rows()
    return {"sum_reward": {"value": sum(sum(row.rewards) for row in rows)}}
```

`iter_rows()` provides typed ranking rows and applies the configured
`MissingRewardPolicy`. Use `iter_records()` for complete saved JSON objects,
including action IDs, custom properties, and requests with empty results.
Both methods stream single files or directories of prediction shards and support gzip.

Register the function once in the algorithm definition:

```json
{"evaluation": {"functions": ["evaluation/metrics.py:sum_reward"]}}
```

The function returns a non-empty `dict[str, MetricEstimate]`. Hotvect reports each
key as a metric, so one function can compute several metrics in one pass.
