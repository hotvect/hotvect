"""Worker-owned parameter discovery and permitted work for one training invocation."""

import copy
import posixpath
import stat
from dataclasses import asdict, dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

from hotvect.input_revisions import Generation, instant
from hotvect.parameter_store import (
    ArtifactBinding,
    ParameterRequirement,
    ParameterStore,
    bound_artifacts,
    make_parameter_id,
)
from hotvect.s3_utils import require_s3_uri
from hotvect.source_uri import file_path, resolved_source_uri, sagemaker_input_uri, source_uri, table_name
from hotvect.training.sources import CommittedInputs, input_channel_uri, snapshot_target
from hotvect.utils import generate_runid


def walk_pipeline(pipeline, path: str | None = None):
    path = path or pipeline.algorithm_id_slug()
    yield path, pipeline
    for name, child in pipeline.dependency_pipelines.items():
        yield from walk_pipeline(child, f"{path}/{name}")


def walk_private_pipeline(pipeline):
    yield pipeline
    for name, child in pipeline.dependency_pipelines.items():
        if name not in pipeline.shared_dependencies:
            yield from walk_private_pipeline(child)


def shared_pipeline_roots(pipeline):
    for node in walk_private_pipeline(pipeline):
        for name in sorted(node.shared_dependencies):
            yield node.dependency_pipelines[name]


def parameter_requirement(pipeline) -> ParameterRequirement:
    execution = pipeline.algorithm_pipeline_context.training_execution
    generation = (
        execution.generation(pipeline) if execution is not None else getattr(pipeline, "input_generation", None)
    )
    return ParameterRequirement(
        copy.deepcopy(pipeline.algorithm_definition),
        generation.training_cutoff_time if generation is not None else pipeline.training_cutoff_time,
        {name: parameter_requirement(child) for name, child in pipeline.dependency_pipelines.items()},
        generation=generation,
    )


def publication_target(definition) -> str:
    """Required work before publishing this definition's parameters."""
    if definition.get("snapshot_generator_factory_classname"):
        return "parameters"
    test_spec = definition.get("test_data_spec", {})
    has_test_data = test_spec.get("uri") or test_spec.get("data_prefix") or definition.get("test_data_prefix")
    return "evaluate" if has_test_data else "parameters"


def package_training_paths(pipeline):
    """Occurrences eligible to train in one explicit package invocation: the root and its private children.

    Shared children are trained only by their own targets.
    """
    paths = set()

    def include(node, path):
        paths.add(path)
        for name, child in node.dependency_pipelines.items():
            if name not in node.shared_dependencies:
                include(child, f"{path}/{name}")

    include(pipeline, pipeline.algorithm_id_slug())
    return paths


def input_generations(pipeline, boundary, sources, *, base_training_cutoff_time=None, training_paths=()):
    """Calculate requirements identically for ordinary training and scheduling, without data I/O."""
    nodes = dict(walk_pipeline(pipeline))
    cutoffs = {}
    generations = {}
    for path, node in nodes.items():
        cutoff = boundary
        if path != pipeline.algorithm_id_slug():
            parent = path.rsplit("/", 1)[0]
            cutoff = cutoffs[parent]
            if path not in training_paths and "parameter_updates" in node.algorithm_definition:
                cutoff = snapshot_target(node.algorithm_definition, cutoff)
        cutoffs[path] = cutoff
        specs = list(node.algorithm_definition.get("source_data", {}).values()) + [
            node.algorithm_definition.get("train_data_spec", {}),
            node.algorithm_definition.get("test_data_spec", {}),
        ]
        has_declared_windows = any(
            {"window", "lag", "partition_duration", "partition_interval", "read_by", "patch_window", "patch"}
            & spec.keys()
            or ("uri" in spec and {"partition", "readiness"} & spec.keys())
            for spec in specs
        )
        if "parameter_updates" not in node.algorithm_definition and not has_declared_windows:
            continue
        patch = path == pipeline.algorithm_id_slug() and base_training_cutoff_time is not None
        generations[path] = sources.selection(
            node.algorithm_definition,
            cutoff,
            artifact_type="patch" if patch else "snapshot",
            base_training_cutoff_time=base_training_cutoff_time if patch else None,
        )
    return generations


