"""Algorithm definitions registered in EMS: read once from the JAR at registration, used by the training tick."""

import zipfile
from pathlib import Path
from typing import Any

from packaging.version import Version

from hotvect.utils import read_committed_definition


def tick_owned(definition: dict[str, Any]) -> bool:
    """Whether the v12 training tick, rather than legacy training, owns this definition."""
    return Version(definition.get("hotvect_version", "0.0")).major >= 12


def bundled_definitions(
    archive: zipfile.ZipFile, algorithm_name: str, *, source: str | None = None
) -> dict[str, dict[str, Any]]:
    """The algorithm's definition and those of the private dependencies it reaches, keyed by algorithm name.

    Shared and slot dependencies resolve through EMS, and other algorithms in the archive are unrelated.
    Overrides cannot add dependencies or change their scope, so the bundled definitions decide the closure.
    """
    definitions: dict[str, dict[str, Any]] = {}
    pending = [algorithm_name]
    while pending:
        name = pending.pop()
        if name in definitions:
            continue
        definition = read_committed_definition(archive, name, source=source)
        if definition is None:
            raise ValueError(f"Archive does not define {name}")
        definitions[name] = definition
        dependencies = definition.get("dependencies") or {}
        if isinstance(dependencies, list):
            pending.extend(dependencies)
        else:
            pending.extend(child for child, declaration in dependencies.items() if "scope" not in declaration)
    return definitions


def jar_definitions(jar_uri: str, *, algorithm_name: str, algorithm_version: str, s3=None) -> dict[str, dict[str, Any]]:
    """The registered algorithm's bundled definitions, read with ranged requests when the JAR is in S3."""
    if jar_uri.startswith("s3://"):
        import boto3

        from hotvect.parameter_store import S3RangeReader

        with S3RangeReader(s3 or boto3.client("s3"), jar_uri) as source, zipfile.ZipFile(source) as archive:
            definitions = bundled_definitions(archive, algorithm_name, source=jar_uri)
    else:
        with zipfile.ZipFile(Path(jar_uri.removeprefix("file://"))) as archive:
            definitions = bundled_definitions(archive, algorithm_name)
    if definitions[algorithm_name].get("algorithm_version") != algorithm_version:
        raise ValueError(f"{jar_uri} does not define {algorithm_name}@{algorithm_version}")
    return definitions
