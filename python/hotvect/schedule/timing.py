"""UTC command bounds and definition-owned scheduling intervals."""

from datetime import datetime, timedelta, timezone


def scheduled_cutoffs(start: datetime, through: datetime, interval: timedelta):
    """Yield configured occurrences inside inclusive bounds, which need not be aligned."""
    if start.tzinfo is None or through.tzinfo is None:
        raise ValueError("Schedule bounds must be timezone-aware")
    start, through = start.astimezone(timezone.utc), through.astimezone(timezone.utc)
    if start > through:
        raise ValueError("--from must be at or before --through")
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    cutoff = start - (start - epoch) % interval
    if cutoff < start:
        cutoff += interval
    while cutoff <= through:
        yield cutoff
        cutoff += interval
