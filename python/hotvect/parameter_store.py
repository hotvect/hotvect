"""Immutable parameters and metadata-based discovery in local directories or S3."""

import io
import json
import math
import os
import re
import shutil
import stat
import tempfile
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import unquote, urlsplit

import boto3
from botocore.exceptions import ClientError

from hotvect.input_revisions import Generation, duration, instant
from hotvect.s3_utils import is_s3_not_found
from hotvect.training.policy import json_values_match

_PARAMETER_ID = re.compile(r"training_cutoff_time_(?P<target>[0-9]{8}T[0-9]{6}Z)-[A-Za-z0-9._-]+")


def _scheduled_cutoff(parameter_id: str) -> datetime | None:
    match = _PARAMETER_ID.fullmatch(parameter_id)
    if match is None:
        return None
    return datetime.strptime(match.group("target"), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)


def parameter_cutoff(parameter_id: str) -> datetime:
    """Read the UTC cutoff from a v12 parameter identity; the remaining suffix is opaque."""
    cutoff = _scheduled_cutoff(parameter_id)
    if cutoff is None:
        raise ValueError(
            f"Parameter ID must use training_cutoff_time_<YYYYMMDDTHHMMSSZ>-<run suffix>: {parameter_id!r}"
        )
    return cutoff


def make_parameter_id(cutoff: date | datetime, run_suffix: str) -> str:
    if not isinstance(cutoff, datetime):
        cutoff = datetime.combine(cutoff, datetime.min.time(), tzinfo=timezone.utc)
    cutoff = instant(cutoff.isoformat())
    value = f"training_cutoff_time_{cutoff.strftime('%Y%m%dT%H%M%SZ')}-{run_suffix}"
    if parameter_cutoff(value) != cutoff:
        raise ValueError("Parameter training_cutoff_time must have whole-second precision")
    return value


class ParameterHistoryUnavailable(ValueError):
    """No complete snapshot/patch chain reaches the required logical time."""


