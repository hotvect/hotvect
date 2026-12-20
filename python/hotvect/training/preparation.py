"""Definition-driven preparation and readiness-based grouping.

The returned graph and job plans are serializable. Independent invocations may
produce equivalent outputs under distinct parameter IDs.
"""

import copy
import zipfile
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from hotvect.input_revisions import Generation, instant
from hotvect.parameter_store import ArtifactBinding, ParameterRequirement, ParameterStore, same_requirement
from hotvect.training.execution import TrainingJobPlan, parameter_requirement, scheduled_production, walk_pipeline


@dataclass
class PreparedNode:
    definition: dict[str, Any]
    children: dict[str, str]
    provider: str
    profile: dict[str, Any]
    generation: Generation
    scope: str = "private"
    package_training: bool = False


@dataclass
class Producer:
    occurrence: str
    aliases: list[str]
    output_target: bool


@dataclass
class PreparedTraining:
    training_cutoff_time: datetime
    parameter_store: str
    root: str
    nodes: dict[str, PreparedNode]
    producers: dict[str, Producer]
    producer_for: dict[str, str]
    bindings: dict[str, ArtifactBinding]
    data_environment: str
    blocked: dict[str, str] = field(default_factory=dict)

    def boundary(self, path=None) -> datetime:
        """The logical time frozen for an occurrence; a parameterless target has no nodes."""
        node = self.nodes.get(path or self.root)
        if node is None:
            return self.training_cutoff_time
        return node.generation.training_cutoff_time

    def target_spec(self, path=None):
        """Identify the requested target or a particular job's root."""
        path = path or self.root
        node = self.nodes.get(path)
        algorithm = f"{node.definition['algorithm_name']}@{node.definition['algorithm_version']}" if node else path
        result = {"algorithm": algorithm, "training_cutoff_time": self.boundary(path).isoformat()}
        if node is not None and node.generation.artifact_type == "patch":
            result["base_training_cutoff_time"] = node.generation.base_training_cutoff_time.isoformat()
        return result

    def matches(self, spec):
        """Compare a discovered target directly; algorithm versions identify immutable definitions."""
        if spec["algorithm"] != self.root:
            return False
        boundary = instant(spec["training_cutoff_time"])
        node = self.nodes.get(self.root)
        base = instant(spec["base_training_cutoff_time"]) if "base_training_cutoff_time" in spec else None
        return boundary == self.training_cutoff_time and (
            node is None
            or (boundary, base) == (node.generation.training_cutoff_time, node.generation.base_training_cutoff_time)
        )

    def producer_id(self, path: str) -> str:
        """Name production by where it happens: this target's cutoff and the occurrence path."""
        spec = self.target_spec()
        cutoff = spec["training_cutoff_time"]
        if "base_training_cutoff_time" in spec:
            cutoff += "~" + spec["base_training_cutoff_time"]
        return f"{cutoff}/{path}"

    def equivalent_producer(self, path: str) -> str | None:
        """An existing producer of the same parameters."""
        requirement = self.requirement(path)
        for key, producer in self.producers.items():
            other = producer.occurrence
            if same_requirement(self.requirement(other), requirement):
                return key
        return None

    def same_target(self, other):
        """Production plans and observed outputs do not change the logical target."""
        return (
            self.training_cutoff_time == other.training_cutoff_time
            and self.root == other.root
            and {path: (node.definition, node.generation) for path, node in self.nodes.items()}
            == {path: (node.definition, node.generation) for path, node in other.nodes.items()}
        )

    def requirement(self, path: str) -> ParameterRequirement:
        node = self.nodes[path]
        return ParameterRequirement(
            node.definition,
            node.generation.training_cutoff_time,
            {name: self.requirement(child) for name, child in node.children.items()},
            generation=node.generation,
        )

    def is_satisfied(self, path: str) -> bool:
        return any(path == bound or path.startswith(bound + "/") for bound in self.bindings)

    def is_complete(self) -> bool:
        """A parameterless target has nothing to publish."""
        return self.root not in self.nodes or self.is_satisfied(self.root)

    def has_parameter_source(self, path: str) -> bool:
        """A publication or authorized producer covers this occurrence."""
        return self.is_satisfied(path) or path in self.producer_for

    def is_target(self, path: str) -> bool:
        """Roots and shared dependencies are published as their own EMS targets."""
        return path == self.root or self.nodes[path].scope == "shared"

    def can_produce(self, path: str) -> bool:
        node = self.nodes[path]
        return path == self.root or node.scope != "shared"

    def completed(self, producer_id: str, binding: ArtifactBinding) -> None:
        for alias in self.producers[producer_id].aliases:
            self.bindings[alias] = binding

    def ready_jobs(
        self,
        *,
        ready_inputs: set[str],
        running: set[str],
        attempt_id: str,
    ) -> list[tuple[TrainingJobPlan, dict[str, str]]]:
        """Return disjoint job plans and producer-to-job-occurrence mappings.

        ready_inputs contains occurrence paths whose direct inputs (including
        required publication evaluation inputs) are ready. running includes
        producers with a recorded pending or running attempt.
        """
        pending = {
            key
            for key, producer in self.producers.items()
            if key not in running
            and not self.is_satisfied(producer.occurrence)
            and producer.occurrence not in self.blocked
        }
        consumers: dict[str, set[str]] = {key: set() for key in self.producers}
        for key, producer in self.producers.items():
            if self.is_satisfied(producer.occurrence):
                continue
            for child in self.nodes[producer.occurrence].children.values():
                if child in self.producer_for and not self.is_satisfied(child):
                    consumers[self.producer_for[child]].add(key)

        unfinished = {key for key, producer in self.producers.items() if not self.is_satisfied(producer.occurrence)}
        mandatory = {key: {key} for key in unfinished}
        for key in unfinished:
            for child in self.nodes[self.producers[key].occurrence].children.values():
                child_key = self.producer_for.get(child)
                if child_key not in unfinished or not self.nodes[child].package_training:
                    continue
                if not self._can_group(key, child_key):
                    raise ValueError("Package training requires one compatible provider and execution profile")
                union = mandatory[key] | mandatory[child_key]
                for member in union:
                    mandatory[member] = union

        def expand(key: str) -> set[str] | None:
            group = set(mandatory[key])
            if not group <= pending:
                return None
            if any(not (set(self.producers[item].aliases) & ready_inputs) for item in group):
                return None
            for member in sorted(group):
                for child_path in self.nodes[self.producers[member].occurrence].children.values():
                    if child_path in self.bindings:
                        continue
                    child_key = self.producer_for.get(child_path)
                    if child_key in group:
                        continue
                    if child_key not in pending:
                        return None
                    if len(consumers[child_key]) > 1 and self.nodes[child_path].generation.inputs:
                        return None
                    if not self._can_group(member, child_key):
                        return None
                    extension = expand(child_key)
                    if extension is None:
                        return None
                    group |= extension
            return group

        def depth(key):
            children = {
                self.producer_for[path]
                for path in self.nodes[self.producers[key].occurrence].children.values()
                if path in self.producer_for and path not in self.bindings
            }
            return 1 + max((depth(child) for child in children), default=0)

        jobs = []
        selected = set()
        for key in sorted(pending, key=lambda item: (-depth(item), item)):
            if key in selected:
                continue
            path = self.producers[key].occurrence
            if not self.nodes[path].generation.inputs and not self.is_target(path):
                continue  # Input-free private nodes are packaged by their parent, without a separate job.
            group = expand(key)
            if group is None or group & selected:
                continue
            roots = [item for item in group if not (consumers[item] & group)]
            if len(roots) != 1:
                raise ValueError("A grouped invocation must have one connected root")
            root = self.producers[roots[0]].occurrence
            plan, mapping = self._job_plan(root, group, consumers, attempt_id)
            jobs.append((plan, mapping))
            selected |= group
        return jobs

    def _can_group(self, left: str, right: str) -> bool:
        a = self.nodes[self.producers[left].occurrence]
        b = self.nodes[self.producers[right].occurrence]
        return (
            a.provider == b.provider
            and a.profile == b.profile
            and a.generation.training_cutoff_time == b.generation.training_cutoff_time
        )

    def _job_plan(self, root, group, consumers, attempt_id):
        permissions = {}
        mapping = {}

        def include(path, covered=False):
            node = self.nodes[path]
            if not covered:
                if path in self.bindings:
                    covered = True
                else:
                    key = self.producer_for[path]
                    if key not in group:
                        raise ValueError(f"Unresolved external producer for {path}")
                    if key in mapping:
                        return  # The worker reuses the first occurrence of this producer.
                    mapping[key] = path
                    producer = self.producers[key]
                    permissions[path] = producer.output_target or node.scope == "shared" or bool(consumers[key] - group)
            for child in node.children.values():
                include(child, covered)

        include(root)
        generations = {path: node.generation for path, node in self.nodes.items()}
        return self.job_plan(root, scheduled_production(attempt_id, permissions, generations)), mapping

    def job_plan(self, root, produce):
        """Send permitted production, never scheduler-selected child parameter IDs."""
        nodes = {path: node for path, node in self.nodes.items() if path == root or path.startswith(root + "/")}
        return TrainingJobPlan(
            root,
            self.training_cutoff_time,
            self.parameter_store,
            {path: copy.deepcopy(node.definition) for path, node in nodes.items()},
            produce,
            self.data_environment,
            {path: node.generation for path, node in nodes.items()},
            {
                f"{node.definition['algorithm_name']}@{node.definition['algorithm_version']}": node.provider
                for node in nodes.values()
                if node.scope == "shared"
            },
        )


