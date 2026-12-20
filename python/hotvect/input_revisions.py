"""Logical parameter generations built from committed, whole input partitions."""

import re
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone

from hotvect.source_uri import source_uri


def instant(value: str) -> datetime:
    result = datetime.fromisoformat(value)
    if result.tzinfo is None:
        raise ValueError("Input boundaries must be timezone-aware")
    return result.astimezone(timezone.utc)


def parse_time(value: str) -> datetime:
    """A date denotes midnight UTC; timestamps must include their timezone."""
    if len(value) == 10:
        return datetime.combine(date.fromisoformat(value), time(), timezone.utc)
    return instant(value)


def duration(value: str) -> timedelta:
    """Fixed ISO-8601 durations; calendar months and years are intentionally unsupported."""
    match = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?)?", value)
    if match is None or value.endswith("T") or not any(part is not None for part in match.groups()):
        raise ValueError(f"Expected a fixed ISO-8601 duration: {value}")
    days, hours, minutes, seconds = (float(part or 0) for part in match.groups())
    return timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)


def _provenance_uri(uri: str) -> str:
    # Older parameter ZIPs recorded physical locators, including /Volumes paths and uc:// references.
    # Preserve that evidence. The planner and the worker validate locations before any data access.
    if uri.startswith(("file:", "table:")):
        return source_uri(uri)
    return uri.rstrip("/") + "/"


@dataclass(frozen=True)
class SourcePartition:
    source: str
    label: datetime
    data_uri: str | None = None
    duration: timedelta | None = None

    def __post_init__(self):
        object.__setattr__(self, "label", instant(self.label.isoformat()))
        if self.data_uri is not None:
            if self.data_uri.startswith("table:"):
                raise ValueError("A table partition has no physical data_uri")
            object.__setattr__(self, "data_uri", _provenance_uri(self.data_uri))
        elif self.duration is None:
            raise ValueError("A table partition requires a duration")
        if self.duration is not None and (
            self.duration <= timedelta(0) or not self.duration.total_seconds().is_integer()
        ):
            raise ValueError("A partition duration must be a positive whole number of seconds")

    def to_dict(self):
        row = {"source": self.source, "label": self.label.isoformat()}
        if self.data_uri is not None:
            row["data_uri"] = self.data_uri
        if self.duration is not None:
            row["duration"] = f"PT{int(self.duration.total_seconds())}S"
        return row

    @classmethod
    def from_dict(cls, value):
        return cls(
            source=value["source"],
            label=instant(value["label"]),
            data_uri=value.get("data_uri"),
            duration=duration(value["duration"]) if "duration" in value else None,
        )


@dataclass(frozen=True)
class InputWindow:
    start: datetime
    end: datetime
    partitions: tuple[SourcePartition, ...]
    source: str
    source_uri: str

    def __post_init__(self):
        object.__setattr__(self, "start", self.start.astimezone(timezone.utc))
        object.__setattr__(self, "end", self.end.astimezone(timezone.utc))
        object.__setattr__(self, "source_uri", _provenance_uri(self.source_uri))
        if any((part.data_uri is None) != self.source_uri.startswith("table:") for part in self.partitions):
            raise ValueError("Table inputs use logical partitions; file and S3 inputs require partition data_uri")
        object.__setattr__(self, "partitions", tuple(sorted(self.partitions, key=lambda item: item.label)))

    def to_dict(self):
        return {
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "partitions": [item.to_dict() for item in self.partitions],
            "source": self.source,
            "source_uri": self.source_uri,
        }

    @classmethod
    def from_dict(cls, value):
        return cls(
            start=instant(value["start"]),
            end=instant(value["end"]),
            partitions=tuple(SourcePartition.from_dict(item) for item in value["partitions"]),
            source=value["source"],
            source_uri=value["source_uri"],
        )


@dataclass(frozen=True)
class Generation:
    training_cutoff_time: datetime
    artifact_type: str
    inputs: dict[str, InputWindow]
    base_training_cutoff_time: datetime | None = None
    static_inputs: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "training_cutoff_time", instant(self.training_cutoff_time.isoformat()))
        if self.inputs.keys() & self.static_inputs.keys():
            raise ValueError("A generation input cannot be both static and windowed")
        object.__setattr__(self, "static_inputs", {name: source_uri(uri) for name, uri in self.static_inputs.items()})
        if self.artifact_type not in {"snapshot", "patch"}:
            raise ValueError("Generation artifact_type must be snapshot or patch")
        base = self.base_training_cutoff_time
        if self.artifact_type == "snapshot" and base is not None:
            raise ValueError("A snapshot generation has no base")
        if self.artifact_type == "patch":
            if base is None or base.tzinfo is None:
                raise ValueError("A patch generation requires an aware logical base")
            base = base.astimezone(timezone.utc)
            if base >= self.training_cutoff_time:
                raise ValueError("A patch base must precede its target")
            object.__setattr__(self, "base_training_cutoff_time", base)

    @property
    def identity(self):
        """Reuse identity; input selection is descriptive provenance."""
        return (self.artifact_type, self.training_cutoff_time, self.base_training_cutoff_time)

    def to_dict(self):
        row = {
            "artifact_type": self.artifact_type,
            "training_cutoff_time": self.training_cutoff_time.isoformat(),
            "base_training_cutoff_time": (
                self.base_training_cutoff_time.isoformat() if self.base_training_cutoff_time is not None else None
            ),
            "inputs": {name: value.to_dict() for name, value in sorted(self.inputs.items())},
        }
        if self.static_inputs:
            row["static_inputs"] = dict(sorted(self.static_inputs.items()))
        return row

    @classmethod
    def from_dict(cls, value):
        return cls(
            training_cutoff_time=instant(value["training_cutoff_time"]),
            artifact_type=value["artifact_type"],
            inputs={name: InputWindow.from_dict(window) for name, window in value["inputs"].items()},
            static_inputs=value.get("static_inputs", {}),
            base_training_cutoff_time=(
                instant(value["base_training_cutoff_time"])
                if value.get("base_training_cutoff_time") is not None
                else None
            ),
        )

    def require_complete(self):
        # A zero-length window is a declared source that this artifact type does not read.
        if any(window.start < window.end and not window.partitions for window in self.inputs.values()):
            raise ValueError("Generation has no completed partitions for a declared input")
        if not self.static_inputs and not any(window.partitions for window in self.inputs.values()):
            raise ValueError("Generation has no completed partitions for a declared input")
