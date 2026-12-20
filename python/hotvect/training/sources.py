"""Select definition-owned input partitions committed by marker or reported ready by a readiness provider.

A partition label starts its half-open interval [label, label + partition_duration).

An input that declares an opaque `readiness` object is checked by the scheduler's readiness provider instead of
`_SUCCESS` markers. The provider implements `ready(readiness, labels)`, returning the ready subset of the given
partition labels, and `published(readiness)`, returning every ready partition label for discovery without a bound.
"""

import json
import posixpath
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Any

from hotvect.input_revisions import Generation, InputWindow, SourcePartition, duration
from hotvect.s3_utils import require_s3_uri
from hotvect.source_uri import (
    file_path,
    reject_legacy_input_uri,
    resolved_source_uri,
    source_uri,
    validate_definition_input_uris,
)


class CommittedSourceUnavailable(RuntimeError):
    """The completed partitions do not yet cover a requested generation."""


@dataclass(frozen=True)
class InputSource:
    name: str
    data_prefix: str
    source_uri: str
    window: timedelta | None
    lag: timedelta
    partition_duration: timedelta
    partition: str | None = None
    read_by: str | None = None
    patch_window: timedelta | None = None
    held_out: bool = False
    readiness: dict[str, Any] | None = None

    def reads(self, artifact_type: str) -> bool:
        return self.read_by in (None, artifact_type)

    @property
    def date_prefix(self):
        if self.partition is None:
            return None
        prefix, separator, suffix = self.partition.partition("dt=%Y-%m-%d")
        return prefix if separator and "%" not in prefix and (not suffix or suffix.startswith("/")) else None

    def __post_init__(self):
        if not self.name or not self.data_prefix:
            raise ValueError("A scheduled input needs a dependency name and data_prefix")
        object.__setattr__(self, "source_uri", source_uri(self.source_uri))
        if self.read_by not in (None, "snapshot", "patch"):
            raise ValueError(f"Scheduled input {self.name} read_by must be snapshot or patch")
        if (self.window is None) != (self.read_by == "patch"):
            raise ValueError(f"Scheduled input {self.name} requires window exactly when snapshots read it")
        if self.patch_window is not None and not self.reads("patch"):
            raise ValueError(f"Scheduled input {self.name} is not read by patches and cannot set patch_window")
        if (
            any(value is not None and value <= timedelta(0) for value in (self.window, self.patch_window))
            or self.lag < timedelta(0)
            or self.partition_duration <= timedelta(0)
        ):
            raise ValueError("Scheduled input windows/partition_duration must be positive and lag must be non-negative")
        if not self.partition_duration.total_seconds().is_integer():
            raise ValueError("Scheduled input partition_duration must be a whole number of seconds")
        if self.source_uri.startswith("table:"):
            # A shared environment declaration may specify a physical layout for its file/S3 locations.
            object.__setattr__(self, "partition", None)
            return
        if self.partition is None:
            seconds = int(self.partition_duration.total_seconds())
            partition = (
                "dt=%Y-%m-%d"
                if seconds % 86400 == 0
                else (
                    "dt=%Y-%m-%d/hour=%H"
                    if seconds % 3600 == 0
                    else (
                        "dt=%Y-%m-%d/hour=%H/minute=%M"
                        if seconds % 60 == 0
                        else "dt=%Y-%m-%d/hour=%H/minute=%M/second=%S"
                    )
                )
            )
            object.__setattr__(self, "partition", partition)
        if self.source_uri.startswith("file:") and (
            PurePosixPath(self.partition).is_absolute() or ".." in PurePosixPath(self.partition).parts
        ):
            raise ValueError(f"File input {self.name} requires a partition path under its source root")
        try:
            datetime(2000, 1, 2, 3, 4, tzinfo=timezone.utc).strftime(self.partition)
        except ValueError as error:
            raise ValueError(f"Invalid partition format for {self.name}") from error

    def require_readiness_signal(self):
        if self.source_uri.startswith("table:") and self.readiness is None:
            raise ValueError(f"Table input {self.name} requires readiness for scheduled selection")

    def partition_at(self, label: datetime) -> SourcePartition:
        if self.source_uri.startswith("table:"):
            return SourcePartition(self.name, label, duration=self.partition_duration)
        directory = label.strftime(self.partition)
        if datetime.strptime(directory, self.partition).replace(tzinfo=timezone.utc) != label:
            raise ValueError(f"Partition format for {self.name} cannot represent its input boundaries")
        uri = (
            (file_path(self.source_uri) / directory).as_uri()
            if self.source_uri.startswith("file:")
            else self.source_uri + directory
        )
        return SourcePartition(self.name, label, uri)


