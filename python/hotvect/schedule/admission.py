"""Freeze algorithm identities, dependency policy and input generations before execution.

Deployment supplies artifact transport, execution profiles and source admission.
The same preparation contract applies to scheduled and ad-hoc hosts.
"""

import logging
import re
from datetime import timezone
from functools import cache

from hotvect.algorithm_inspection import inspect_algorithms
from hotvect.experiment_management.algorithm_definitions import tick_owned
from hotvect.input_revisions import duration, instant
from hotvect.schedule.timing import scheduled_cutoffs
from hotvect.training.execution import scheduled_generations, walk_pipeline
from hotvect.training.preparation import PreparedTraining, prepare
from hotvect.training.sources import CommittedSourceUnavailable

logger = logging.getLogger(__name__)


def _require_tick_ownership(definition):
    if not tick_owned(definition):
        identity = f"{definition['algorithm_name']}@{definition['algorithm_version']}"
        raise ValueError(
            f"Training tick cannot reconcile {identity}: declared Hotvect version "
            f"{definition.get('hotvect_version', 'missing')} requires legacy training"
        )


def requires_parameters(pipeline):
    return any(node.should_train() or node.algorithm_is_state for _, node in walk_pipeline(pipeline))


def validate_target(spec):
    if set(spec) - {"base_training_cutoff_time"} != {"training_cutoff_time", "algorithm"}:
        raise ValueError("Training target requires algorithm and training_cutoff_time; optional patch base only")
    instant(spec["training_cutoff_time"])
    if "base_training_cutoff_time" in spec:
        instant(spec["base_training_cutoff_time"])
    if not isinstance(spec["algorithm"], str) or not re.fullmatch(r"[\w.-]+@[\w.-]+", spec["algorithm"]):
        raise ValueError("Training target must name one exact algorithm@version")


def freeze_preparation(
    *,
    spec,
    algorithm,
    resolve_algorithm,
    store,
    algorithm_definitions,
    execution_profile,
    data_environment,
    source_inputs,
    initial_training=False,
    backend_profile=None,
):
    """Inspect registered definitions without overrides and snapshot every selected provider/profile.

    algorithm_definitions(algorithm) returns the definitions EMS recorded from the
    algorithm's JAR at registration; JARs are only downloaded by the jobs.

    ACTIVE is a preparation target state, not a traffic-bearing variant. NONE
    algorithms are recorded without fake training jobs; they cannot contain
    private production. Slot-only parameterless wrappers need no training.
    """
    validate_target(spec)
    root_identity = spec["algorithm"]
    boundary = instant(spec["training_cutoff_time"])
    registered = {root_identity: algorithm}

    def resolve_shared(name, version):
        identity = f"{name}@{version}"
        if identity not in registered:
            registered[identity] = resolve_algorithm(name, version)
        child = registered[identity]
        if child.parameter_mode != "REQUIRED":
            raise ValueError(f"Planned shared dependencies currently require parameter_mode REQUIRED: {identity}")
        return child

    def recorded_definitions(identity, uri):
        algorithm = registered[identity]
        definitions = algorithm_definitions(algorithm)
        if definitions is None:
            raise ValueError(
                f"EMS has no definitions for {algorithm.algorithm_name}@{algorithm.algorithm_version}; "
                "run hv exp algorithm backfill-definitions"
            )
        return definitions

    with inspect_algorithms(
        providers={identity: algorithm.absolute_s3_jar_path for identity, algorithm in registered.items()},
        resolve_algorithm=resolve_shared,
        definitions=recorded_definitions,
        training_cutoff_time=boundary,
        data_environment=data_environment,
        validate_definition=None if initial_training else _require_tick_ownership,
    ) as graph:
        providers, profiles = {}, {}
        for identity, inspected in graph.items():
            algorithm = registered[identity]
            uri, pipeline = inspected.jar_uri, inspected.pipeline
            if algorithm.parameter_mode == "NONE":
                if requires_parameters(pipeline):
                    raise ValueError(f"Parameterless EMS target declares owned production: {identity}")
                continue
            if algorithm.parameter_mode != "REQUIRED":
                raise ValueError(f"Unknown EMS parameter mode: {identity}")
            profile = {} if backend_profile else dict(execution_profile(algorithm, pipeline.algorithm_definition))
            profiles[identity], providers[identity] = profile, uri
        if root_identity in providers:
            pipeline = graph[root_identity].pipeline
            prepared = prepare(
                pipeline,
                store=store,
                providers=providers,
                profiles=profiles,
                generations=scheduled_generations(pipeline, spec, source_inputs, initial_training=initial_training),
                initial_training=initial_training,
            )
            if backend_profile:
                file_profiles = {}
                package_owners = {}
                for path, occurrence in walk_pipeline(pipeline):
                    node = prepared.nodes[path]
                    owner = (
                        occurrence.algorithm_id_slug()
                        if path == prepared.root or node.scope == "shared"
                        else package_owners[path.rsplit("/", 1)[0]]
                    )
                    package_owners[path] = owner
                    node.provider = graph[owner].jar_uri
                    if path not in prepared.producer_for:
                        continue  # Already published or external; this tick does not schedule its generator.
                    profile = backend_profile(occurrence)
                    if profile is None:
                        if owner not in file_profiles:
                            file_profiles[owner] = execution_profile(
                                registered[owner], graph[owner].pipeline.algorithm_definition
                            )
                        profile = file_profiles[owner]
                    node.profile = dict(profile)
        else:
            prepared = PreparedTraining(boundary, store.prefix, root_identity, {}, {}, {}, {}, data_environment)
        for identity, child in registered.items():
            if identity != root_identity and child.state != "ACTIVE":
                raise ValueError(f"Shared training dependency must be ACTIVE in EMS: {identity}")
        return prepared