def prepare(
    pipeline,
    *,
    store: ParameterStore,
    providers: dict[str, str],
    profiles: dict[str, dict[str, Any]],
    generations: dict[str, Generation],
    initial_training: bool = False,
) -> PreparedTraining:
    """Inspect a frozen target pipeline and resolve its permitted production.

    Providers and resource profiles are deployment selections. Child-specific selections use exact algorithm IDs;
    otherwise children inherit the declaring target's provider/profile.
    """
    nodes = {}
    requirements = {}
    package_paths = set()
    root = pipeline.algorithm_id_slug()
    occurrences = dict(walk_pipeline(pipeline))
    for path, node in occurrences.items():
        if path not in generations:
            raise ValueError(f"Scheduled target requires definition-owned input windows: {path}")
        node.input_generation = generations[path]
    for path, node in occurrences.items():
        node.validate_shared_composition()
        definition = copy.deepcopy(node.algorithm_definition)
        if definition.get("hotvect_execution_parameters", {}).get("with_parameter"):
            raise ValueError("Preparation cannot be combined with definition-based with_parameter")
        declarations = definition.get("dependencies", {})
        if isinstance(declarations, dict):
            for name, declaration in declarations.items():
                if declaration.get("scope") == "slot" and name not in node.dependency_pipelines:
                    raise ValueError(f"Slot {path}/{name} requires concrete training bindings")
        scope = "private"
        package_training = False
        if path != root:
            parent, name = path.rsplit("/", 1)
            parent_node = occurrences[parent]
            declarations = parent_node.algorithm_definition.get("dependencies", {})
            if isinstance(declarations, dict):
                for reference, declaration in declarations.items():
                    if reference.split("@", 1)[0] == name:
                        scope = declaration.get("scope", "private")
                        if "@" in reference and reference.split("@", 1)[1] != node.algorithm_version:
                            raise ValueError(f"Declared dependency version differs from its provider: {path}")
            elif any(
                "@" in item and item.split("@", 1)[0] == name and item.split("@", 1)[1] != node.algorithm_version
                for item in declarations
            ):
                raise ValueError(f"Declared dependency version differs from its provider: {path}")
        if scope == "shared":
            provider, profile = providers[node.algorithm_id_slug()], profiles[node.algorithm_id_slug()]
        else:
            provider = providers.get(node.algorithm_id_slug(), providers[root])
            profile = profiles.get(node.algorithm_id_slug(), profiles[root])
        if initial_training and scope != "shared" and (path == root or parent in package_paths):
            package_paths.add(path)
            package_training = True
        requirements[path] = parameter_requirement(node)
        nodes[path] = PreparedNode(
            definition,
            {name: f"{path}/{name}" for name in node.dependency_pipelines},
            provider,
            copy.deepcopy(profile),
            generations[path],
            scope,
            package_training,
        )
    preparation = PreparedTraining(
        pipeline.training_cutoff_time,
        store.prefix,
        root,
        nodes,
        {},
        {},
        {},
        pipeline.data_environment,
    )

    def resolve(path):
        binding = None
        try:
            binding = store.resolve(requirements[path])
        except (ValueError, zipfile.BadZipFile) as error:
            if not preparation.can_produce(path):
                raise  # Invalid is not an external dependency still waiting for publication.
            # A corrupt publication blocks this target, not recovery of
            # unrelated jobs. It must never be treated as a parameter miss.
            preparation.blocked[path] = f"Invalid published parameter for {path}: {error}"
        if binding is not None:
            preparation.bindings[path] = binding
            return
        if not preparation.can_produce(path):
            return
        for child in nodes[path].children.values():
            resolve(child)

    incoherent = False
    try:
        selection = store.resolve_graph(
            root,
            requirements[root],
            produce={path: None for path in nodes if preparation.can_produce(path)},
            rebuild=set(),
        )
    except (ValueError, zipfile.BadZipFile):
        resolve(root)
        if not preparation.blocked:
            raise
    else:
        if selection is None:
            resolve(root)
            incoherent = True
        else:
            preparation.bindings.update(selection[0])

    def build(path):
        if path in preparation.blocked:
            return ["blocked", path]
        if path in preparation.bindings:
            return ["artifact", preparation.bindings[path]]
        if path in preparation.producer_for:
            return ["producer", preparation.producer_for[path]]
        node = nodes[path]
        if not preparation.can_produce(path):
            preparation.blocked[path] = "No suitable published parameter for shared dependency"
            return ["blocked", path]
        for child in node.children.values():
            build(child)
        if any(child in preparation.blocked for child in node.children.values()):
            preparation.blocked[path] = "A required dependency is blocked"
        key = preparation.equivalent_producer(path) or preparation.producer_id(path)
        preparation.producer_for[path] = key
        if key in preparation.producers:
            producer = preparation.producers[key]
            producer.aliases.append(path)
            producer.output_target |= preparation.is_target(path)
        else:
            preparation.producers[key] = Producer(path, [path], preparation.is_target(path))
        return ["producer", key]

    build(root)
    if incoherent and root not in preparation.blocked:
        preparation.blocked[root] = "No coherent published parameter graph"
    return preparation
