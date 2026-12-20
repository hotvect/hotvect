"""Run the algorithm's evaluation on saved predictions."""

import tempfile
from functools import partial
from pathlib import Path


def _standard_evaluation(*args, **kwargs):
    from hotvect.evaluation import evaluation

    return evaluation.standard_evaluation(*args, **kwargs)


def _real_numbers_reward_evaluation(*args, **kwargs):
    from hotvect.evaluation import evaluation

    return evaluation.real_numbers_reward_evaluation(*args, **kwargs)


EVALUATION_FUNCTIONS = {
    "standard_evaluation": _standard_evaluation,
    "real_numbers_reward_evaluation": _real_numbers_reward_evaluation,
}


def resolve_legacy_evaluation(definition, default):
    """Select the legacy evaluator and arguments used by definitions predating evaluation.functions."""
    legacy = definition.get("hotvect_execution_parameters", {}).get("evaluation_function")
    if legacy is None:
        return default, {}
    if "evaluation" in definition:
        raise ValueError("Declare evaluation or hotvect_execution_parameters.evaluation_function, not both")
    arguments = {}
    if isinstance(legacy, dict):
        name = legacy.get("name")
        if not name:
            raise ValueError("Algorithm definition evaluation_function is a dict but has no 'name'")
        arguments = legacy.get("arguments", {}) or {}
        if not isinstance(arguments, dict):
            raise ValueError("Algorithm definition evaluation_function.arguments must be a dict when provided")
    elif isinstance(legacy, str):
        name = legacy
    else:
        raise ValueError("Algorithm definition evaluation_function must be a string, a dict, or omitted")
    if not name:
        return default, arguments
    if name not in EVALUATION_FUNCTIONS:
        raise ValueError(f"Evaluation function '{name}' is not defined in the EVALUATION_FUNCTIONS dictionary")
    return EVALUATION_FUNCTIONS[name], arguments


def evaluate_saved_predictions(prediction_path: Path, definition: dict, algorithm_jar: Path) -> dict:
    from hotvect.evaluation.execution import evaluate_predictions
    from hotvect.python_project import prepare_python_project
    from hotvect.python_project_sources import run_project_command

    evaluator, arguments = resolve_legacy_evaluation(definition, _standard_evaluation)
    if "evaluation" not in definition:
        return evaluator(str(prediction_path), **arguments)
    with tempfile.TemporaryDirectory() as directory:
        work = Path(directory)
        cache = work / "projects"
        return evaluate_predictions(
            prediction_path,
            config=definition["evaluation"],
            metadata_dir=work,
            cache=cache,
            prepare_algorithm_project=partial(prepare_python_project, algorithm_jar, cache, run_project_command),
            run=run_project_command,
        )