def discover_committed_targets(
    *,
    algorithms,
    algorithm_definitions,
    source_inputs,
    parameter_store,
    until,
    start=None,
    latest_only=True,
):
    """Select the latest eligible target, or each configured occurrence in an explicit range."""
    if until.tzinfo is None:
        raise ValueError("Training discovery time must be timezone-aware")
    until = until.astimezone(timezone.utc)
    errors = []
    for algorithm in algorithms:
        try:
            yield from _discover_algorithm(
                algorithm,
                algorithm_definitions,
                source_inputs,
                until,
                start,
                latest_only,
                parameter_store,
            )
        except Exception as error:
            error.add_note(f"Discovering {algorithm.algorithm_name}@{algorithm.algorithm_version}")
            errors.append(error)
    if errors:
        raise ExceptionGroup("Cannot discover some training targets", errors)


def _discover_algorithm(algorithm, algorithm_definitions, source_inputs, until, start, latest_only, parameter_store):
    from hotvect.algorithm_definition_overrides import normalize_training_definition
    from hotvect.utils import validate_generation_entry_points

    if algorithm.parameter_mode == "NONE":
        return
    definitions = algorithm_definitions(algorithm)
    if definitions is None:
        logger.info(
            "Leaving %s@%s to legacy Airflow training: no definitions registered in EMS",
            algorithm.algorithm_name,
            algorithm.algorithm_version,
        )
        return
    definition = definitions[algorithm.algorithm_name]
    if not tick_owned(definition):
        logger.info(
            "Leaving %s@%s to legacy Airflow training: declared Hotvect version %s",
            algorithm.algorithm_name,
            algorithm.algorithm_version,
            definition.get("hotvect_version", "0.0"),
        )
        return
    definition = normalize_training_definition(definition)
    validate_generation_entry_points(definition)
    updates = definition.get("parameter_updates", {})
    if start is not None:
        generations = []
        for kind in ("snapshot", "patch"):
            if f"{kind}_interval" not in updates:
                continue
            interval = duration(updates[f"{kind}_interval"])
            for cutoff in scheduled_cutoffs(start, until, interval):
                generations.append(
                    source_inputs.selection(
                        definition,
                        cutoff,
                        artifact_type=kind,
                        base_training_cutoff_time=cutoff - interval if kind == "patch" else None,
                    )
                )
    elif latest_only:

        @cache
        def published_snapshot():
            return parameter_store.latest_snapshot_cutoff(definition, until=until)

        generations = source_inputs.opportunities(
            definition, until=until, latest_only=True, published_snapshot=published_snapshot
        )
        if "patch_interval" in updates:
            [snapshot] = generations
            published = published_snapshot()
            if published != snapshot.training_cutoff_time:
                try:
                    source_inputs.validate_generation(definition, snapshot)
                    ready = True
                except CommittedSourceUnavailable:
                    ready = False
                if published is not None and (not ready or published > snapshot.training_cutoff_time):
                    generations = [source_inputs.selection(definition, published)]
            patches = source_inputs.patch_opportunities(
                definition,
                until=until,
                after=generations[0].training_cutoff_time,
            )
            if definition.get("patch_requires_parameter_history", False):
                published = parameter_store.published_cutoffs(definition)
                patches = [patch for patch in patches if patch.base_training_cutoff_time in published]
            generations = [*generations, *patches]
    else:
        generations = source_inputs.iter_opportunities(definition, until=until)
    for generation in generations:
        yield {
            "training_cutoff_time": generation.training_cutoff_time.isoformat(),
            "algorithm": f"{algorithm.algorithm_name}@{algorithm.algorithm_version}",
            **(
                {"base_training_cutoff_time": generation.base_training_cutoff_time.isoformat()}
                if generation.base_training_cutoff_time
                else {}
            ),
        }