def scheduled_generations(pipeline, target, sources, *, initial_training=False):
    """Derive a scheduled invocation's windows from its definition and logical target."""
    boundary = instant(target["training_cutoff_time"])
    generations = input_generations(
        pipeline,
        boundary,
        sources,
        base_training_cutoff_time=(
            instant(target["base_training_cutoff_time"]) if "base_training_cutoff_time" in target else None
        ),
        training_paths=package_training_paths(pipeline) if initial_training else (),
    )
    for path, node in walk_pipeline(pipeline):
        if path not in generations and not node.should_train() and not node.algorithm_is_state:
            # Code-only nodes inherit the cutoff without requiring their own input windows.
            cutoff = (
                boundary
                if path == pipeline.algorithm_id_slug()
                else generations[path.rsplit("/", 1)[0]].training_cutoff_time
            )
            generations[path] = sources.selection(node.algorithm_definition, cutoff)
    return generations


def prepare_training(
    pipeline, store, *, boundary=None, shared_artifacts=None, publish=False, retrain=False, target=None
):
    """Build one ordinary invocation. External dependencies are resolved by the worker, never trained here."""
    boundary = boundary or pipeline.training_cutoff_time
    generations = input_generations(
        pipeline,
        boundary,
        CommittedInputs(store.client, data_environment=pipeline.data_environment),
        training_paths=package_training_paths(pipeline),
    )
    nodes = dict(walk_pipeline(pipeline))
    produce = {}
    for path, generation in generations.items():
        nodes[path].input_generation = generation

    training_paths = package_training_paths(pipeline)
    selection = store.resolve_graph(
        pipeline.algorithm_id_slug(),
        parameter_requirement(pipeline),
        produce={path: None for path in training_paths},
        rebuild={pipeline.algorithm_name} if retrain else set(),
    )
    if selection is None:
        external_requirements = ", ".join(
            f"{node.algorithm_id_slug()} at training_cutoff_time="
            f"{parameter_requirement(node).training_cutoff_time.isoformat()}"
            for node in shared_pipeline_roots(pipeline)
        )
        raise ValueError(
            f"No suitable published parameter for external dependency in {pipeline.algorithm_id_slug()}: "
            f"no coherent parameter graph; required shared parameters: {external_requirements}"
        )
    _, aliases, producing = selection
    external_aliases = set(aliases) - training_paths
    if external_aliases:
        raise ValueError(f"No suitable published parameter for external dependency: {sorted(external_aliases)}")
    for path in nodes:
        if path not in producing:
            continue
        output_boundary = generations[path].training_cutoff_time if path in generations else boundary
        parameter_id = make_parameter_id(output_boundary, generate_runid())
        publish_node = publish and path == pipeline.algorithm_id_slug()
        produce[path] = ProducedParameter(parameter_id, publish_node)

    plan = TrainingJobPlan(
        root=pipeline.algorithm_id_slug(),
        training_cutoff_time=boundary,
        parameter_store=store.prefix,
        definitions={path: copy.deepcopy(node.algorithm_definition) for path, node in nodes.items()},
        produce=produce,
        data_environment=pipeline.data_environment,
        generations=generations,
        shared_artifacts=shared_artifacts or {},
        rebuild=[pipeline.algorithm_id_slug()] if retrain else [],
        run_target=target,
    )
    if (
        publish
        and target is not None
        and publication_target(pipeline.algorithm_definition) == "evaluate"
        and target != "evaluate"
    ):
        raise ValueError("--publish requires the algorithm's configured training/evaluation target")
    return TrainingExecution(pipeline, plan, store)


@dataclass(frozen=True)
class ProducedParameter:
    parameter_id: str
    publish: bool


