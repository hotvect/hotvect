"""Locations declared for algorithm input data. Table identifiers use Hotvect's opaque URI scheme."""

import re
from pathlib import Path
from urllib.parse import unquote, urlsplit

from hotvect.s3_utils import require_s3_uri

_IDENTIFIER = r"(?:[a-zA-Z0-9_]+|`(?:[^`]|``)+`)"
_TABLE_NAME = re.compile(rf"{_IDENTIFIER}(?:\.{_IDENTIFIER})*")
_TABLE_URI = re.compile(r"table:((?:[A-Za-z0-9._~-]|%[A-Fa-f0-9]{2})+)")


def table_name(uri: str) -> str:
    match = _TABLE_URI.fullmatch(uri)
    if match is None:
        raise ValueError(f"Expected an opaque table: URI with a percent-encoded SQL identifier: {uri!r}")
    name = unquote(match[1], errors="strict")
    if not _TABLE_NAME.fullmatch(name) or any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise ValueError(f"Invalid table identifier in {uri!r}")
    return name


def file_path(uri: str) -> Path:
    parsed = urlsplit(uri)
    if (
        parsed.scheme != "file"
        or parsed.netloc not in ("", "localhost")
        or not parsed.path.startswith("/")
        or "?" in uri
        or "#" in uri
        or re.search(r"[\x00-\x20\x7f]|%(?![A-Fa-f0-9]{2})", uri)
    ):
        raise ValueError(f"Expected a local absolute file URI: {uri!r}")
    path = unquote(parsed.path, errors="strict")
    if "\0" in path:
        raise ValueError(f"File URI contains a null byte: {uri!r}")
    return Path(path)


def source_uri(uri: str) -> str:
    """Validate a source root, retaining directory semantics only for files."""
    if uri.startswith("table:"):
        table_name(uri)
        return uri
    if uri.startswith("file:"):
        path = file_path(uri).as_uri()
        return path if path.endswith("/") else path + "/"
    if uri.startswith("s3://"):
        _, key = require_s3_uri(uri)
        if not key.strip("/") or "?" in uri or "#" in uri:
            raise ValueError(f"A scheduled input needs a non-root S3 URI without query or fragment: {uri!r}")
        return uri.rstrip("/") + "/"
    raise ValueError(f"Unsupported input URI {uri!r}; expected s3:, file: or table:")


def reject_legacy_input_uri(spec: dict, name: str) -> None:
    if "s3_uri" in spec:
        raise ValueError(f"Input {name}: s3_uri is unsupported; use uri")


def validate_definition_input_uris(definition: dict, *, path: str = "") -> None:
    """Reject the retired input field in definitions and embedded dependency overrides."""
    for field in ("train_data_spec", "test_data_spec", "prediction_spec", "performance_data_spec"):
        spec = definition.get(field)
        if isinstance(spec, dict):
            reject_legacy_input_uri(spec, path + field)
    sources = definition.get("source_data")
    if isinstance(sources, dict):
        for name, spec in sources.items():
            if isinstance(spec, dict):
                reject_legacy_input_uri(spec, f"{path}source_data.{name}")
    dependencies = definition.get("dependencies")
    if isinstance(dependencies, dict):
        for name, child in dependencies.items():
            if isinstance(child, dict):
                validate_definition_input_uris(child, path=f"{path}dependencies.{name}.")


def resolved_source_uri(spec: dict, data_environment: str, name: str) -> str:
    reject_legacy_input_uri(spec, name)
    value = spec.get("uri")
    if isinstance(value, dict):
        if data_environment not in value:
            raise ValueError(f"Missing uri environment {data_environment!r} for {name}; available: {sorted(value)}")
        value = value[data_environment]
    if not isinstance(value, str):
        raise ValueError(f"Input {name} requires uri")
    return source_uri(value)


def sagemaker_input_uri(uri: str, name: str) -> str:
    if not uri.startswith("s3://"):
        raise ValueError(f"SageMaker input {name!r} requires an S3 file source, got {uri!r}")
    return uri
