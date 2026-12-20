import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType

import pytest

import hotvect.sagemaker.tasks as sagemaker_tasks
import hotvect.schedule.evaluation_worker as worker
from hotvect.schedule.evaluation_worker import evaluate_replayed_predictions
from hotvect.schedule.slots import SlotEvaluationTarget
from hotvect.test.unit.test_training_requests import S3


def composition(variant, count, algorithm="ranker", version="1"):
    identity = {"algorithmName": algorithm, "algorithmVersion": version}
    return {
        "selection": {
            "rootSlot": "search",
            "runtimeId": {
                "algorithm": {
                    "hyperparameterizedAlgorithmId": {"algorithmId": identity, "hyperparameterVersion": None},
                    "parameterId": variant,
                },
                "dependencies": {},
            },
            "assignments": {"search": {"variantId": variant, "algorithm": {"parameterId": variant}}},
        },
        "record_count": count,
    }


def prediction(composition, scores):
    return {
        "example_id": composition["selection"]["assignments"]["search"]["variantId"],
        "replayed_selection": composition["selection"],
        "result": [
            (
                {"action_id": f"positive-{index}", "rank": index, "reward": 1.0, "score": scores[0]}
                if index < 10
                else {"action_id": f"negative-{index}", "rank": index, "reward": 0.0, "score": scores[1]}
            )
            for index in range(20)
        ],
    }


