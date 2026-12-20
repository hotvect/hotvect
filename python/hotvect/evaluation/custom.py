"""Execute the prediction-file/metric-estimate contract in independent projects."""

from collections import defaultdict
from pathlib import Path

from hotvect.evaluation.configuration import EvaluatorDeclaration, validate_metric_name
from hotvect.python_project import prepare_external_python_project


def evaluate_custom_metrics(
    functions: list[EvaluatorDeclaration],
    projects: dict,
    prediction_path: Path,
    metadata_dir: Path,
    cache: Path,
    prepare_algorithm_project,
    run,
) -> tuple[dict, dict[str, EvaluatorDeclaration], dict]:
    grouped = defaultdict(list)
    for declaration in functions:
        grouped[declaration.project].append(declaration)
    result, definitions, provenance = {}, {}, {}
    for name, declarations in grouped.items():
        project = (
            prepare_algorithm_project()
            if name == "algorithm"
            else prepare_external_python_project(projects[name], cache, run)
        )
        if project is None:
            raise ValueError("Custom metrics require src/main/python packaged as python/ in the algorithm JAR")
        directory = metadata_dir / "python-projects" / name
        directory.mkdir(parents=True, exist_ok=True)
        by_evaluator = project.evaluate(declarations, prediction_path, directory, run)
        for declaration, estimates in zip(declarations, by_evaluator, strict=True):
            for metric, estimate in estimates.items():
                validate_metric_name(metric)
                if metric in result:
                    raise ValueError(f"Custom evaluators returned duplicate metric {metric!r}")
                result[metric] = estimate
                definitions[metric] = declaration
        provenance[name] = project.metadata()
    return result, definitions, provenance