def _definition_inputs(
    definition: dict[str, Any], data_environment: str
) -> tuple[dict[str, InputSource], dict[str, str]]:
    validate_definition_input_uris(definition)
    declared: dict[str, dict[str, Any]] = {}
    static_inputs = {}
    is_state = bool(definition.get("snapshot_generator_factory_classname"))
    source_data = definition.get("source_data")
    if is_state and (not isinstance(source_data, dict) or not source_data):
        raise ValueError("A scheduled state generator requires source_data")
    for name, spec in (source_data or {}).items():
        if isinstance(spec, dict) and "uri" in spec and spec.keys() <= {"uri", "data_prefix"}:
            static_inputs[name] = resolved_source_uri(spec, data_environment, name)
        elif is_state:
            declared[name] = spec
        else:
            raise ValueError(
                f"Trainable source_data.{name} accepts only uri and data_prefix; "
                "declare windowed training inputs in train_data_spec or test_data_spec"
            )
    if not is_state:
        for name, field in (("train", "train_data_spec"), ("test", "test_data_spec")):
            if field in definition:
                declared[name] = definition[field]
        if not declared and "command" in definition.get("training", {}):
            raise ValueError("A scheduled trainable algorithm requires train_data_spec or test_data_spec")

    windowed = {
        name: parse_input_source(name, spec, data_environment, held_out=not is_state and name == "test")
        for name, spec in declared.items()
    }
    return windowed, static_inputs


def definition_sources(definition: dict[str, Any], data_environment: str) -> dict[str, InputSource]:
    windowed, _ = _definition_inputs(definition, data_environment)
    return windowed


def parse_input_source(name, spec, data_environment, *, held_out=False) -> InputSource:
    if not isinstance(spec, dict):
        raise ValueError(f"Scheduled input {name} must be an object")
    reject_legacy_input_uri(spec, name)
    if "number_of_days" in spec or "lag_days" in spec:
        raise ValueError(
            f"Scheduled input {name} declares legacy number_of_days/lag_days; "
            "use lag and partition_duration, with window for snapshot inputs"
        )
    if "partition_interval" in spec:
        raise ValueError(f"Scheduled input {name} uses partition_duration, not partition_interval")
    for field in ("lag", "partition_duration"):
        if field not in spec:
            raise ValueError(f"Scheduled input {name} requires {field}")
    if "patch" in spec:
        raise ValueError(f"Scheduled input {name} must describe one dataset; remove its patch override")
    if held_out and duration(spec["lag"]) != timedelta(0):
        raise ValueError("test_data_spec.lag must be PT0S; held-out testing starts at training_cutoff_time")
    uri = resolved_source_uri(spec, data_environment, name)
    return InputSource(
        name=name,
        data_prefix=spec.get("data_prefix", name),
        source_uri=uri,
        window=duration(spec["window"]) if "window" in spec else None,
        lag=duration(spec["lag"]),
        partition_duration=duration(spec["partition_duration"]),
        partition=spec.get("partition"),
        read_by=spec.get("read_by"),
        patch_window=duration(spec["patch_window"]) if "patch_window" in spec else None,
        held_out=held_out,
        readiness=spec.get("readiness"),
    )


def _discovery_source(definition: dict[str, Any], data_environment: str, artifact_type: str) -> InputSource:
    for source in definition_sources(definition, data_environment).values():
        if source.reads(artifact_type):
            return source
    raise ValueError(f"parameter_updates requires a source_data input read by {artifact_type}es")


def _update_intervals(definition: dict[str, Any]) -> dict[str, timedelta]:
    updates = definition["parameter_updates"]
    intervals = {"snapshot_interval": duration(updates["snapshot_interval"])}
    if "patch_interval" in updates:
        intervals["patch_interval"] = duration(updates["patch_interval"])
    for name, interval in intervals.items():
        seconds = interval.total_seconds()
        if seconds <= 0 or not seconds.is_integer():
            raise ValueError(f"parameter_updates.{name} must be a positive whole number of seconds")
    if "patch_interval" in intervals and intervals["snapshot_interval"] % intervals["patch_interval"]:
        raise ValueError("parameter_updates.snapshot_interval must be an exact multiple of patch_interval")
    return intervals


