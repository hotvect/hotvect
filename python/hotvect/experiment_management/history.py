"""Export reusable EMS history without reading requests or constructing algorithm instances."""

import json
import zipfile
from bisect import bisect_right
from contextlib import contextmanager
from datetime import datetime, timezone
from itertools import groupby
from pathlib import Path
from urllib.parse import unquote, urlparse

from hotvect.algorithm_definition_overrides import apply_algorithm_definition_override
from hotvect.input_revisions import duration, instant
from hotvect.parameter_store import S3RangeReader, inspect_archive


def _time(row, field="created_at"):
    value = row[field]
    return value if isinstance(value, datetime) else instant(value)


def _active(row, at):
    return _time(row) <= at and (row.get("terminated_at") is None or at < _time(row, "terminated_at"))


def _latest_by(rows, key, at):
    """Map each key to its latest row registered at or before ``at``."""
    latest = {}
    for row in rows:
        if _time(row) <= at:
            latest[row[key]] = row
    return latest


def _serving_variants(history, at):
    """Return active variants with their current algorithm change.

    EMS registers a variant before its first algorithm change, so a variant serves only once that change exists.
    """
    changes = _latest_by(history["algorithm_changes"], "variant_id", at)
    return [
        (row, changes[row["variant_id"]])
        for row in history["variants"]
        if _active(row, at) and row["variant_id"] in changes
    ]


def _latest(rows, at):
    """Look up a time in the prepared effective-parameter transitions."""
    index = bisect_right(rows, at, key=_time)
    if index == 0:
        raise ValueError(f"No parameter registered by {at.isoformat()}")
    return rows[index - 1]


def _effective_parameters(rows):
    """Reduce EMS's registration-ordered rows to changes of the logical latest parameter."""

    def rank(row):
        return _time(row, "training_cutoff_time"), row["algorithm_parameter_id"].encode()

    effective = []
    for _, simultaneous in groupby(rows, key=_time):
        winner = max(simultaneous, key=rank)
        if not effective or rank(winner) > rank(effective[-1]):
            effective.append(winner)
    return effective


def _revision(row):
    return {
        key: row[key]
        for key in (
            "algorithm_parameter_id",
            "training_cutoff_time",
            "artifact_type",
            "base_training_cutoff_time",
            "absolute_s3_path",
        )
    }


