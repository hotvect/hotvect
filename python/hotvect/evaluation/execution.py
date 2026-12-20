"""Execute one explicit evaluator policy for any prediction-producing workflow."""

from pathlib import Path

from hotvect.evaluation.configuration import evaluation_definition_sha256, resolve_evaluation
from hotvect.evaluation.custom import evaluate_custom_metrics
from hotvect.evaluation.evaluation import standard_evaluation


def evaluate_predictions(
    prediction_path, *, config, metadata_dir, cache, prepare_algorithm_project, run, project_sources=None
) -> dict:
    selected, functions, arguments = resolve_evaluation(config)
    result = standard_evaluation(prediction_path, metric_names=selected, **arguments) if selected else {}
    definitions = {}
    if functions:
        sources = config.get("projects", {})
        if project_sources is not None:
            used = {entry.project for entry in functions if entry.project != "algorithm"}
            sources = {name: project_sources[sources[name]] for name in used}
        metrics, definitions, projects = evaluate_custom_metrics(
            functions, sources, Path(prediction_path), Path(metadata_dir), Path(cache), prepare_algorithm_project, run
        )
        if duplicates := selected.intersection(metrics):
            raise ValueError(f"Custom evaluators returned enabled standard metrics: {sorted(duplicates)}")
        result.update(metrics)
        result.pop("skipped", None)
        result["python_projects"] = projects
    result.setdefault("evaluation_policy", {})["metrics"] = config
    if selected or functions:
        result["evaluation_policy"]["definition_sha256"] = evaluation_definition_sha256(
            selected, definitions, arguments, result.get("python_projects", {})
        )
    return result