def aligned_target(now: datetime, interval: timedelta) -> datetime:
    if now.tzinfo is None:
        raise ValueError("Scheduling time must be timezone-aware")
    now = now.astimezone(timezone.utc)
    seconds = interval.total_seconds()
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    return epoch + timedelta(seconds=((now - epoch).total_seconds() // seconds) * seconds)


def snapshot_target(definition: dict[str, Any], cutoff: datetime) -> datetime:
    """Select the newest due snapshot at or before a dependent's cutoff."""
    return aligned_target(cutoff, _update_intervals(definition)["snapshot_interval"])


def select_source_window(source: InputSource, boundary: datetime, *, start: datetime | None = None) -> InputWindow:
    """Freeze half-open training/state/replay inputs; held-out model tests extend forward."""
    if boundary.tzinfo is None:
        raise ValueError("Input window boundary must be timezone-aware")
    boundary = boundary.astimezone(timezone.utc)
    end = boundary + source.window if source.held_out else boundary - source.lag
    if start is None:
        if source.window is None:
            raise ValueError(f"Input window for {source.name} requires an explicit start")
        start = boundary if source.held_out else end - source.window
    else:
        if start.tzinfo is None:
            raise ValueError("Input window start must be timezone-aware")
        start = start.astimezone(timezone.utc)
    steps = (end - start) / source.partition_duration
    if not steps.is_integer() or steps <= 0:
        raise ValueError(f"Input window for {source.name} is not divisible by its partition_duration")
    epoch = datetime(1970, 1, 1, tzinfo=timezone.utc)
    if (start - epoch) % source.partition_duration:
        raise ValueError(f"Input boundaries for {source.name} are off its partition_duration grid")
    partitions = tuple(source.partition_at(start + step * source.partition_duration) for step in range(int(steps)))
    return InputWindow(start, end, partitions, source.name, source.source_uri)


def input_channel_uri(partition_uris: Iterable[str]) -> str:
    """Mount the narrowest shared S3 prefix containing the selected partitions."""
    locations = [require_s3_uri(uri) for uri in partition_uris]
    if not locations or len({bucket for bucket, _ in locations}) != 1:
        raise ValueError("One committed source requires partitions from one bucket")
    prefix = posixpath.commonpath([key for _, key in locations]).rstrip("/")
    if not prefix:
        raise ValueError("Committed source requires a shared non-root prefix")
    return f"s3://{locations[0][0]}/{prefix}/"


class CommittedInputs:
    """List completed partitions directly from roots resolved from each definition."""

    def __init__(self, s3, *, data_environment, readiness=None):
        self.s3 = s3
        self.data_environment = data_environment
        self._listings: dict[tuple[str, str], tuple[str, ...]] = {}
        self._day_listings: dict[tuple[str, str, str, bool], frozenset[date]] = {}
        self.readiness = readiness
        self._ready: dict[tuple[str, datetime], bool] = {}
        self._published: dict[str, set[datetime]] = {}

    def _keys(self, source_uri: str, prefix: str):
        bucket, root = require_s3_uri(source_uri)
        key = root.rstrip("/") + "/" + prefix
        cache_key = (source_uri, prefix)
        if cache_key not in self._listings:
            keys = []
            for page in self.s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=key):
                keys.extend(item["Key"] for item in page.get("Contents", []))
            self._listings[cache_key] = tuple(keys)
        return self._listings[cache_key]

    @staticmethod
    def _parse_partition(relative: str, partition: str) -> tuple[datetime, str]:
        directory = relative.rsplit("/", 1)[0]
        label = datetime.strptime(directory, partition).replace(tzinfo=timezone.utc)
        if label.strftime(partition) != directory:
            raise ValueError(f"Noncanonical completed partition: {directory}")
        return label, directory

    def _readiness_key(self, source):
        if self.readiness is None:
            raise ValueError(f"Input {source.name} declares readiness but no input_readiness provider is configured")
        return json.dumps(source.readiness, sort_keys=True)

    def _ready_labels(self, source, labels) -> set[datetime]:
        """Ask the provider only about labels this tick has not seen."""
        key = self._readiness_key(source)
        labels = list(labels)
        unknown = [label for label in labels if (key, label) not in self._ready]
        if unknown:
            ready = self.readiness.ready(source.readiness, unknown)
            self._ready.update(((key, label), label in ready) for label in unknown)
        return {label for label in labels if self._ready[key, label]}

    def partitions(self, source: InputSource, *, start: datetime, end: datetime) -> tuple[SourcePartition, ...]:
        source.require_readiness_signal()
        if start.tzinfo is None or end.tzinfo is None or start >= end:
            raise ValueError("Partition selection requires an aware, nonempty range")
        if source.readiness is not None:
            # select_source_window also checks that the interval and paths represent whole, aligned partitions.
            boundary = end - source.window if source.held_out else end + source.lag
            window = select_source_window(source, boundary, start=start)
            ready = self._ready_labels(source, (p.label for p in window.partitions))
            for partition in window.partitions:
                if partition.label not in ready:
                    raise CommittedSourceUnavailable(
                        f"Input {source.name} is not ready for partition {partition.label.isoformat()}"
                    )
            return window.partitions
        if source.source_uri.startswith("file:"):
            boundary = end - source.window if source.held_out else end + source.lag
            selected = select_source_window(source, boundary, start=start).partitions
            for part in selected:
                if not (file_path(part.data_uri) / "_SUCCESS").is_file():
                    raise CommittedSourceUnavailable(
                        f"Missing completed partition for {source.name}: {part.label.isoformat()}"
                    )
            return selected
        bucket, root = require_s3_uri(source.source_uri)
        keys = set()
        if source.date_prefix is not None:
            day = start.astimezone(timezone.utc).date()
            final = (end - timedelta(microseconds=1)).astimezone(timezone.utc).date()
            while day <= final:
                prefix = f"{source.date_prefix}dt={day.isoformat()}/"
                keys.update(self._keys(source.source_uri, prefix))
                day += timedelta(days=1)
        else:
            keys.update(self._keys(source.source_uri, source.partition.split("%", 1)[0]))

        selected = {}
        for key in keys:
            if not key.endswith("/_SUCCESS") or not key.startswith(root):
                continue
            label, directory = self._parse_partition(key[len(root) :], source.partition)
            if start <= label < end:
                selected[label] = SourcePartition(
                    source=source.name,
                    label=label,
                    data_uri=f"s3://{bucket}/{root}{directory}/",
                )

        steps = (end - start) / source.partition_duration
        if not steps.is_integer():
            raise ValueError(f"Input window for {source.name} is not divisible by its partition_duration")
        expected = tuple(start + source.partition_duration * step for step in range(int(steps)))
        unexpected = set(selected) - set(expected)
        if unexpected:
            label = min(unexpected)
            raise ValueError(
                f"Completed partition for {source.name} is off its partition_duration: {label.isoformat()}"
            )
        missing = tuple(label for label in expected if label not in selected)
        if missing:
            raise CommittedSourceUnavailable(f"Missing completed partition for {source.name}: {missing[0].isoformat()}")
        return tuple(selected[label] for label in expected)

    def selection(
        self,
        definition: dict[str, Any],
        boundary: datetime,
        *,
        artifact_type: str = "snapshot",
        base_training_cutoff_time: datetime | None = None,
    ) -> Generation:
        """Calculate required partition identities without asserting that their data is available."""
        intervals = _update_intervals(definition) if "parameter_updates" in definition else {}
        if "patch_interval" in intervals and aligned_target(boundary, intervals["patch_interval"]) != boundary:
            raise ValueError("Snapshot and patch targets must align with parameter_updates.patch_interval")
        if artifact_type == "patch":
            if base_training_cutoff_time is None:
                raise ValueError("A patch generation requires base_training_cutoff_time")
            if "patch_interval" not in intervals:
                raise ValueError("A patch generation requires parameter_updates.patch_interval")
            interval = intervals["patch_interval"]
            if boundary - base_training_cutoff_time != interval:
                raise ValueError("A patch must cover exactly one parameter_updates.patch_interval")
        sources, static_inputs = _definition_inputs(definition, self.data_environment)
        windows = {}
        for name, source in sources.items():
            end = boundary - source.lag
            if not source.reads(artifact_type):
                windows[name] = InputWindow(end, end, (), name, source.source_uri)
                continue
            if artifact_type == "snapshot":
                span = source.window
            else:
                span = source.patch_window or intervals["patch_interval"]
                if span < intervals["patch_interval"]:
                    raise ValueError(f"Scheduled input {name} patch_window is shorter than patch_interval")
            windows[name] = select_source_window(
                source, boundary, start=end - span if artifact_type == "patch" else None
            )
        return Generation(boundary, artifact_type, windows, base_training_cutoff_time, static_inputs=static_inputs)

    def generation(self, definition, boundary, *, artifact_type="snapshot", base_training_cutoff_time=None):
        """Return a selection only after every required partition is committed."""
        return self.validate_generation(
            definition,
            self.selection(
                definition, boundary, artifact_type=artifact_type, base_training_cutoff_time=base_training_cutoff_time
            ),
        )

    def validate_generation(self, definition, generation):
        sources, static_inputs = _definition_inputs(definition, self.data_environment)
        if generation.static_inputs != static_inputs:
            raise ValueError("Frozen generation differs from the declared static inputs")
        for name, source in sources.items():
            window = generation.inputs[name]
            if not source.reads(generation.artifact_type):
                continue
            observed = self.partitions(source, start=window.start, end=window.end)
            if source.source_uri != window.source_uri or observed != window.partitions:
                raise ValueError("Frozen generation differs from committed partitions")
        return generation

    def _partition_directories(self, source, prefix):
        """Enumerate historical directory labels without listing their payloads."""
        bucket, root = require_s3_uri(source.source_uri)
        depth = source.partition.count("/") + 1
        prefixes = [prefix]
        while prefixes:
            directory = prefixes.pop()
            if directory.count("/") == depth:
                try:
                    label = datetime.strptime(directory.rstrip("/"), source.partition).replace(tzinfo=timezone.utc)
                except ValueError:
                    continue
                if label.strftime(source.partition) + "/" == directory:
                    yield label
                continue
            for page in self.s3.get_paginator("list_objects_v2").paginate(
                Bucket=bucket, Prefix=root + directory, Delimiter="/"
            ):
                prefixes.extend(item["Prefix"][len(root) :] for item in page.get("CommonPrefixes", []))

    def _published_labels(self, source, last_label, first_label, *, step=None):
        if first_label is not None:
            label = aligned_target(last_label, source.partition_duration)
            while label >= first_label:
                batch = []
                while label >= first_label and len(batch) < 100:
                    batch.append(label)
                    label -= step or source.partition_duration
                ready = self._ready_labels(source, batch)
                yield from (item for item in batch if item in ready)
            return
        key = self._readiness_key(source)
        if key not in self._published:
            self._published[key] = self.readiness.published(source.readiness)
        yield from sorted((label for label in self._published[key] if label <= last_label), reverse=True)

    def _available_days(self, source: InputSource) -> frozenset[date] | None:
        if not source.source_uri.startswith("s3:") or source.date_prefix is None:
            return None
        cache_key = (source.source_uri, source.date_prefix, source.partition, source.readiness is not None)
        if cache_key not in self._day_listings:
            bucket, root = require_s3_uri(source.source_uri)
            date_root = root + source.date_prefix
            days = set()
            for page in self.s3.get_paginator("list_objects_v2").paginate(
                Bucket=bucket, Prefix=date_root, Delimiter="/"
            ):
                for item in page.get("CommonPrefixes", []):
                    directory = item["Prefix"][len(date_root) :].rstrip("/")
                    try:
                        day = datetime.strptime(directory, "dt=%Y-%m-%d").replace(tzinfo=timezone.utc).date()
                    except ValueError:
                        day = None
                    if day is None or f"dt={day.isoformat()}" != directory:
                        if source.readiness is not None:
                            continue
                        for key in self._keys(source.source_uri, source.date_prefix + directory + "/"):
                            if key.endswith("/_SUCCESS"):
                                self._parse_partition(key[len(root) :], source.partition)
                        continue
                    days.add(day)
            self._day_listings[cache_key] = frozenset(days)
        return self._day_listings[cache_key]

    def _completed_labels(self, source, until, *, first_label=None, earliest_day: date | None = None):
        """Start labels of completed partitions whose interval closes by `until`, newest first.

        List day directories without listing historical payload files."""
        source.require_readiness_signal()
        last_label = until - source.partition_duration
        if not source.source_uri.startswith("s3:"):
            if source.readiness is not None:
                yield from self._published_labels(source, last_label, first_label)
            else:
                root = file_path(source.source_uri)
                labels = []
                for marker in root.rglob("_SUCCESS"):
                    if marker.is_file():
                        label, _ = self._parse_partition(marker.relative_to(root).as_posix(), source.partition)
                        if label <= last_label:
                            labels.append(label)
                yield from sorted(labels, reverse=True)
            return
        _, root = require_s3_uri(source.source_uri)
        days = self._available_days(source)
        if days is not None:
            min_day = earliest_day
            if first_label is not None:
                first_day = first_label.astimezone(timezone.utc).date()
                min_day = first_day if min_day is None else max(min_day, first_day)
            prefixes = [
                f"{source.date_prefix}dt={day.isoformat()}/"
                for day in sorted(days, reverse=True)
                if day <= last_label.date() and (min_day is None or day >= min_day)
            ]
        else:
            prefixes = [source.partition.split("%", 1)[0]]
        for prefix in prefixes:
            if source.readiness is not None:
                labels = (label for label in self._partition_directories(source, prefix) if label <= last_label)
                yield from sorted(self._ready_labels(source, labels), reverse=True)
                continue
            labels = []
            for key in self._keys(source.source_uri, prefix):
                if key.endswith("/_SUCCESS"):
                    label, _ = self._parse_partition(key[len(root) :], source.partition)
                    if label <= last_label:
                        labels.append(label)
            yield from sorted(labels, reverse=True)

    def _validate_parameter_updates(self, definition: dict[str, Any]) -> timedelta:
        updates = definition["parameter_updates"]
        supported = {"snapshot_interval", "patch_interval", "assumed_delay"}
        if "snapshot_interval" not in updates or set(updates) - supported:
            raise ValueError("parameter_updates requires snapshot_interval and supports patch_interval, assumed_delay")
        if "patch_interval" in updates and definition_sources(definition, self.data_environment):
            _discovery_source(definition, self.data_environment, "patch")
        elif any(
            not source.reads("snapshot") for source in definition_sources(definition, self.data_environment).values()
        ):
            raise ValueError("source_data read_by requires parameter_updates.patch_interval")
        if "assumed_delay" in updates:
            if "patch_interval" not in updates:
                raise ValueError("parameter_updates.assumed_delay requires patch_interval")
            if duration(updates["assumed_delay"]) < timedelta(0):
                raise ValueError("parameter_updates.assumed_delay must not be negative")
        return duration(updates["snapshot_interval"])

    def _historical_opportunities(self, definition, *, until, cadence, seen, target=None, published=None):
        sources = {
            name: src
            for name, src in definition_sources(definition, self.data_environment).items()
            if src.reads("snapshot")
        }
        if not sources:
            return
        available_days = {name: self._available_days(src) for name, src in sources.items()}
        if any(days is not None and not days for days in available_days.values()):
            return
        earliest_cutoff = None
        for name, src in sources.items():
            days = available_days[name]
            if days is None:
                continue
            earliest_day = min(days)
            earliest_start = datetime(earliest_day.year, earliest_day.month, earliest_day.day, tzinfo=timezone.utc)
            cutoff_floor = earliest_start if src.held_out else earliest_start + src.lag + src.window
            if earliest_cutoff is None or cutoff_floor > earliest_cutoff:
                earliest_cutoff = cutoff_floor
        source = _discovery_source(definition, self.data_environment, "snapshot")
        if published is not None:
            # Probe the last required publication of each newer snapshot in batches. Only a ready anchor
            # can lead to a complete generation; generation() then verifies its entire window and all inputs.
            offset = (source.window if source.held_out else -source.lag) - source.partition_duration
            first = aligned_target(published, cadence) + cadence
            labels = self._published_labels(source, target - cadence + offset, first + offset, step=cadence)
        else:
            earliest_driver_day = None
            if earliest_cutoff is not None and available_days[source.name] is not None:
                min_label = (
                    earliest_cutoff + source.window - source.partition_duration
                    if source.held_out
                    else earliest_cutoff - source.lag - source.partition_duration
                )
                earliest_driver_day = min_label.astimezone(timezone.utc).date()
            labels = self._completed_labels(
                source,
                until=until if source.held_out else until - source.lag,
                earliest_day=earliest_driver_day,
            )
        for label in labels:
            end = label + source.partition_duration
            candidate = aligned_target(end - source.window if source.held_out else end + source.lag, cadence)
            if candidate in seen:
                continue
            seen.add(candidate)
            if earliest_cutoff is not None and candidate < earliest_cutoff:
                break
            selection = self.selection(definition, candidate)
            if not _required_days_present(available_days, selection):
                continue
            try:
                yield self.validate_generation(definition, selection)
            except CommittedSourceUnavailable:
                continue

    def iter_opportunities(self, definition, *, until):
        """Yield the current target followed by committed historical generations, newest first."""
        if "parameter_updates" not in definition:
            return
        cadence = self._validate_parameter_updates(definition)
        target = snapshot_target(definition, until)
        yield self.selection(definition, target)
        yield from self._historical_opportunities(definition, until=until, cadence=cadence, seen={target})

    def opportunities(self, definition, *, until, latest_only=False, published_snapshot=None):
        if "parameter_updates" not in definition:
            return []
        cadence = self._validate_parameter_updates(definition)
        target = snapshot_target(definition, until)
        current = self.selection(definition, target)
        if latest_only:
            try:
                return [self.validate_generation(definition, current)]
            except CommittedSourceUnavailable:
                pass
            source = _discovery_source(definition, self.data_environment, "snapshot")
            published = (
                published_snapshot()
                if source.source_uri.startswith("table:") and published_snapshot is not None
                else None
            )
            for generation in self._historical_opportunities(
                definition, until=until, cadence=cadence, seen={target}, target=target, published=published
            ):
                return [generation]
            if published is not None:
                return [self.selection(definition, published)]
            return [current]
        generations = [
            current,
            *self._historical_opportunities(definition, until=until, cadence=cadence, seen={target}),
        ]
        return sorted(generations, key=lambda generation: generation.training_cutoff_time)

    def patch_opportunities(self, definition, *, until, after=None):
        """Discover every complete patch interval independently of parameter history."""
        if "patch_interval" not in definition.get("parameter_updates", {}):
            return []
        interval = _update_intervals(definition)["patch_interval"]
        if not definition_sources(definition, self.data_environment):
            # Unpartitioned tables are reduced as of the cutoff by the generator, which
            # owns source-progress checks. No external publication inventory exists.
            first = aligned_target(after, interval) if after is not None else snapshot_target(definition, until)
            target = first + interval
            generations = []
            while target <= until:
                generations.append(
                    self.generation(
                        definition, target, artifact_type="patch", base_training_cutoff_time=target - interval
                    )
                )
                target += interval
            return generations
        source = _discovery_source(definition, self.data_environment, "patch")
        generations = []
        seen = set()
        first_label = (
            aligned_target(after, interval) + interval - source.lag - source.partition_duration
            if after is not None
            else None
        )
        for label in self._completed_labels(source, until=until - source.lag, first_label=first_label):
            target = aligned_target(label + source.partition_duration + source.lag, interval)
            if after is not None and target <= after:
                break
            if target in seen:
                continue
            seen.add(target)
            try:
                generations.append(
                    self.generation(
                        definition, target, artifact_type="patch", base_training_cutoff_time=target - interval
                    )
                )
            except CommittedSourceUnavailable:
                continue
        return sorted(generations, key=lambda generation: generation.training_cutoff_time)


def _required_days_present(available_days: dict[str, frozenset[date] | None], selection: Generation) -> bool:
    for name, window in selection.inputs.items():
        days = available_days.get(name)
        if days is None or window.start >= window.end:
            continue
        day = window.start.astimezone(timezone.utc).date()
        final = (window.end - timedelta(microseconds=1)).astimezone(timezone.utc).date()
        while day <= final:
            if day not in days:
                return False
            day += timedelta(days=1)
    return True
