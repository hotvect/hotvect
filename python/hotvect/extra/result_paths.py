"""Exact UTC anchors and directory names for current and historical results."""

import re
from datetime import date, datetime, timezone


def result_test_time(value: str) -> datetime:
    """Read a historical UTC test date or a timezone-aware result timestamp."""
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return datetime.combine(date.fromisoformat(value), datetime.min.time(), timezone.utc)
    timestamp = datetime.fromisoformat(value)
    if timestamp.tzinfo is None:
        raise ValueError("test_data_time must be a date or a timezone-aware timestamp")
    return timestamp.astimezone(timezone.utc)


def result_run_directory(value: str) -> str:
    """Keep historical dates intact; use exact UTC timestamps for v12 results."""
    timestamp = result_test_time(value)
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        return f"last_test_date_{value}"
    if timestamp.microsecond:
        raise ValueError("Result directory cutoffs must have whole-second precision")
    return f"training_cutoff_time_{timestamp:%Y%m%dT%H%M%SZ}"


def run_directory_time(name: str) -> datetime | None:
    match = re.fullmatch(
        r"(?:last_train_date_[\w-]+-)?last_test_date_(\d{4}-\d{2}-\d{2})"
        r"|training_cutoff_time_(\d{8}T\d{6}Z)(?:-[\w.-]+)?",
        name,
    )
    if match is None:
        return None
    try:
        return (
            result_test_time(match.group(1))
            if match.group(1)
            else datetime.strptime(match.group(2), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        )
    except ValueError:
        return None
