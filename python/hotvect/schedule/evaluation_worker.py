"""One SageMaker worker replays and evaluates every covered selection for a slot period."""

import gzip
import json
import logging
import subprocess
import tempfile
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path

import boto3
import orjson
from jsonpointer import JsonPointer

from hotvect.evaluation.execution import evaluate_predictions
from hotvect.input_revisions import instant
from hotvect.offline.task import EmsHistorySource
from hotvect.s3_utils import download_s3_file, join_s3_uri, require_s3_uri, upload_file_to_s3
from hotvect.schedule.slots import SlotEvaluationTarget
from hotvect.text_data_files import list_text_data_files
from hotvect.training.sources import input_channel_uri

logger = logging.getLogger(__name__)


def _selection_key(value: dict) -> bytes:
    return orjson.dumps(value, option=orjson.OPT_SORT_KEYS)


def evaluate_replayed_predictions(
    prediction_dir: Path, coverage: dict, group_dir: Path, *, evaluation: dict, project_sources: dict
) -> tuple[list[dict], list[dict]]:
    """Evaluate exact compositions and root algorithms over the same prediction files."""

    def run(cmd, **kwargs):
        subprocess.run(cmd, check=True, **kwargs)

    def evaluate(path):
        return evaluate_predictions(
            path,
            config=evaluation,
            metadata_dir=group_dir / "metadata" / path.name,
            cache=group_dir / ".python-projects",
            prepare_algorithm_project=None,
            run=run,
            project_sources=project_sources,
        )

    compositions = coverage["compositions"]
    group_dir.mkdir(parents=True, exist_ok=True)
    indexes = {_selection_key(composition["selection"]): index for index, composition in enumerate(compositions)}
    algorithms = {}
    paths = []
    for index, composition in enumerate(compositions):
        identity = composition["selection"]["runtimeId"]["algorithm"]["hyperparameterizedAlgorithmId"]["algorithmId"]
        key = (identity["algorithmName"], identity["algorithmVersion"])
        indexes_for_algorithm = algorithms.setdefault(key, [])
        indexes_for_algorithm.append(index)
        directory = group_dir / f"algorithm-{indexes_for_algorithm[0]:05d}"
        directory.mkdir(exist_ok=True)
        paths.append(directory / f"composition-{index:05d}.jsonl")
    counts = [0] * len(compositions)
    with ExitStack() as stack:
        writers = [stack.enter_context(path.open("wb")) for path in paths]
        for path in list_text_data_files(prediction_dir):
            with path.open("rb") as source:
                for line in source:
                    index = indexes[_selection_key(orjson.loads(line)["replayed_selection"])]
                    writers[index].write(line)
                    counts[index] += 1
    for path, count in zip(paths, counts):
        if not count:
            path.unlink()
    selections = [
        {**composition, "evaluation": evaluate(paths[index]) if counts[index] else None}
        for index, composition in enumerate(compositions)
    ]
    summaries = []
    for (name, version), members in algorithms.items():
        populated = [index for index in members if counts[index]]
        if not populated:
            continue
        # Reuse singleton results. Otherwise recompute from predictions, never average AUCs or intervals.
        metrics = (
            selections[populated[0]]["evaluation"] if len(populated) == 1 else evaluate(paths[populated[0]].parent)
        )
        summaries.append({"algorithm_name": name, "algorithm_version": version, "evaluate": metrics})
    return selections, summaries


def mounted_request_window(target: SlotEvaluationTarget, mount: Path, scratch: Path) -> Path:
    """Expose only the frozen request partitions from the FastFile channel."""
    if not mount.is_dir():
        raise ValueError(f"Slot evaluation request channel is missing: {mount}")
    window = target.request_window()
    channel_uri = input_channel_uri(tuple(item.data_uri for item in window.partitions))
    selected = scratch / "requests"
    selected.mkdir()
    for index, partition in enumerate(window.partitions):
        relative = partition.data_uri[len(channel_uri) :].strip("/")
        directory = mount / relative
        if not (directory / "_SUCCESS").is_file():
            raise ValueError(f"Committed request partition is not mounted: {partition.data_uri}")
        (selected / f"partition-{index:06d}").symlink_to(directory, target_is_directory=True)
    return selected