def _component(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[\w.-]+", value) or value in (".", ".."):
        raise ValueError(f"Invalid parameter identity component: {value!r}")
    return value


def _suffix(generation: Generation | None) -> str:
    return f"-{'snapshot' if generation is None else generation.artifact_type}.zip"


def _s3_location(uri: str) -> tuple[str, str]:
    parsed = urlsplit(uri)
    if parsed.scheme != "s3" or not parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError(f"Expected an S3 parameter URI: {uri!r}")
    return parsed.netloc, parsed.path.lstrip("/")


@dataclass(frozen=True)
class ParameterRequirement:
    definition: dict[str, Any]
    training_cutoff_time: datetime
    children: dict[str, "ParameterRequirement"] = field(default_factory=dict)
    generation: Generation | None = None

    @property
    def namespace(self) -> str:
        return _component(self.definition["algorithm_name"])

    def namespaces(self) -> dict[str, "ParameterRequirement"]:
        result = {self.namespace: self}
        for child in self.children.values():
            for name, requirement in child.namespaces().items():
                if name in result and not same_requirement(result[name], requirement):
                    raise ValueError(f"Conflicting parameter namespace: {name}")
                result[name] = requirement
        return result

    def bundled_namespaces(self) -> dict[str, "ParameterRequirement"]:
        result = {self.namespace: self}
        declarations = self.definition.get("dependencies", {})
        shared = (
            {
                reference.split("@", 1)[0]
                for reference, declaration in declarations.items()
                if declaration.get("scope") == "shared"
            }
            if isinstance(declarations, dict)
            else set()
        )
        for name, child in self.children.items():
            if name not in shared:
                result.update(child.bundled_namespaces())
        return result


def same_requirement(left: ParameterRequirement, right: ParameterRequirement) -> bool:
    """Whether two occurrences require the same parameters, across targets and cutoffs."""
    if (left.generation.identity if left.generation else None) != (
        right.generation.identity if right.generation else None
    ):
        return False
    if left.generation is None and left.training_cutoff_time != right.training_cutoff_time:
        return False
    return (
        left.namespace == right.namespace
        and left.definition["algorithm_version"] == right.definition["algorithm_version"]
        and left.children.keys() == right.children.keys()
        and all(same_requirement(left.children[name], right.children[name]) for name in left.children)
    )


@dataclass(frozen=True)
class ArtifactBinding:
    parameter_id: str
    child_parameter_ids: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def child(self, requirement: "ParameterRequirement") -> "ArtifactBinding":
        """The binding of a child namespace bundled or shared by this binding's root."""
        name = requirement.namespace
        return ArtifactBinding(
            self.child_parameter_ids[name],
            {key: self.child_parameter_ids[key] for key in requirement.namespaces() if key != name},
        )


def bound_artifacts(requirement: ParameterRequirement, binding: ArtifactBinding):
    """Every independently owned ZIP needed by this exact binding, including shared references."""
    yield requirement, binding
    bundled = requirement.bundled_namespaces()
    for name, node in bundled.items():
        declarations = node.definition.get("dependencies", {})
        if not isinstance(declarations, dict):
            continue
        for reference, declaration in declarations.items():
            if declaration.get("scope") != "shared":
                continue
            child_name = reference.split("@", 1)[0]
            child = node.children[child_name]
            yield from bound_artifacts(child, binding.child(child))


@dataclass(frozen=True)
class ParameterArtifact:
    uri: str
    metadata: dict[str, dict[str, Any]]
    members: frozenset[str]

    def rejection(self, requirement: ParameterRequirement) -> str | None:
        bundled = requirement.bundled_namespaces()
        for name in requirement.namespaces().keys() - bundled.keys():
            if any(member.startswith(name + "/") for member in self.members):
                return f"Shared parameters must be independently published, not bundled: {name}"
        for name, expected in requirement.namespaces().items():
            actual = self.metadata.get(name)
            if actual is None:
                return f"Missing child namespace {name}"
            if actual["type"] != "predict":
                return f"{name} is not a predict-parameter artifact"
            if actual["algorithm_version"] != expected.definition["algorithm_version"]:
                return f"Algorithm version mismatch for {name}"
            if expected.generation is not None:
                if "inputs" not in actual or expected.generation.identity != Generation.from_dict(actual).identity:
                    return f"Input generation mismatch for {name}"
            if expected.generation is None and instant(actual["training_cutoff_time"]) != expected.training_cutoff_time:
                return f"Logical date mismatch for {name}"
        return None

    def bind(self, requirement: ParameterRequirement) -> ArtifactBinding:
        if reason := self.rejection(requirement):
            raise ValueError(f"Incompatible parameter {self.uri}: {reason}")
        return ArtifactBinding(
            parameter_id=self.metadata[requirement.namespace]["parameter_id"],
            child_parameter_ids={
                name: self.metadata[name]["parameter_id"]
                for name in requirement.namespaces()
                if name != requirement.namespace
            },
        )


@dataclass(frozen=True)
class _ScheduledObject:
    target: datetime
    artifact_type: str
    parameter_id: str
    uri: str


class S3RangeReader(io.RawIOBase):
    """Seekable ranged reads, so inspection fetches only the ZIP central directory and metadata."""

    def __init__(self, client, uri: str):
        super().__init__()
        self.client = client
        self.bucket, self.key = _s3_location(uri)
        self.size = client.head_object(Bucket=self.bucket, Key=self.key)["ContentLength"]
        self.position = 0

    def readable(self):
        return True

    def seekable(self):
        return True

    def tell(self):
        return self.position

    def seek(self, offset, whence=io.SEEK_SET):
        origin = {io.SEEK_SET: 0, io.SEEK_CUR: self.position, io.SEEK_END: self.size}[whence]
        position = origin + offset
        if position < 0:
            raise OSError("Negative seek in parameter archive")
        self.position = position
        return position

    def read(self, size=-1):
        self._checkClosed()
        end = self.size if size < 0 else min(self.size, self.position + size)
        if end <= self.position:
            return b""
        response = self.client.get_object(
            Bucket=self.bucket,
            Key=self.key,
            Range=f"bytes={self.position}-{end - 1}",
        )
        with response["Body"] as body:
            content = body.read()
        if len(content) != end - self.position:
            raise IOError("Incomplete S3 parameter range read")
        self.position = end
        return content


def inspect_archive(archive: zipfile.ZipFile, *, uri: str) -> ParameterArtifact:
    members = frozenset(archive.namelist())
    metadata = {}
    for name in members:
        path = PurePosixPath(name)
        if len(path.parts) == 2 and path.name == "algorithm-parameters.json":
            metadata[path.parts[0]] = json.loads(archive.read(name))
    if not metadata:
        raise ValueError(f"No parameter metadata in {uri}")
    # Shared parameters are provenance references, never files supplied by this ZIP.
    pending = list(metadata.values())
    while pending:
        for namespace, referenced in pending.pop().get("shared_parameters", {}).items():
            if namespace in metadata:
                if not json_values_match(metadata[namespace], referenced):
                    raise ValueError(f"Conflicting shared parameter metadata for {namespace} in {uri}")
            else:
                metadata[namespace] = referenced
                pending.append(referenced)
    return ParameterArtifact(uri, metadata, members)


class ParameterStore:
    def __init__(self, prefix: str, *, client=None, local_root: Path | None = None):
        parsed = urlsplit(prefix)
        if parsed.scheme == "file":
            if parsed.netloc or parsed.query or parsed.fragment or not parsed.path.startswith("/"):
                raise ValueError(f"Expected an absolute local file URI: {prefix!r}")
            local_root = Path(unquote(parsed.path)).resolve()
            self.bucket, self.key = None, ""
            self.prefix = local_root.as_uri().rstrip("/") + "/"
            self.client = client
        else:
            self.bucket, key = _s3_location(prefix)
            if not key:
                raise ValueError("The final parameter store must have an environment-specific prefix")
            self.key = key.rstrip("/") + "/"
            self.prefix = f"s3://{self.bucket}/{self.key}"
            self.client = boto3.client("s3") if client is None else client
        # A SageMaker input view is read-only and fixed for this job. Never fall
        # back to live S3 discovery when an artifact is absent from this view.
        self.local_root = local_root
        self._artifacts: dict[str, ParameterArtifact] = {}

    def inspect(self, uri: str) -> ParameterArtifact:
        """Inspect one immutable publication; absence raises FileNotFoundError.

        Permission and transport failures propagate unchanged. They never
        authorize replacement production.
        """
        if not uri.startswith(self.prefix):
            raise ValueError(f"Parameter is outside the configured final store: {uri}")
        if uri in self._artifacts:
            return self._artifacts[uri]
        try:
            if self.local_root is not None:
                with zipfile.ZipFile(self.local_root / uri[len(self.prefix) :]) as archive:
                    artifact = inspect_archive(archive, uri=uri)
            else:
                with S3RangeReader(self.client, uri) as source, zipfile.ZipFile(source) as archive:
                    artifact = inspect_archive(archive, uri=uri)
        except ClientError as error:
            if is_s3_not_found(error):
                raise FileNotFoundError(f"Published parameter is missing: {uri}") from error
            raise
        self._artifacts[uri] = artifact
        return artifact

    def _objects(self, prefix):
        if self.local_root is None:
            for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=prefix):
                yield from page.get("Contents", [])
            return
        store_key = self.key
        relative = prefix[len(store_key) :]
        directory = self.local_root / relative
        if not relative.endswith("/"):
            directory = directory.parent
        if not directory.exists():
            return
        for production in sorted(directory.iterdir()):
            if not stat.S_ISDIR(production.stat().st_mode):
                continue
            for path in sorted(production.iterdir()):
                key = store_key + path.relative_to(self.local_root).as_posix()
                if path.name.endswith(".zip") and key.startswith(prefix):
                    yield {"Key": key, "LastModified": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)}

    def resolve(self, requirement: ParameterRequirement) -> ArtifactBinding | None:
        candidates = self.candidates(requirement)
        return candidates[0] if candidates else None

    def candidates(self, requirement: ParameterRequirement) -> list[ArtifactBinding]:
        """Compatible publications, newest cutoff then publication first; invalid or unreadable metadata still raises."""
        prefix = f"{self.key}{requirement.namespace}/{_component(requirement.definition['algorithm_version'])}/"
        if requirement.generation is not None:
            prefix += requirement.generation.training_cutoff_time.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ") + "-"
        candidates = []
        suffix = _suffix(requirement.generation)
        for entry in self._objects(prefix):
            if not entry["Key"].endswith(suffix):
                continue
            filename_target = _scheduled_cutoff(PurePosixPath(entry["Key"]).parent.name)
            if (
                requirement.generation is None
                and filename_target is not None
                and filename_target != requirement.training_cutoff_time
            ):
                continue
            uri = self.prefix + entry["Key"][len(self.key) :]
            artifact = self.inspect(uri)
            if artifact.rejection(requirement):
                continue
            metadata = artifact.metadata[requirement.namespace]
            candidates.append((instant(metadata["training_cutoff_time"]), metadata["parameter_id"].encode(), artifact))
        return [
            candidate[2].bind(requirement)
            for candidate in sorted(candidates, key=lambda candidate: candidate[:2], reverse=True)
        ]

    def resolve_graph(
        self,
        root: str,
        requirement: ParameterRequirement,
        *,
        produce: dict[str, str | None],
        rebuild: set[str],
    ) -> tuple[dict[str, ArtifactBinding], dict[str, str], set[str]] | None:
        """Select a coherent graph, or None when permitted production cannot satisfy it.

        Returns reusable subtrees, production aliases and required producer paths.
        Preparation uses unknown future output IDs; workers supply actual output IDs.
        """
        requirement.namespaces()
        candidates = {}

        def search(pending, selected, producers, bindings, aliases):
            if not pending:
                return bindings, aliases, set(producers.values())
            path, expected = pending[0]
            remaining = pending[1:]
            namespace = expected.namespace
            if namespace in producers:
                return search(remaining, selected, producers, bindings, aliases | {path: producers[namespace]})
            if not (expected.namespaces().keys() & rebuild):
                if namespace not in candidates:
                    candidates[namespace] = self.candidates(expected)
                for binding in candidates[namespace]:
                    ids = {namespace: binding.parameter_id, **binding.child_parameter_ids}
                    if any(name in selected and selected[name] != parameter_id for name, parameter_id in ids.items()):
                        continue
                    if any(
                        name in producers and produce[producers[name]] != parameter_id
                        for name, parameter_id in ids.items()
                    ):
                        continue
                    result = search(remaining, selected | ids, producers, bindings | {path: binding}, aliases)
                    if result is not None:
                        return result
            if path not in produce or namespace in selected:
                return None
            return search(
                [(f"{path}/{name}", child) for name, child in expected.children.items()] + remaining,
                selected,
                producers | {namespace: path},
                bindings,
                aliases,
            )

        return search([(root, requirement)], {}, {}, {}, {})

    def _scheduled_objects(self, definition) -> list[_ScheduledObject]:
        name = _component(definition["algorithm_name"])
        version = _component(definition["algorithm_version"])
        prefix = f"{self.key}{name}/{version}/"
        result = []
        for entry in self._objects(prefix):
            if entry["Key"].endswith("-snapshot.zip"):
                artifact_type = "snapshot"
            elif entry["Key"].endswith("-patch.zip"):
                artifact_type = "patch"
            else:
                continue
            parameter_id, _ = PurePosixPath(entry["Key"][len(prefix) :]).parts
            target = _scheduled_cutoff(parameter_id)
            if target is None:
                continue
            result.append(
                _ScheduledObject(
                    target,
                    artifact_type,
                    parameter_id,
                    self.prefix + entry["Key"][len(self.key) :],
                )
            )
        return result

    def published_cutoffs(self, definition):
        """Return scheduled cutoffs with a published snapshot or patch artifact."""
        return {item.target for item in self._scheduled_objects(definition)}

    def _scheduled_artifact(self, item, definition):
        artifact = self.inspect(item.uri)
        return artifact, Generation.from_dict(artifact.metadata[definition["algorithm_name"]])

    def latest_snapshot_cutoff(self, definition, *, until):
        """Locate the latest published base, including when its original raw inputs have expired.

        A parameter ID carries its generation's training cutoff, so the listing suffices.
        """
        return max(
            (
                item.target
                for item in self._scheduled_objects(definition)
                if item.artifact_type == "snapshot" and item.target <= until
            ),
            default=None,
        )

    def require_replay_coverage(self, definition, *, start, end):
        """Check request-time state coverage over [start, end), matching Java feature-state time selection.

        The listing suffices: a scheduled patch always covers exactly one patch_interval
        (CommittedInputs.selection), so a patch at t continues the chain reaching t - patch_interval.
        A newer disconnected snapshot does not hide a complete older chain.
        """
        updates = definition["parameter_updates"]
        interval = duration(updates["patch_interval"])
        delay = duration(updates.get("assumed_delay", "PT5M"))
        start, end = start - delay, end - delay
        reachable = set()
        for item in sorted(self._scheduled_objects(definition), key=lambda item: item.target):
            if item.artifact_type == "snapshot" or item.target - interval in reachable:
                reachable.add(item.target)
        covered_until = start
        for time in sorted(time for time in reachable if start - interval < time < end):
            if time > covered_until:
                break
            covered_until = max(covered_until, time + interval)
            if covered_until >= end:
                return
        raise ParameterHistoryUnavailable(
            f"Incomplete replay history for {definition['algorithm_name']}@{definition['algorithm_version']} "
            f"at effective time {covered_until.isoformat()}"
        )

    def _select_replay_history(self, definition, *, start, end):
        objects = [item for item in self._scheduled_objects(definition) if end is None or item.target < end]
        snapshots = [
            item for item in objects if item.artifact_type == "snapshot" and (start is None or item.target <= start)
        ]
        if not snapshots:
            return None, []
        select_cutoff = min if start is None else max
        first_time = select_cutoff(item.target for item in snapshots)
        first = max((item for item in snapshots if item.target == first_time), key=lambda item: item.parameter_id)
        return first, [item for item in objects if item.target >= first_time]

    def localize_replay_history(self, definition, *, end, destination: Path, start=None) -> Path:
        """Localize retained history before `end` and return its first snapshot.

        A logged selection may be arbitrarily stale, so by default history starts at the
        earliest retained snapshot. For a known `start`, use the latest snapshot not after
        that cutoff. History is localized without inspection; Java selects its chain.
        """
        if start is not None:
            start = instant(start.isoformat())
        first, objects = self._select_replay_history(definition, start=start, end=end)
        if first is None:
            raise ValueError(f"No replay snapshot before {end.isoformat()} in retained parameter history")
        return self._materialize_history(definition, objects, destination)[first.parameter_id]

    def history_revisions(self, definition, *, start=None, end=None):
        """Discover one algorithm/version once; read only metadata for the selected period.

        Bounds refer to logical cutoffs. Without bounds, the retained directory is the history.
        The runtime chooses canonical transitions and rejects duplicate identities.
        """
        first, objects = self._select_replay_history(definition, start=start, end=end)
        if first is None:
            raise ParameterHistoryUnavailable(
                f"No bootstrap snapshot for {definition['algorithm_name']}@{definition['algorithm_version']}"
            )
        revisions = []
        seen = set()
        for item in sorted(objects, key=lambda item: (item.target, item.parameter_id)):
            if item.parameter_id in seen:
                raise ValueError(f"Duplicate parameter_id: {item.parameter_id}")
            seen.add(item.parameter_id)
            artifact, generation = self._scheduled_artifact(item, definition)
            revisions.append(
                {
                    "algorithm_parameter_id": item.parameter_id,
                    "training_cutoff_time": generation.training_cutoff_time.isoformat(),
                    "artifact_type": generation.artifact_type,
                    "base_training_cutoff_time": (
                        generation.base_training_cutoff_time.isoformat()
                        if generation.base_training_cutoff_time
                        else None
                    ),
                    "absolute_s3_path": artifact.uri,
                }
            )
        return first.parameter_id, revisions

    def _materialize_history(self, definition, items, destination):
        paths = {}
        for item in items:
            local = (
                destination
                / definition["algorithm_name"]
                / definition["algorithm_version"]
                / item.parameter_id
                / PurePosixPath(item.uri).name
            )
            local.parent.mkdir(parents=True, exist_ok=True)
            if self.local_root is not None:
                local.symlink_to(self.local_root / item.uri[len(self.prefix) :])
            else:
                bucket, key = _s3_location(item.uri)
                response = self.client.get_object(Bucket=bucket, Key=key)
                with response["Body"] as source, local.open("wb") as output:
                    while chunk := source.read(1024 * 1024):
                        output.write(chunk)
            paths[item.parameter_id] = local
        return paths

    def uri_for(self, requirement: ParameterRequirement, parameter_id: str) -> str:
        parameter_id = _component(parameter_id)
        return (
            f"{self.prefix}{requirement.namespace}/{_component(requirement.definition['algorithm_version'])}/"
            f"{parameter_id}/{parameter_id}{_suffix(requirement.generation)}"
        )

    def localize(self, requirement: ParameterRequirement, binding: ArtifactBinding, destination: Path) -> Path:
        uri = self.uri_for(requirement, binding.parameter_id)
        if self.local_root is not None:
            path = self.local_root / uri[len(self.prefix) :]
            if not path.is_file():
                raise FileNotFoundError(f"Published parameter is absent from the job's input view: {uri}")
            return path
        bucket, key = _s3_location(uri)
        response = self.client.get_object(Bucket=bucket, Key=key)
        destination.parent.mkdir(parents=True, exist_ok=True)
        with response["Body"] as body, destination.open("wb") as output:
            while chunk := body.read(1024 * 1024):
                output.write(chunk)
        return destination

    def publish(self, path: Path, requirement: ParameterRequirement) -> ArtifactBinding:
        with zipfile.ZipFile(path) as archive:
            binding = inspect_archive(archive, uri=str(path)).bind(requirement)
        uri = self.uri_for(requirement, binding.parameter_id)
        if self.bucket is None:
            destination = self.local_root / uri[len(self.prefix) :]
            destination.parent.mkdir(parents=True, exist_ok=True)
            # Publish a complete archive atomically, without replacing a prior production.
            with tempfile.NamedTemporaryFile(dir=destination.parent) as temporary:
                with path.open("rb") as source:
                    shutil.copyfileobj(source, temporary)
                temporary.flush()
                try:
                    os.link(temporary.name, destination)
                except FileExistsError:
                    return ParameterStore(self.prefix).inspect(uri).bind(requirement)
            return binding
        bucket, key = _s3_location(uri)
        try:
            self._upload(path, bucket, key)
        except ClientError as error:
            if error.response["Error"]["Code"] not in ("PreconditionFailed", "412"):
                raise
            # The parameter ID is already published, e.g. by a restarted run of the same job.
            # Publication is immutable: the existing artifact stands if it satisfies the requirement.
            return ParameterStore(self.prefix, client=self.client).inspect(uri).bind(requirement)
        return binding

    def _upload(self, path: Path, bucket: str, key: str):
        size = path.stat().st_size
        part_size = max(64 * 1024 * 1024, math.ceil(size / 10000 / (1024 * 1024)) * 1024 * 1024)
        if size <= part_size:
            with path.open("rb") as source:
                self.client.put_object(
                    Bucket=bucket,
                    Key=key,
                    Body=source,
                    IfNoneMatch="*",
                )
            return
        upload = self.client.create_multipart_upload(Bucket=bucket, Key=key)
        upload_id = upload["UploadId"]
        try:
            parts = []
            with path.open("rb") as source:
                while chunk := source.read(part_size):
                    number = len(parts) + 1
                    part = self.client.upload_part(
                        Bucket=bucket,
                        Key=key,
                        UploadId=upload_id,
                        PartNumber=number,
                        Body=chunk,
                    )
                    parts.append({"PartNumber": number, "ETag": part["ETag"]})
            self.client.complete_multipart_upload(
                Bucket=bucket,
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
                IfNoneMatch="*",
            )
        except Exception:
            self.client.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
            raise
