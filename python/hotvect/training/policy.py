"""JSON metadata value comparisons."""

from decimal import Decimal
from typing import Any


def json_values_match(left: Any, right: Any) -> bool:
    if type(left) in (int, float) and type(right) in (int, float):
        return Decimal(str(left)) == Decimal(str(right))
    if type(left) is not type(right):
        return False
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(json_values_match(value, right[key]) for key, value in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(json_values_match(a, b) for a, b in zip(left, right))
    return left == right