@dataclass(frozen=True)
class TrainingJobPlan:
    root: str
    training_cutoff_time: datetime
    parameter_store: str
    definitions: dict[str, dict[str, Any]]
    produce: dict[str, ProducedParameter]
    data_environment: str
    generations: dict[str, Generation] = field(default_factory=dict)
    shared_artifacts: dict[str, str] = field(default_factory=dict)
    rebuild: list[str] = field(default_factory=list)
    run_target: str | None = None
    initial_training: bool = False

    def to_dict(self) -> dict[str, Any]:
        result = asdict(self)
        result["training_cutoff_time"] = self.training_cutoff_time.isoformat()
        result["generations"] = {path: generation.to_dict() for path, generation in self.generations.items()}
        return result

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "TrainingJobPlan":
        data = copy.deepcopy(value)
        data["training_cutoff_time"] = instant(data["training_cutoff_time"])
        data["produce"] = {path: ProducedParameter(**item) for path, item in data["produce"].items()}
        data["generations"] = {path: Generation.from_dict(item) for path, item in data["generations"].items()}
        return cls(**data)

    def committed_input_channels(self, *, target=None):
        """One FastFile mount per source; the worker selects only frozen partitions."""
        generations = []
        static_uris = set()
        for path in self.produce:
            generation = self.generations.get(path)
            if generation is not None:
                generations.append(generation)
                static_uris.update(sagemaker_input_uri(uri, name) for name, uri in generation.static_inputs.items())
            else:
                for name, spec in self.definitions[path].get("source_data", {}).items():
                    if "uri" in spec:
                        uri = resolved_source_uri(spec, self.data_environment, name)
                        static_uris.add(sagemaker_input_uri(uri, name))
        if (
            (target or self.run_target) == "evaluate"
            and self.root in self.generations
            and self.root not in self.produce
        ):
            generation = self.generations[self.root]
            if "test" in generation.inputs:
                generations.append(replace(generation, inputs={"test": generation.inputs["test"]}))
        return generation_input_channels(generations, static_uris=static_uris)

    def target(self, path):
        if path == self.root and self.run_target is not None:
            return self.run_target
        return publication_target(self.definitions[path]) if path in self.produce else "parameters"

    def parameter_input_channels(self, client):
        """Mount the entire configured parameter store as one read-only channel."""
        uri = self.parameter_store.rstrip("/") + "/"
        bucket, prefix = require_s3_uri(uri)
        if not client.list_objects_v2(Bucket=bucket, Prefix=prefix, MaxKeys=1).get("Contents"):
            return []  # SageMaker cannot mount an empty prefix on the first run.
        return [
            {
                "ChannelName": "hotvect-parameters",
                "DataSource": {
                    "S3DataSource": {
                        "S3DataType": "S3Prefix",
                        "S3Uri": uri,
                        "S3DataDistributionType": "FullyReplicated",
                    }
                },
                "InputMode": "FastFile",
            }
        ]

    def mounted_parameter_store(self, client, mounts, root):
        """Link mounted productions into a local view that also accepts same-job outputs."""
        prefix = self.parameter_store.rstrip("/") + "/"
        mount = Path(mounts[prefix]) if prefix in mounts else None
        if mount is not None and not mount.is_dir():
            raise FileNotFoundError(f"Parameter input channel is not mounted: {prefix} at {mount}")
        identities = {
            (definition["algorithm_name"], definition["algorithm_version"]) for definition in self.definitions.values()
        }
        for name, version in sorted(identities):
            directory = root / name / version
            directory.mkdir(parents=True)
            if mount is None:
                continue
            try:
                productions = list((mount / name / version).iterdir())
            except FileNotFoundError:
                continue  # This algorithm/version has not published anything yet.
            for production in productions:
                if stat.S_ISDIR(production.stat().st_mode):
                    (directory / production.name).symlink_to(production.absolute(), target_is_directory=True)
        return ParameterStore(self.parameter_store, client=client, local_root=root)


