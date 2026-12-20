"""Inspect exact algorithm providers and their shared graph without executing work."""

import json
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from hotvect.algorithm_definition_overrides import apply_algorithm_definition_override

if TYPE_CHECKING:
    from hotvect.pyhotvect import AlgorithmPipeline


@dataclass(frozen=True)
class InspectedAlgorithm:
    pipeline: "AlgorithmPipeline"
    jar_uri: str


@contextmanager
def inspect_algorithms(
    *,
    providers,
    resolve_algorithm,
    definitions,
    training_cutoff_time,
    data_environment,
    overrides=None,
    validate_definition=None,
):
    """Inspect from published definitions; pipelines' scratch paths live until the caller derives its plan.

    providers maps exact algorithm@version IDs to JAR URIs. Shared children come
    from resolve_algorithm(name, version), never from a parent's bundled copy.
    definitions(identity, uri) returns the definitions published for identity in that JAR, by algorithm name:
    its own and those of the private dependencies it reaches. No JAR is loaded.
    The caller owns registry eligibility; this loader verifies artifact identity.
    """
    from hotvect.algorithm_definition_overrides import normalize_training_definition
    from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext

    providers = dict(providers)
    overrides = overrides or {}
    published, resolved = {}, set()
    inspected, visiting = set(), set()

    def publication(identity):
        if identity not in published:
            published[identity] = definitions(identity, providers[identity])
        return published[identity]

    def discover(name, identity, override=None):
        key = (name, identity)
        if key in visiting:
            raise ValueError(f"Cyclic algorithm dependency: {name}")
        available = publication(identity)
        if name not in available:
            raise ValueError(f"Published definitions omit {name}")
        definition = normalize_training_definition(available[name])
        if validate_definition is not None:
            validate_definition(definition)
        if override:
            definition = apply_algorithm_definition_override(definition, override, offline=True)
        inspected_key = (key, json.dumps(definition, sort_keys=True))
        if inspected_key in inspected:
            return
        visiting.add(key)
        dependencies = definition.get("dependencies")
        if dependencies is None:
            dependencies = {}
        elif isinstance(dependencies, list):
            dependencies = {reference: {} for reference in dependencies}
        for reference, declaration in dependencies.items():
            child_name = reference.split("@", 1)[0]
            scope = declaration.get("scope", "private")
            if scope == "slot":
                continue
            if scope == "shared":
                if "@" not in reference:
                    raise ValueError(f"Shared dependency requires an exact algorithm version: {reference}")
                if reference not in resolved:
                    child = resolve_algorithm(*reference.split("@", 1))
                    if f"{child.algorithm_name}@{child.algorithm_version}" != reference:
                        raise ValueError(f"EMS returned the wrong shared algorithm: {reference}")
                    uri = child.absolute_s3_jar_path
                    if reference in providers and providers[reference] != uri:
                        raise ValueError(f"Conflicting provider for shared algorithm: {reference}")
                    providers[reference] = uri
                    resolved.add(reference)
                discover(child_name, reference)
            else:
                discover(child_name, identity, declaration)
        visiting.remove(key)
        inspected.add(inspected_key)

    for identity in list(providers):
        discover(identity.split("@", 1)[0], identity, overrides.get(identity))
    with TemporaryDirectory(prefix="hotvect-inspection-") as directory:
        base = Path(directory)
        result = {}
        for identity, uri in sorted(providers.items()):
            pipeline = AlgorithmPipeline(
                AlgorithmPipelineContext(
                    None,
                    base / "data",
                    base / "metadata",
                    base / "output",
                    algorithm_definitions=published[identity],
                    shared_algorithm_definitions=published,
                ),
                (
                    (identity.split("@", 1)[0], overrides[identity])
                    if identity in overrides
                    else identity.split("@", 1)[0]
                ),
                training_cutoff_time,
                evaluation_func=None,
                data_environment=data_environment,
                execute_performance_test=False,
            )
            if pipeline.algorithm_id_slug() != identity:
                raise ValueError(f"EMS identity differs from its JAR: {identity}")
            result[identity] = InspectedAlgorithm(pipeline, uri)
        yield result