def empty_history_coverage(source_dir, slot, debug_pointer):
    """Score coverage once even when the slot had no configuration in this period."""
    missing = unprepared = 0
    pointer = JsonPointer(debug_pointer)
    for partition in sorted(source_dir.iterdir()):
        for path in list_text_data_files(partition):
            opener = gzip.open if path.name.endswith(".gz") else open
            with opener(path, "rb") as source:
                for line in source:
                    debug = pointer.resolve(orjson.loads(line), default=None)
                    if isinstance(debug, str):
                        debug = orjson.loads(debug)
                    selection = debug.get("__serving_selection") if debug is not None else None
                    if selection is None:
                        missing += 1
                    elif selection["rootSlot"] != slot:
                        raise ValueError("Recorded selection belongs to a different root slot")
                    else:
                        unprepared += 1
    return {
        "input_record_count": missing + unprepared,
        "selected_record_count": 0,
        "skipped_record_count": missing + unprepared,
        "skip_reasons": {"missing_selection": missing, "unprepared_selection": unprepared},
        "estimated_selection_record_count": 0,
        "decoder_filtered_record_count": 0,
        "retained_example_count": 0,
        "compositions": [],
    }


def run_slot_evaluation_from_sagemaker_env() -> None:
    """Dispatch the distinct slot-evaluation invocation from the SageMaker entrypoint."""
    from sagemaker_training.environment import Environment

    from hotvect.sagemaker.tasks import OneShotTaskRequest, _run_task

    env = Environment()
    target = SlotEvaluationTarget.from_dict(env.hyperparameters["slot_evaluation_target"])
    metadata_uri = env.hyperparameters["s3_uri_metadata"]
    request_mount = Path(env.input_dir) / "data" / "requests"
    s3 = boto3.client("s3")
    metadata_dir = Path(env.output_data_dir) / "slot-evaluation-metadata"
    output_dir = Path(env.output_data_dir) / "slot-evaluation-output"
    metadata_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="hotvect-slot-evaluation-") as temporary:
        scratch = Path(temporary)
        source_dir = mounted_request_window(target, request_mount, scratch)
        history_path = scratch / "history.json"
        download_s3_file(target.history_uri, history_path, s3)
        history = json.loads(history_path.read_bytes())
        window = target.request_window()
        if (
            history["root_slot"] != target.slot
            or instant(history["from"]) > window.start
            or instant(history["through"]) < window.end
        ):
            raise ValueError("EMS history does not cover the requested slot and period")
        history["periods"] = [
            period
            for period in history["periods"]
            if instant(period["from"]) < window.end and instant(period["through"]) > window.start
        ]
        history_path.write_text(json.dumps(history))
        try:
            if history["periods"]:
                domain_jars = []
                for index, uri in enumerate(target.domain_model_jar_s3_uris):
                    local = scratch / f"domain-{index}.jar"
                    download_s3_file(uri, local, s3)
                    domain_jars.append(local)

                request = OneShotTaskRequest(
                    task="predict",
                    source_dir=source_dir,
                    metadata_dir=metadata_dir,
                    output_dir=output_dir,
                    task_output_s3_uri=None,
                    samples=None,
                    target_rps=None,
                    target_throughput_fraction=None,
                    algorithm_source=EmsHistorySource(
                        target.slot,
                        history_path,
                        target.request_data_spec["request_time_json_pointer"],
                        tuple(domain_jars),
                        debug_data_json_pointer=target.request_data_spec.get("debug_data_json_pointer", ""),
                        assignment_key_json_pointer=target.request_data_spec.get("assignment_key_json_pointer"),
                    ),
                    unordered=True,
                )
                prediction_metadata = _run_task(request)
                coverage = prediction_metadata["serving_selection_replay"]
                selections, summaries = evaluate_replayed_predictions(
                    output_dir / "prediction",
                    coverage,
                    scratch / "selection-predictions",
                    evaluation=target.evaluation,
                    project_sources=target.python_project_sources,
                )
            else:
                coverage = empty_history_coverage(
                    source_dir, target.slot, target.request_data_spec.get("debug_data_json_pointer", "")
                )
                selections = []
                summaries = []
            report = {
                "schema_version": 1,
                "target": target.to_dict(),
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "sagemaker_job_name": env.job_name,
                "history_provenance": {"history_uri": target.history_uri, "captured_at": history["captured_at"]},
                "coverage": coverage,
                "selections": selections,
                "summaries": summaries,
            }
        finally:
            metadata_file = metadata_dir / "predict" / "metadata.json"
            if metadata_file.is_file():
                upload_file_to_s3(str(metadata_file), join_s3_uri(metadata_uri, "prediction.json"), s3, fail_fast=True)
        bucket, key = require_s3_uri(target.report_uri)
        s3.put_object(
            Bucket=bucket,
            Key=key,
            # Undefined metric values become JSON null, including non-finite confidence bounds.
            Body=orjson.dumps(report, option=orjson.OPT_SORT_KEYS),
            ContentType="application/json",
            IfNoneMatch="*",
        )
        logger.info("Published one slot evaluation report: %s", target.report_uri)