def generation_input_channels(generations, *, static_uris=()):
    sources = {}
    for generation in generations:
        for window in generation.inputs.values():
            if not window.partitions:
                continue
            sagemaker_input_uri(window.source_uri, window.source)
            sources.setdefault(window.source_uri, set()).update(partition.data_uri for partition in window.partitions)
    channel_uris = set(static_uris) | {input_channel_uri(uris) for uris in sources.values()}
    return {f"hv-input-{index}": uri for index, uri in enumerate(sorted(channel_uris))}


def dependency_input_channels(dependencies, resolve_uri):
    """Keep v12 SageMaker channel names and narrowed mounts separate from source metadata."""
    channels = {}
    physical_uris = set()
    for dependency in dependencies:
        uri = resolve_uri(dependency)
        if uri is not None:
            sagemaker_input_uri(uri, dependency.data_prefix)
        if dependency.data_dates and all(isinstance(label, datetime) for label in dependency.data_dates):
            bucket, root = require_s3_uri(uri)
            paths = [root.rstrip("/") + "/" + label.strftime(dependency.partition) for label in dependency.data_dates]
            physical_uris.add(f"s3://{bucket}/{posixpath.commonpath(paths)}/")
        elif "uri" in dependency.additional_properties:
            physical_uris.add(uri)
        else:
            channels[dependency.data_prefix] = uri
    index = 0
    for uri in sorted(physical_uris):
        while f"hv-input-{index}" in channels:
            index += 1
        channels[f"hv-input-{index}"] = uri
        index += 1
    return channels


def _source_spec(pipeline, input_name):
    definition = pipeline.algorithm_definition
    return (
        definition["source_data"][input_name] if pipeline.algorithm_is_state else definition[f"{input_name}_data_spec"]
    )


def _local_source_root(pipeline, input_name, uri):
    if uri.startswith("file:"):
        return file_path(uri)
    context = pipeline.algorithm_pipeline_context
    base_path = (
        context.state_source_base_path or context.data_base_path
        if pipeline.algorithm_is_state
        else context.data_base_path
    )
    return Path(base_path) / _source_spec(pipeline, input_name).get("data_prefix", input_name)


def _mounted_channel(mounts, data_uri):
    return max((uri for uri in mounts if data_uri.startswith(uri)), key=len)


def input_window_paths(window, local_root, mounts, *, require_marker=True):
    """Resolve exactly the committed partitions selected by an input window."""
    source_uri(window.source_uri)
    if window.source_uri.startswith("table:"):
        raise ValueError(f"Input {window.source} requires a Spark table reader: {window.source_uri}")
    if mounts is not None:
        sagemaker_input_uri(window.source_uri, window.source)
    result = []
    for partition in window.partitions:
        if not partition.data_uri.startswith(window.source_uri):
            raise ValueError(f"Partition {partition.data_uri} is outside source {window.source_uri}")
        if window.source_uri.startswith("file:"):
            directory = file_path(partition.data_uri)
        elif mounts is None:
            directory = local_root / partition.data_uri[len(window.source_uri) :]
        else:
            uri = _mounted_channel(mounts, partition.data_uri)
            directory = Path(mounts[uri]) / partition.data_uri[len(uri) :]
        if not directory.is_dir():
            raise ValueError(f"Committed input is not mounted: {partition.source}/{partition.label.isoformat()}")
        if require_marker and not (directory / "_SUCCESS").is_file():
            raise ValueError(f"Committed input marker is not mounted: {partition.data_uri}")
        result.append(str(directory))
    return result


def generation_data_paths(pipeline, generation, input_name):
    context = pipeline.algorithm_pipeline_context
    return input_window_paths(
        generation.inputs[input_name],
        (
            _local_source_root(pipeline, input_name, generation.inputs[input_name].source_uri)
            if context.input_data_channels is None
            else None
        ),
        context.input_data_channels,
        # A readiness provider, not a _SUCCESS marker, commits these partitions.
        require_marker=_source_spec(pipeline, input_name).get("readiness") is None,
    )