class HistoryExporter:
    def __init__(self, client, s3, start, through):
        self.client, self.s3 = client, s3
        self.start, self.through = start, through
        self.slots, self.algorithms, self.parameters, self.histories = {}, {}, {}, {}
        self.definitions, self.packages = {}, {}

    @contextmanager
    def archive(self, uri):
        source = (
            Path(unquote(urlparse(uri).path)).open("rb") if uri.startswith("file:") else S3RangeReader(self.s3, uri)
        )
        with source, zipfile.ZipFile(source) as archive:
            yield archive

    def definition(self, code, name=None):
        key = (code["absolute_s3_jar_path"], name or code["algorithm_name"])
        if key not in self.definitions:
            with self.archive(key[0]) as archive:
                self.definitions[key] = json.loads(archive.read(key[1] + "-algorithm-definition.json"))
        return self.definitions[key]

    def package(self, uri):
        if uri not in self.packages:
            with self.archive(uri) as archive:
                self.packages[uri] = inspect_archive(archive, uri=uri).metadata
        return self.packages[uri]

    def slot(self, name):
        if name in self.slots:
            return
        history = self.client.get_slot_history(name, start=self.start, through=self.through).model_dump(mode="json")
        self.slots[name] = history
        for code in history["algorithms"]:
            identity = code["algorithm_name"], code["algorithm_version"]
            self.algorithms[identity] = code
            self.parameters[identity] = _effective_parameters(
                row for row in history["parameters"] if (row["algorithm_name"], row["algorithm_version"]) == identity
            )
        for code in history["algorithms"]:
            self.discover_algorithm(code)

    def shared(self, name, version):
        identity = name, version
        if identity in self.algorithms:
            return
        code = self.client.get_algorithm(name, version).model_dump(mode="json")
        self.algorithms[identity] = code
        definition = self.definition(code)
        updates = definition.get("parameter_updates", {})
        if "patch_interval" in updates:
            delay = duration(updates.get("assumed_delay", "PT5M"))
            lower = self.start - delay
            first = self.client.get_latest_snapshot(name, version, through=lower)
            revisions = self.client.get_parameter_revisions(
                name, version, start=first.training_cutoff_time if first else lower, through=self.through
            )
            if first is None:
                snapshots = [row for row in revisions if row.artifact_type == "snapshot"]
                if not snapshots:
                    raise ValueError(f"No bootstrap snapshot for {name}@{version} through {self.through.isoformat()}")
                first = min(snapshots, key=lambda row: (row.training_cutoff_time, row.algorithm_parameter_id.encode()))
                revisions = [
                    row
                    for row in revisions
                    if row.training_cutoff_time >= first.training_cutoff_time
                    and row.algorithm_parameter_id != first.algorithm_parameter_id
                ]
            rows = [first.model_dump(mode="json"), *(row.model_dump(mode="json") for row in revisions)]
            self.histories[identity] = [_revision(row) for row in rows]
            self.parameters[identity] = rows
            self.discover(definition, {}, code)
        else:
            self.parameters[identity] = _effective_parameters(
                row.model_dump(mode="json")
                for row in self.client.get_parameter_history(name, version, start=self.start, through=self.through)
            )
            self.discover_algorithm(code)

    def discover_algorithm(self, code):
        identity = code["algorithm_name"], code["algorithm_version"]
        if code["parameter_mode"] == "NONE":
            self.discover(self.definition(code), {}, code)
        else:
            for row in self.parameters[identity]:
                package = self.package(row["absolute_s3_path"])
                self.discover(package[identity[0]]["algorithm_definition"], package, code)

    def discover(self, definition, package, code, override=None, *, validate_overrides=False):
        if validate_overrides:
            # Archived definitions may predate v12 input validation; validate overrides only for new candidates.
            definition = apply_algorithm_definition_override(definition, override, offline=True)
        for reference, spec in self.dependencies(definition).items():
            scope = spec.get("scope", "private")
            if scope == "slot":
                self.slot(reference)
            elif scope == "shared":
                name, version = reference.rsplit("@", 1)
                self.shared(name, version)
            else:
                self.discover(
                    self.private_definition(reference, package, code),
                    package,
                    code,
                    spec,
                    validate_overrides=validate_overrides,
                )

    def private_definition(self, reference, package, code):
        name = reference.split("@", 1)[0]
        return package[name]["algorithm_definition"] if name in package else self.definition(code, name)

    @staticmethod
    def dependencies(definition):
        value = definition.get("dependencies", {})
        return {name: {} for name in value} if isinstance(value, list) else value

    def binding(self, identity, at):
        code = self.algorithms[identity]
        row = (
            None
            if code["parameter_mode"] == "NONE"
            else (self.histories[identity][0] if identity in self.histories else _latest(self.parameters[identity], at))
        )
        return {
            "algorithmName": identity[0],
            "algorithmVersion": identity[1],
            "latestAlgorithmParameter": row["algorithm_parameter_id"] if row else None,
            "absoluteS3AlgorithmJarPath": code["absolute_s3_jar_path"],
            "absoluteS3AlgorithmParameterPath": row["absolute_s3_path"] if row else None,
        }

    def document(self, root, at, candidates):
        slots, algorithms, revisions = {}, {}, {}

        def walk(identity, binding):
            code = self.algorithms[identity]
            if identity in self.histories or code["parameter_mode"] == "NONE":
                definition, package = self.definition(code), {}
            else:
                package = self.package(binding["absoluteS3AlgorithmParameterPath"])
                definition = package[identity[0]]["algorithm_definition"]
            dependencies(definition, package, code)

        def dependencies(definition, package, code, override=None, *, validate_overrides=False):
            if validate_overrides:
                definition = apply_algorithm_definition_override(definition, override, offline=True)
            for reference, spec in self.dependencies(definition).items():
                scope = spec.get("scope", "private")
                if scope == "slot":
                    slot(reference)
                elif scope == "shared":
                    identity = tuple(reference.rsplit("@", 1))
                    if reference not in algorithms:
                        binding = self.binding(identity, at)
                        algorithms[reference] = binding
                        if identity in self.histories:
                            revisions[reference] = self.histories[identity]
                        walk(identity, binding)
                else:
                    dependencies(
                        self.private_definition(reference, package, code),
                        package,
                        code,
                        spec,
                        validate_overrides=validate_overrides,
                    )

        def variant(row, change):
            identity = change["algorithm_name"], change["algorithm_version"]
            binding = self.binding(identity, at)
            walk(identity, binding)
            return {
                "variant_id": row["variant_id"],
                "created_at": row["created_at"],
                "is_default": row["is_default"],
                "is_control": row["is_control"],
                "shard_allocation_ratio": row["shard_allocation_ratio"],
                "algorithm": {
                    "algorithm_name": binding["algorithmName"],
                    "algorithm_version": binding["algorithmVersion"],
                    "latest_algorithm_parameter": binding["latestAlgorithmParameter"],
                    "absolute_s3_algorithm_jar_path": binding["absoluteS3AlgorithmJarPath"],
                    "absolute_s3_algorithm_parameter_path": binding["absoluteS3AlgorithmParameterPath"],
                },
            }

        def slot(name):
            if name in slots:
                return
            history = self.slots[name]
            active = _serving_variants(history, at)
            defaults = [pair for pair in active if pair[0]["is_default"]]
            if not defaults:
                raise ValueError(f"No default variant for {name} at {at.isoformat()}")
            salts = [row for row in history["salts"] if _active(row, at)]
            state = {
                "slot_salt": max(salts, key=_time)["salt"],
                "total_number_of_shards": history["total_number_of_shards"],
                "experiments": [],
                "user_forced_assignments": [],
            }
            slots[name] = state
            state["default_variant"] = variant(*max(defaults, key=lambda pair: _time(pair[0])))
            shard_changes = _latest_by(history["shard_changes"], "shard_id", at)
            # EMS registers an experiment before its first ramp-up; it takes effect with that ramp-up.
            ramps = _latest_by(history["ramp_ups"], "experiment_id", at)
            for experiment in history["experiments"]:
                eid = experiment["experiment_id"]
                if not _active(experiment, at) or eid not in ramps:
                    continue
                state["experiments"].append(
                    {
                        "experiment_id": eid,
                        "experiment_name": experiment["experiment_name"],
                        "created_at": experiment["created_at"],
                        "ramp_up_percentage": ramps[eid]["ramp_up_percentage"],
                        "variants": [variant(row, change) for row, change in active if row["experiment_id"] == eid],
                        "shards": [
                            {"shard_id": row["shard_id"], "created_at": row["created_at"]}
                            for row in shard_changes.values()
                            if row["experiment_id"] == eid
                        ],
                    }
                )

        slot(root)
        for code, definition in candidates:
            dependencies(definition, {}, code, validate_overrides=True)
        return {"slots": slots, "algorithms": algorithms, "parameter_revisions": revisions}

    def export(self, root, candidates=()):
        self.slot(root)
        for code, definition in candidates:
            self.discover(definition, {}, code, validate_overrides=True)
        boundaries = {self.start, self.through}
        for history in self.slots.values():
            for key in ("salts", "variants", "experiments", "algorithm_changes", "shard_changes", "ramp_ups"):
                for row in history[key]:
                    for field in ("created_at", "terminated_at"):
                        if row.get(field) is not None and self.start < _time(row, field) < self.through:
                            boundaries.add(_time(row, field))
        for identity, rows in self.parameters.items():
            if identity not in self.histories:
                boundaries.update(_time(row) for row in rows if self.start < _time(row) < self.through)
        ordered = sorted(boundaries)
        periods = []
        for start, end in zip(ordered, ordered[1:]):
            if not any(row["is_default"] for row, _ in _serving_variants(self.slots[root], start)):
                continue
            state = self.document(root, start, candidates)
            if periods and periods[-1]["state"] == state:
                periods[-1]["through"] = end.isoformat()
            else:
                periods.append({"from": start.isoformat(), "through": end.isoformat(), "state": state})
        return {
            "root_slot": root,
            "from": self.start.isoformat(),
            "through": self.through.isoformat(),
            "captured_at": datetime.now(timezone.utc).isoformat(),
            "periods": periods,
        }


def export_history(client, *, s3, root_slot, start, through, output, candidates=()):
    if start.tzinfo is None or through.tzinfo is None or start >= through:
        raise ValueError("History export requires aware --from < --through bounds")
    document = HistoryExporter(client, s3, start, through).export(root_slot, candidates)
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x") as target:
        json.dump(document, target, indent=2)
        target.write("\n")
    return document
