from typing import NotRequired, TypedDict


class MetricEstimate(TypedDict):
    """A metric value with optional paired 95% confidence bounds."""

    value: float
    ci95_lower: NotRequired[float]
    ci95_upper: NotRequired[float]
