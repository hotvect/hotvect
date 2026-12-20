"""Definition-driven generation identity and readiness."""

from dataclasses import dataclass, field

from hotvect.parameter_store import ParameterHistoryUnavailable
from hotvect.training.sources import CommittedSourceUnavailable


@dataclass
class InputReadiness:
    ready: set[str] = field(default_factory=set)
    blocked: dict[str, str] = field(default_factory=dict)


def observe_ready_inputs(preparation, *, source_inputs, parameter_store):
    """Check committed inputs and required parameter history of unsatisfied, locally authorized producers."""
    result = InputReadiness()
    for path, node in preparation.nodes.items():
        if preparation.is_satisfied(path) or path not in preparation.producer_for:
            continue
        try:
            source_inputs.validate_generation(node.definition, node.generation)
            for child_path, child in preparation.nodes.items():
                if (
                    not child_path.startswith(path + "/")
                    or child.scope != "shared"
                    or "patch_interval" not in child.definition.get("parameter_updates", {})
                ):
                    continue
                for window in node.generation.inputs.values():
                    if window.start == window.end:
                        continue
                    parameter_store.require_replay_coverage(
                        child.definition,
                        start=window.start,
                        end=window.end,
                    )
        except (CommittedSourceUnavailable, ParameterHistoryUnavailable) as error:
            result.blocked[path] = str(error)
            continue
        result.ready.add(path)
    return result
