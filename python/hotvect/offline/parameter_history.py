"""Prepare explicit offline feature histories from a conventional file/S3 parameter store."""

import copy
import json
import zipfile
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path
from urllib.parse import unquote, urlsplit

from hotvect.input_revisions import duration, instant
from hotvect.parameter_store import ParameterHistoryUnavailable, ParameterStore, S3RangeReader


def _configured_store(document, override):
    from hotvect.extra import config as hv_config

    if override or document.get("parameter_store"):
        return override or document["parameter_store"]
    if "parameter_revisions" in document:
        return None  # Already prepared: retain the frozen inventory, including on a remote worker.
    return (hv_config.try_load_config() or {}).get("parameter_store")


def prepare_composition(document, *, parameter_store=None, client=None, start=None, end=None):
    """Freeze discovery into the existing revision schema before local execution or staging."""
    document = copy.deepcopy(document)
    prefix = _configured_store(document, parameter_store)
    document.pop("parameter_store", None)
    if prefix is None and start is None:
        return document
    store = None
    revisions = document.setdefault("parameter_revisions", {})
    for identity, artifact in document["algorithms"].items():
        if identity == document["root"]:
            continue
        # Discovery fills missing bindings; an explicit archive or prepared history stays selected.
        if start is None and artifact.get("parameter"):
            continue
        name, version = identity.rsplit("@", 1)
        uri = urlsplit(artifact["jar_uri"])
        if uri.scheme == "s3" and client is None:
            from hotvect.training.invocation import aws_session

            client = aws_session().client("s3")
        with ExitStack() as stack:
            source = (
                Path(unquote(uri.path))
                if uri.scheme == "file"
                else stack.enter_context(S3RangeReader(client, artifact["jar_uri"]))
            )
            archive = stack.enter_context(zipfile.ZipFile(source))
            definition = json.loads(archive.read(f"{name}-algorithm-definition.json"))
        if (definition["algorithm_name"], definition["algorithm_version"]) != (name, version):
            raise ValueError(f"Composition JAR does not define {identity}")
        if "patch_interval" not in definition.get("parameter_updates", {}):
            continue
        delay = duration(definition["parameter_updates"].get("assumed_delay", "PT5M"))
        lower, upper = start - delay if start else None, end - delay if end else None
        if identity in revisions:
            selected = revisions[identity]
            bootstrap = max(
                (
                    item
                    for item in selected
                    if item["artifact_type"] == "snapshot" and instant(item["training_cutoff_time"]) <= lower
                ),
                key=lambda item: (instant(item["training_cutoff_time"]), item["algorithm_parameter_id"]),
                default=None,
            )
            if bootstrap is None:
                raise ParameterHistoryUnavailable(
                    f"No bootstrap snapshot for {identity} at or before {lower.isoformat()}"
                )
            first = bootstrap["algorithm_parameter_id"]
            selected = [
                item
                for item in selected
                if instant(bootstrap["training_cutoff_time"]) <= instant(item["training_cutoff_time"]) < upper
            ]
        else:
            if artifact.get("parameter") or prefix is None:
                raise ValueError(
                    f"Incremental dependency {identity} requires a parameter_store directory with EMS history. "
                    "An individual parameter.uri is not supported here; leave it unset and supply the "
                    "snapshot/patch directory via parameter_store (file:// or s3://)."
                )
            if store is None:
                if client is None and prefix.startswith("s3://"):
                    from hotvect.training.invocation import aws_session

                    client = aws_session().client("s3")
                store = ParameterStore(prefix, client=client)
            first, selected = store.history_revisions(definition, start=lower, end=upper)
        revisions[identity] = selected
        artifact["parameter"] = {
            "uri": next(item["absolute_s3_path"] for item in selected if item["algorithm_parameter_id"] == first)
        }
    return document


def prepare_history_document(source, *, client=None, composition=None):
    from hotvect.offline.source_manifest import _read_json

    history = _read_json(source.history_path)
    if source.composition_path is None:
        return history
    composition = prepare_composition(
        composition if composition is not None else _read_json(source.composition_path),
        parameter_store=source.parameter_store if composition is None else None,
        client=client,
        start=instant(history["from"]),
        end=instant(history["through"]),
    )
    if composition["slot_bindings"]:
        raise ValueError("Historical dependency overrides must leave slot_bindings empty; history supplies assignments")
    overrides = {}
    for identity, artifact in composition["algorithms"].items():
        if identity == composition["root"]:
            continue
        name, version = identity.rsplit("@", 1)
        uri = artifact.get("parameter", {}).get("uri")
        revisions = composition.get("parameter_revisions", {}).get(identity, [])
        selected = next((item["algorithm_parameter_id"] for item in revisions if item["absolute_s3_path"] == uri), None)
        overrides[identity] = {
            "algorithmName": name,
            "algorithmVersion": version,
            "latestAlgorithmParameter": selected,
            "absoluteS3AlgorithmJarPath": artifact["jar_uri"],
            "absoluteS3AlgorithmParameterPath": uri,
        }
    for period in history["periods"]:
        state = period["state"]
        state["algorithms"].update(overrides)
        revisions = state.setdefault("parameter_revisions", {})
        for identity in overrides:
            revisions.pop(identity, None)
        revisions.update(composition.get("parameter_revisions", {}))
        state["parameter_overrides"] = sorted(overrides)
    return history


def prepare_source(source, *, destination: Path, client=None, schema_only: bool = False):
    from hotvect.offline.source_manifest import _read_json
    from hotvect.offline.task import EmsHistorySource, FixedCompositionSource

    if isinstance(source, EmsHistorySource):
        if source.composition_path is None:
            return source
        prepared = prepare_history_document(source, client=client)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(prepared, indent=2) + "\n")
        return replace(source, history_path=destination, composition_path=None, parameter_store=None)
    if not isinstance(source, FixedCompositionSource):
        return source
    document = _read_json(source.composition_path)
    if schema_only:
        # The JVM reads the root schema. Strip the CLI store setting without discovering any archives.
        if "parameter_store" not in document:
            return source
        prepared = {key: value for key, value in document.items() if key != "parameter_store"}
    else:
        if _configured_store(document, source.parameter_store) is None:
            return source
        prepared = prepare_composition(document, parameter_store=source.parameter_store, client=client)
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(prepared, indent=2) + "\n")
    return replace(source, composition_path=destination, parameter_store=None)