def test_one_worker_evaluates_each_prepared_selection_separately(tmp_path):
    source = tmp_path / "prediction"
    source.mkdir()
    first, second, unused = composition("1", 1), composition("2", 1), composition("3", 0)
    rows = [prediction(first, (0.9, 0.1)), prediction(second, (0.1, 0.9))]
    for index, action in enumerate(rows[0]["result"]):
        action["additional_properties"] = {"online": {"live": {"rank": 19 - index, "score": 1 - action["score"]}}}
    (source / "part-00000.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    coverage = {"retained_example_count": 2, "compositions": [first, second, unused]}
    results, summaries = evaluate_replayed_predictions(
        source, coverage, tmp_path / "groups", evaluation={}, project_sources={}
    )
    assert [item["record_count"] for item in results] == [1, 1, 0]
    assert results[0]["evaluation"]["roc_auc"]["value"] == pytest.approx(1.0)
    assert results[0]["evaluation"]["online"]["live"]["roc_auc"]["value"] == pytest.approx(0.0)
    assert results[1]["evaluation"]["roc_auc"]["value"] == pytest.approx(0.0)
    assert "online" not in results[1]["evaluation"]
    assert results[2]["evaluation"] is None
    assert len(summaries) == 1
    assert summaries[0]["algorithm_name"] == "ranker"


def test_one_class_selection_omits_undefined_discrimination_metrics(tmp_path):
    source = tmp_path / "prediction"
    source.mkdir()
    selected = composition("1", 1)
    row = prediction(selected, (0.9, 0.1))
    row["result"] = row["result"][:1]
    (source / "part-00000.jsonl").write_text(json.dumps(row) + "\n")

    [result], _ = evaluate_replayed_predictions(
        source,
        {"retained_example_count": 1, "compositions": [selected]},
        tmp_path / "groups",
        evaluation={},
        project_sources={},
    )

    assert "roc_auc" not in result["evaluation"]
    assert "pr_auc" not in result["evaluation"]
    assert result["evaluation"]["mean_score"]["value"] == pytest.approx(0.9)


class WorkerS3(S3):
    def __init__(self):
        super().__init__()
        self.downloads = []
        self.uploads = []

    def download_file(self, *, Bucket, Key, Filename):
        self.downloads.append(Key)
        Path(Filename).write_bytes(self.objects[Key])

    def upload_file(self, *, Filename, Bucket, Key):
        self.uploads.append(Key)
        self.objects[Key] = Path(Filename).read_bytes()


def configured_worker(tmp_path, monkeypatch):
    state = json.dumps(
        {
            "slots": {"search": {}},
            "algorithms": {},
            "provenance": {"evaluation_cutoff_time": "2000-09-27T00:00:00+00:00"},
        }
    ).encode()
    target = SlotEvaluationTarget(
        slot="search",
        evaluation_cutoff_time=datetime(2000, 9, 27, tzinfo=timezone.utc),
        request_data_spec={
            "uri": "s3://test/requests/search/",
            "window": "P1D",
            "lag": "PT0S",
            "partition_duration": "P1D",
            "partition": "dt=%Y-%m-%d",
            "debug_data_json_pointer": "/metadata/debug",
            "request_time_json_pointer": "/occurred_at",
            "assignment_key_json_pointer": "/customer_id",
        },
        history_uri="s3://test/states/search/evaluation_cutoff_time=20000927T000000Z/history.json",
        report_uri="s3://test/reports/slot=search/evaluation_cutoff_time=20000927T000000Z/report.json",
        domain_model_jar_s3_uris=("s3://test/contracts/domain.jar",),
        evaluation={},
        python_project_sources={},
    )
    s3 = WorkerS3()
    history = {
        "root_slot": "search",
        "from": "2000-09-26T00:00:00Z",
        "through": "2000-09-27T00:00:00Z",
        "captured_at": "2000-09-28T00:00:00Z",
        "periods": [{"from": "2000-09-26T00:00:00Z", "through": "2000-09-27T00:00:00Z", "state": json.loads(state)}],
    }
    s3.objects[target.history_uri.removeprefix("s3://test/")] = json.dumps(history).encode()
    s3.objects["contracts/domain.jar"] = b"domain model"

    class Environment:
        def __init__(self):
            self.hyperparameters = {
                # sagemaker_training decodes JSON hyperparameter strings before user code sees them.
                "slot_evaluation_target": target.to_dict(),
                "s3_uri_metadata": "s3://test/control/jobs/evaluation/metadata",
            }
            self.input_dir = str(tmp_path / "input")
            self.output_data_dir = str(tmp_path / "output")
            self.job_name = "hv-slot-evaluation-test"

    mounted = tmp_path / "input" / "data" / "requests"
    mounted.mkdir(parents=True)
    (mounted / "_SUCCESS").write_bytes(b"")
    (mounted / "part-00000.jsonl").write_text("{}\n")
    env_module = ModuleType("sagemaker_training.environment")
    env_module.Environment = Environment
    monkeypatch.setitem(sys.modules, "sagemaker_training", ModuleType("sagemaker_training"))
    monkeypatch.setitem(sys.modules, "sagemaker_training.environment", env_module)
    monkeypatch.setattr(worker.boto3, "client", lambda service: s3)
    return s3, target


def test_worker_selects_only_the_frozen_request_window_from_a_shared_mount(tmp_path):
    target = SlotEvaluationTarget(
        slot="search",
        evaluation_cutoff_time=datetime(2000, 9, 27, 2, tzinfo=timezone.utc),
        request_data_spec={
            "uri": "s3://test/requests/search/",
            "window": "PT2H",
            "lag": "PT0S",
            "partition_duration": "PT1H",
            "partition": "dt=%Y-%m-%d/hour=%H",
        },
        history_uri="s3://test/states/search",
        report_uri="s3://test/reports/report.json",
        domain_model_jar_s3_uris=(),
        evaluation={},
        python_project_sources={},
    )
    mount = tmp_path / "mount"
    for hour in (0, 1, 2):
        directory = mount / f"hour={hour:02d}"
        directory.mkdir(parents=True)
        (directory / "_SUCCESS").write_bytes(b"")
        (directory / "part-00000.jsonl").write_text(f"{hour}\n")

    first = tmp_path / "first"
    first.mkdir()
    selected = worker.mounted_request_window(target, mount, first)

    assert sorted(path.name for path in selected.iterdir()) == ["partition-000000", "partition-000001"]
    assert [(selected / f"partition-{index:06d}" / "part-00000.jsonl").read_text() for index in (0, 1)] == [
        "0\n",
        "1\n",
    ]

    (mount / "hour=01" / "_SUCCESS").unlink()
    second = tmp_path / "second"
    second.mkdir()
    with pytest.raises(ValueError, match="Committed request partition is not mounted"):
        worker.mounted_request_window(target, mount, second)


def test_worker_invokes_one_replay_and_publishes_one_period_report(tmp_path, monkeypatch):
    s3, target = configured_worker(tmp_path, monkeypatch)
    coverage = {
        "input_record_count": 2,
        "selected_record_count": 0,
        "skipped_record_count": 2,
        "skip_reasons": {"missing_selection": 2},
        "decoder_filtered_record_count": 0,
        "retained_example_count": 0,
        "compositions": [],
    }
    requests = []

    def run_task(request):
        requests.append(request)
        assert request.task == "predict" and request.unordered
        selected = request.source_dir / "partition-000000"
        assert selected.is_symlink()
        assert (selected / "part-00000.jsonl").read_text() == "{}\n"
        assert request.algorithm_source.root_slot == "search"
        assert request.algorithm_source.debug_data_json_pointer == "/metadata/debug"
        assert json.loads(request.algorithm_source.history_path.read_text())["root_slot"] == "search"
        assert request.algorithm_source.request_time_json_pointer == "/occurred_at"
        assert request.algorithm_source.domain_model_jars[0].read_bytes() == b"domain model"
        metadata = request.metadata_dir / "predict" / "metadata.json"
        metadata.parent.mkdir(parents=True)
        metadata.write_text(json.dumps({"serving_selection_replay": coverage}))
        return {"serving_selection_replay": coverage}

    monkeypatch.setattr(sagemaker_tasks, "_run_task", run_task)
    worker.run_slot_evaluation_from_sagemaker_env()

    assert len(requests) == 1
    assert s3.downloads == [
        "states/search/evaluation_cutoff_time=20000927T000000Z/history.json",
        "contracts/domain.jar",
    ]
    assert s3.uploads == ["control/jobs/evaluation/metadata/prediction.json"]
    report = json.loads(s3.objects["reports/slot=search/evaluation_cutoff_time=20000927T000000Z/report.json"])
    assert report["target"] == target.to_dict()
    assert report["sagemaker_job_name"] == "hv-slot-evaluation-test"
    assert report["history_provenance"] == {"history_uri": target.history_uri, "captured_at": "2000-09-28T00:00:00Z"}
    assert report["coverage"] == coverage
    assert report["selections"] == []
    assert report["summaries"] == []


def test_worker_publishes_coverage_for_an_empty_committed_window(tmp_path, monkeypatch):
    s3, target = configured_worker(tmp_path, monkeypatch)
    (tmp_path / "input" / "data" / "requests" / "part-00000.jsonl").unlink()
    coverage = {
        "input_record_count": 0,
        "selected_record_count": 0,
        "skipped_record_count": 0,
        "skip_reasons": {},
        "decoder_filtered_record_count": 0,
        "retained_example_count": 0,
        "compositions": [composition("unused", 0)],
    }
    monkeypatch.setattr(sagemaker_tasks, "_run_task", lambda _: {"serving_selection_replay": coverage})

    worker.run_slot_evaluation_from_sagemaker_env()

    report = json.loads(s3.objects["reports/slot=search/evaluation_cutoff_time=20000927T000000Z/report.json"])
    assert report["target"] == target.to_dict()
    assert report["coverage"] == coverage
    assert report["selections"] == [{**coverage["compositions"][0], "evaluation": None}]
    assert report["summaries"] == []


def test_worker_publishes_standard_json_with_constant_rewards(tmp_path, monkeypatch):
    s3, _ = configured_worker(tmp_path, monkeypatch)
    selected = composition("1", 2)
    coverage = {"retained_example_count": 2, "compositions": [selected]}

    def run_task(request):
        predictions = request.output_dir / "prediction"
        predictions.mkdir(parents=True)
        row = prediction(selected, (0.3, 0.3))
        for action in row["result"]:
            action["reward"] = 0.0
        (predictions / "part-00000.jsonl").write_text((json.dumps(row) + "\n") * 2)
        return {"serving_selection_replay": coverage}

    def reject_constant(value):
        pytest.fail(f"Non-standard JSON constant: {value}")

    monkeypatch.setattr(sagemaker_tasks, "_run_task", run_task)
    worker.run_slot_evaluation_from_sagemaker_env()

    report = json.loads(
        s3.objects["reports/slot=search/evaluation_cutoff_time=20000927T000000Z/report.json"],
        parse_constant=reject_constant,
    )
    assert report["coverage"] == coverage
    assert report["selections"][0]["evaluation"]["map_at_10"] == {
        "value": 0.0,
        "ci95_lower": None,
        "ci95_upper": None,
    }


def test_worker_does_not_publish_after_metadata_upload_failure(tmp_path, monkeypatch):
    s3, _ = configured_worker(tmp_path, monkeypatch)

    def run_task(request):
        metadata = request.metadata_dir / "predict" / "metadata.json"
        metadata.parent.mkdir(parents=True)
        metadata.write_text("{}")
        return {
            "serving_selection_replay": {
                "input_record_count": 1,
                "selected_record_count": 0,
                "skipped_record_count": 1,
                "skip_reasons": {"missing_selection": 1},
                "decoder_filtered_record_count": 0,
                "retained_example_count": 0,
                "compositions": [],
            }
        }

    monkeypatch.setattr(sagemaker_tasks, "_run_task", run_task)

    def fail_upload(**_):
        raise RuntimeError("metadata upload failed")

    monkeypatch.setattr(s3, "upload_file", fail_upload)
    with pytest.raises(RuntimeError, match="metadata upload failed"):
        worker.run_slot_evaluation_from_sagemaker_env()
    assert "reports/slot=search/evaluation_cutoff_time=20000927T000000Z/report.json" not in s3.objects


def test_worker_rejects_state_without_root_before_replay(tmp_path, monkeypatch):
    s3, _ = configured_worker(tmp_path, monkeypatch)
    key = "states/search/evaluation_cutoff_time=20000927T000000Z/history.json"
    history = json.loads(s3.objects[key])
    history["root_slot"] = "other"
    s3.objects[key] = json.dumps(history).encode()
    monkeypatch.setattr(sagemaker_tasks, "_run_task", lambda _: pytest.fail("Replay should not start"))

    with pytest.raises(ValueError, match="does not cover the requested slot"):
        worker.run_slot_evaluation_from_sagemaker_env()
    assert "reports/slot=search/evaluation_cutoff_time=20000927T000000Z/report.json" not in s3.objects


def test_worker_reports_zero_coverage_without_loading_a_runtime(tmp_path, monkeypatch):
    s3, target = configured_worker(tmp_path, monkeypatch)
    key = target.history_uri.removeprefix("s3://test/")
    history = json.loads(s3.objects[key])
    history["periods"] = []
    s3.objects[key] = json.dumps(history).encode()
    rows = [{}, *[{"metadata": {"debug": {"__serving_selection": {"rootSlot": "search"}}}}] * 2]
    (tmp_path / "input/data/requests/part-00000.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    monkeypatch.setattr(sagemaker_tasks, "_run_task", lambda _: pytest.fail("No prepared composition to execute"))
    worker.run_slot_evaluation_from_sagemaker_env()
    report = json.loads(s3.objects[target.report_uri.removeprefix("s3://test/")])
    assert report["coverage"]["input_record_count"] == 3
    assert report["coverage"]["selected_record_count"] == 0
    assert report["coverage"]["skip_reasons"] == {"missing_selection": 1, "unprepared_selection": 2}
    assert report["selections"] == []
    assert report["summaries"] == []


def test_algorithm_summary_recalculates_auc_across_parameter_and_state_revisions(tmp_path):
    source = tmp_path / "predictions"
    source.mkdir()
    first = composition("old-parameter", 1)
    second = composition("new-parameter", 1)
    second["selection"]["runtimeId"]["dependencies"] = {"availability": {"parameterId": "patch-2"}}
    other_version = composition("other", 1, version="2")
    rows = [prediction(first, (0.4, 0.3)), prediction(second, (0.9, 0.8)), prediction(other_version, (0.1, 0.9))]
    for row in rows:
        for action in row["result"]:
            action["additional_properties"] = {
                "online": {"algorithm": {"rank": action["rank"], "score": 0.9 if action["reward"] else 0.1}}
            }
    (source / "part-00000.jsonl").write_text("".join(json.dumps(row) + "\n" for row in rows))
    selections, summaries = evaluate_replayed_predictions(
        source, {"compositions": [first, second, other_version]}, tmp_path / "groups", evaluation={}, project_sources={}
    )
    assert [item["evaluation"]["roc_auc"]["value"] for item in selections] == [1.0, 1.0, 0.0]
    assert [(item["algorithm_name"], item["algorithm_version"]) for item in summaries] == [
        ("ranker", "1"),
        ("ranker", "2"),
    ]
    assert summaries[0]["evaluate"]["roc_auc"]["value"] == pytest.approx(0.75)
    assert summaries[0]["evaluate"]["online"]["algorithm"]["roc_auc"]["value"] == pytest.approx(1.0)
    assert summaries[1]["evaluate"] is selections[2]["evaluation"]


def test_slot_policy_disables_defaults_and_runs_shared_project_metrics(tmp_path, monkeypatch):
    from hotvect.test.unit.test_external_python_projects import config_for, git_source

    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    monkeypatch.setenv("UV_OFFLINE", "1")
    project = git_source(tmp_path)
    policy = config_for(project)
    source = tmp_path / "predictions"
    source.mkdir()
    first, second = composition("1", 1), composition("2", 1)
    (source / "part-00000.jsonl").write_text(
        "\n".join(
            json.dumps({"replayed_selection": item["selection"], "custom_payload": True}) for item in (first, second)
        )
        + "\n"
    )
    selections, summaries = evaluate_replayed_predictions(
        source,
        {"compositions": [first, second]},
        tmp_path / "groups",
        evaluation=policy,
        project_sources={project: project},
    )
    metrics = [item["evaluation"] for item in selections] + [summaries[0]["evaluate"]]
    assert all(item["retained_value"]["value"] == 84 for item in metrics)
    assert all("roc_auc" not in item and "ndcg_at_10" not in item for item in metrics)
    assert len({item["evaluation_policy"]["definition_sha256"] for item in metrics}) == 1
    assert all(item["python_projects"]["shared"]["project_sha256"] for item in metrics)


def test_slot_policy_can_disable_every_metric_without_reading_prediction_fields(tmp_path):
    source = tmp_path / "predictions"
    source.mkdir()
    selected = composition("1", 1)
    (source / "part-00000.jsonl").write_text(json.dumps({"replayed_selection": selected["selection"]}) + "\n")
    [result], _ = evaluate_replayed_predictions(
        source,
        {"compositions": [selected]},
        tmp_path / "groups",
        evaluation={"include_defaults": False},
        project_sources={},
    )
    assert result["evaluation"] == {"evaluation_policy": {"metrics": {"include_defaults": False}}}