def generation_source_data(pipeline, generation, input_name):
    """Resolve the selected intervals for the JVM generator, retaining physical paths only for files."""
    window = generation.inputs[input_name]
    spec = pipeline.algorithm_definition["source_data"][input_name]
    selection = [{"start": partition.label.isoformat()} for partition in window.partitions]
    if window.source_uri.startswith("table:"):
        return {
            "table": table_name(window.source_uri),
            "partition_duration": spec["partition_duration"],
            "partitions": selection,
        }

    mounts = pipeline.algorithm_pipeline_context.input_data_channels
    paths = generation_data_paths(pipeline, generation, input_name)
    root = (
        _local_source_root(pipeline, input_name, window.source_uri)
        if mounts is None
        else Path(mounts[_mounted_channel(mounts, window.partitions[0].data_uri)])
    )
    for entry, path in zip(selection, paths, strict=True):
        entry["path"] = path
    return {"root": str(root), "partition_duration": spec["partition_duration"], "partitions": selection}


def scheduled_production(job_name, permissions, generations):
    """Derive distinct output IDs from the job name; no saved allocation table."""
    outputs = {}
    for index, (path, publish) in enumerate(sorted(permissions.items())):
        boundary = generations[path].training_cutoff_time
        outputs[path] = ProducedParameter(make_parameter_id(boundary, f"{job_name}-{index}"), publish)
    return outputs


def rebuild_scheduled_plan(origin, parameters, job_name, sources):
    """Reconstruct definitions and windows; only production choices come from the invocation."""
    target = parameters["schedule_target"]
    if origin.algorithm_id_slug() != target["algorithm"]:
        raise ValueError("Scheduled target differs from its versioned algorithm package")
    root = parameters["training_root"]
    generations = scheduled_generations(origin, target, sources, initial_training=parameters["initial_training"])
    pipeline = dict(walk_pipeline(origin))[root]
    nodes = dict(walk_pipeline(pipeline, root))
    shared = {
        child.algorithm_id_slug()
        for path, node in walk_pipeline(origin)
        for name, child in node.dependency_pipelines.items()
        if name in node.shared_dependencies and f"{path}/{name}" in nodes
    }
    plan = TrainingJobPlan(
        root=root,
        training_cutoff_time=origin.training_cutoff_time,
        parameter_store=parameters["parameter_store"],
        definitions={path: copy.deepcopy(node.algorithm_definition) for path, node in nodes.items()},
        produce=scheduled_production(job_name, parameters["produce"], generations),
        data_environment=origin.data_environment,
        generations={path: generation for path, generation in generations.items() if path in nodes},
        shared_artifacts={identity: parameters["shared_algorithm_jar_s3_uris"][identity] for identity in shared},
        initial_training=parameters["initial_training"],
    )
    return pipeline, plan


