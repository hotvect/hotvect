"""Subprocess entry point. Keep stdlib-only: this runs in the algorithm's environment."""

import importlib.util
import json
import math
import sys
from pathlib import Path


def validate_estimate(name: str, estimate: dict) -> None:
    if "value" not in estimate or set(estimate) - {"value", "ci95_lower", "ci95_upper"}:
        raise ValueError(f"Metric {name} must return {{'value': number}} with optional ci95_lower/ci95_upper")
    if ("ci95_lower" in estimate) != ("ci95_upper" in estimate):
        raise ValueError(f"Metric {name} must supply both confidence interval bounds")
    for key, value in estimate.items():
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError(f"Metric {name}.{key} must be a finite JSON number, got {value!r}")
    if "ci95_lower" in estimate and not estimate["ci95_lower"] <= estimate["value"] <= estimate["ci95_upper"]:
        raise ValueError(f"Metric {name} confidence interval must contain its value")


def named_estimates(function: str, returned: object) -> dict:
    if not isinstance(returned, dict) or not returned:
        raise ValueError(f"Evaluator {function} must return a non-empty dictionary of named estimates")

    estimates = {}
    for name, estimate in returned.items():
        if not isinstance(name, str):
            raise ValueError(f"Evaluator {function} returned a non-string metric name: {name!r}")
        if not isinstance(estimate, dict):
            raise ValueError(f"Evaluator {function} must return {{metric_name: {{'value': number}}}}")
        validate_estimate(name, estimate)
        # Snapshot before the evaluator can reuse this dictionary on its next call.
        estimates[name] = dict(estimate)
    return estimates


def main(request_path: str, response_path: str) -> None:
    request = json.loads(Path(request_path).read_text())
    project = Path(request["project_path"])
    prediction_path = Path(request["prediction_path"])
    # Explicitly allow this project, without inheriting the orchestrator's imports.
    sys.path.insert(0, str(project))
    result = []
    modules = {}
    for declaration in request["functions"]:
        filename, function_name = declaration["function"].split(":")
        source = project / filename
        if source not in modules:
            spec = importlib.util.spec_from_file_location(f"_hotvect_metric_{len(modules)}", source)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            modules[source] = module
        function = getattr(modules[source], function_name)
        returned = function(prediction_path, **declaration.get("arguments", {}))
        result.append(named_estimates(declaration["function"], returned))
    Path(response_path).write_text(json.dumps(result, allow_nan=False))


if __name__ == "__main__":
    main(*sys.argv[1:])