class TrainingExecution:
    def __init__(
        self,
        pipeline,
        plan: TrainingJobPlan,
        store: ParameterStore,
        *,
        register_output=None,
    ):
        self.plan = plan
        self.store = store
        self.register_output = register_output
        self.pipelines = dict(walk_pipeline(pipeline, plan.root))
        self.paths = {id(node): path for path, node in self.pipelines.items()}
        self.outputs: dict[str, ArtifactBinding] = {}
        self.bindings: dict[str, ArtifactBinding] = {}
        self.aliases: dict[str, str] = {}
        self.finished: set[str] = set()
        self.prepared = False
        self.replay_snapshots = {}
        self._validate(pipeline)
        for path, node in self.pipelines.items():
            if path in plan.produce and path in plan.generations:
                plan.generations[path].require_complete()
            node.algorithm_pipeline_context = node.algorithm_pipeline_context._replace(training_execution=self)
            if path in plan.produce:
                node.parameter_version = plan.produce[path].parameter_id
        pipeline._set_parameter_source_root(f"{pipeline.output_path()}.parameters", owns_root=True)

    def prepare(self):
        """Resolve once at worker startup; submission and scheduling never pin child ZIPs."""
        if self.prepared:
            return
        rebuild_namespaces = {self.pipelines[path].algorithm_name for path in self.plan.rebuild}
        selection = self.store.resolve_graph(
            self.plan.root,
            parameter_requirement(self.pipelines[self.plan.root]),
            produce={path: output.parameter_id for path, output in self.plan.produce.items()},
            rebuild=rebuild_namespaces,
        )
        if selection is None:
            raise ValueError(
                f"No coherent published parameter graph for {self.plan.root}; "
                "a required parameter is unavailable and this job may not train it without production permission"
            )
        self.bindings, self.aliases, _ = selection
        for path, binding in self.bindings.items():
            self.pipelines[path].parameter_version = binding.parameter_id
        for path, owner in self.aliases.items():
            self.pipelines[path].parameter_version = self.pipelines[owner].parameter_version
        self.prepared = True

    def reuses(self, pipeline):
        path = self.paths[id(pipeline)]
        return (
            path not in self.plan.produce
            or path in self.aliases
            or any(path == bound or path.startswith(bound + "/") for bound in self.bindings)
        )

    def reuse_produced(self, pipeline):
        path = self.paths[id(pipeline)]
        if path not in self.aliases:
            return False
        owner = self.aliases[path]
        if owner not in self.finished:
            raise ValueError(f"Shared production has not completed: {owner}")
        pipeline._set_parameter_source_root(self.pipelines[owner].parameter_source_path(), owns_root=False)
        return True

    def _validate(self, root):
        plan = self.plan
        # Split jobs retain the original occurrence path; identity comes from
        # the frozen definition, not from that path's final component.
        if plan.root not in plan.definitions:
            raise ValueError("Execution plan has no root definition")
        if root.algorithm_id_slug() != (
            f"{plan.definitions[plan.root]['algorithm_name']}@{plan.definitions[plan.root]['algorithm_version']}"
        ):
            raise ValueError("Execution plan root does not match the pipeline")
        if set(plan.definitions) != set(self.pipelines):
            raise ValueError("Execution plan definitions do not match the complete pipeline graph")
        for node in self.pipelines.values():
            if node.algorithm_definition.get("hotvect_execution_parameters", {}).get("with_parameter"):
                raise ValueError("An execution plan cannot be combined with definition-based with_parameter")

    def generation(self, pipeline) -> Generation | None:
        return self.plan.generations.get(self.paths[id(pipeline)])

    def replay_snapshot(self, child, consumer) -> Path:
        """Localize one shared history for the requests in the consumer's input windows."""
        key = self.paths[id(consumer)], child.algorithm_id_slug()
        if key not in self.replay_snapshots:
            self.replay_snapshots[key] = self.store.localize_replay_history(
                child.algorithm_definition,
                end=max(window.end for window in self.generation(consumer).inputs.values()),
                destination=Path(consumer.cache_path()) / "replay",
            )
        return self.replay_snapshots[key]

    def binding(self, pipeline) -> ArtifactBinding | None:
        return self.bindings.get(self.paths[id(pipeline)])

    def selected_parameter(self, child, consumer) -> Path:
        """Pin the resolved production; it precedes the consumer's held-out window end, so history contains it."""
        snapshot = self.replay_snapshot(child, consumer)
        filename = posixpath.basename(self.store.uri_for(parameter_requirement(child), child.parameter_version))
        return snapshot.parent.parent / child.parameter_version / filename

    def target(self, pipeline) -> str:
        if self.paths[id(pipeline)] == self.plan.root and self.plan.run_target is not None:
            return self.plan.run_target
        if self.reuses(pipeline):
            return "parameters"
        return self.plan.target(self.paths[id(pipeline)])

    def binding_result(self, pipeline, binding: ArtifactBinding) -> dict[str, Any]:
        return {
            **binding.to_dict(),
            "uri": self.store.uri_for(parameter_requirement(pipeline), binding.parameter_id),
        }

    def published_results(self) -> dict[str, dict[str, Any]]:
        return {path: self.binding_result(self.pipelines[path], binding) for path, binding in self.outputs.items()}

    def import_binding(self, pipeline) -> dict[str, Any]:
        binding = self.binding(pipeline)
        if binding is None:
            raise ValueError("Cannot import parameters for an owned producer")
        result = self._import(pipeline, binding)
        result["skipped"] = "Reused a compatible published parameter"
        result["binding"] = self.binding_result(pipeline, binding)
        return result

    def _import(self, pipeline, binding: ArtifactBinding) -> dict[str, Any]:
        """Localize and load one bound parameter and its shared children recursively."""
        requirement = parameter_requirement(pipeline)
        destination = self.store.localize(requirement, binding, Path(pipeline.cache_path()) / "bound.parameters.zip")
        result = pipeline._prepare_parameter_source_from_archive(
            is_encode=False,
            parameter_archive_path=str(destination),
            namespaces=set(requirement.bundled_namespaces()),
        )
        for child in shared_pipeline_roots(pipeline):
            self._import(child, binding.child(parameter_requirement(child)))
        for node in walk_private_pipeline(pipeline):
            node._validate_parameter_source_artifacts(is_encode=False)
        return result

    def complete(self, pipeline, result: dict[str, Any]) -> None:
        path = self.paths[id(pipeline)]
        self.finished.add(path)
        produced = self.plan.produce.get(path)
        if path == self.plan.root and self.binding(pipeline) is not None:
            self.outputs[path] = self.binding(pipeline)
            result["reused_parameter"] = self.binding_result(pipeline, self.binding(pipeline))
        if (
            self.store.local_root is not None
            and self.store.bucket is not None
            and produced is not None
            and not self.reuses(pipeline)
            and "patch_interval" in pipeline.algorithm_definition.get("parameter_updates", {})
        ):
            archive_path = Path(pipeline.materialize_predict_parameter_package())
            uri = self.store.uri_for(parameter_requirement(pipeline), pipeline.parameter_version)
            local = self.store.local_root / uri[len(self.store.prefix) :]
            local.parent.mkdir(parents=True)
            local.symlink_to(archive_path.absolute())
        if produced is None or not produced.publish:
            binding = self.binding(pipeline)
            if binding is not None and (
                path == self.plan.root
                or path.rsplit("/", 1)[1] in self.pipelines[path.rsplit("/", 1)[0]].shared_dependencies
            ):
                self._register(pipeline, binding)
            return
        if path in self.aliases:
            self.outputs[path] = self.outputs[self.aliases[path]]
            return
        binding = self.binding(pipeline)
        if binding is not None:
            self.outputs[path] = binding
            for child_path, child_output in self.plan.produce.items():
                if child_output.publish and child_path.startswith(path + "/"):
                    self.outputs[child_path] = binding.child(parameter_requirement(self.pipelines[child_path]))
            result["reused_parameter"] = self.binding_result(pipeline, binding)
            self._register(pipeline, binding)
            return
        if publication_target(pipeline.algorithm_definition) == "evaluate" and result["run_target"] != "evaluate":
            raise ValueError("Cannot publish parameters without the algorithm's configured training/evaluation target")
        archive_path = Path(pipeline.materialize_predict_parameter_package())
        binding = self.store.publish(archive_path, parameter_requirement(pipeline))
        self.outputs[path] = binding
        result["published_parameter"] = self.binding_result(pipeline, binding)
        self._register(pipeline, binding)

    def _register(self, pipeline, binding):
        if self.register_output is None:
            return
        # Register shared outputs even when an existing parent covers their reuse.
        for requirement, selected in reversed(list(bound_artifacts(parameter_requirement(pipeline), binding))):
            self.register_output(requirement, selected, self.store.uri_for(requirement, selected.parameter_id))
