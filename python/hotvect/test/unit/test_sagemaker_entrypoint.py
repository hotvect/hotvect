import importlib.util
import json
import sys
import zipfile
from datetime import datetime, timedelta, timezone
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
import requests

import hotvect.schedule.evaluation_worker as slot_evaluation_worker
from hotvect.experiment_management import ExperimentManagementClient


def _load_entrypoint_module(monkeypatch):
    sagemaker_training_module = ModuleType("sagemaker_training")
    sagemaker_training_environment_module = ModuleType("sagemaker_training.environment")
    sagemaker_training_environment_module.Environment = object
    s3fs_module = ModuleType("s3fs")
    s3fs_module.S3FileSystem = object
    monkeypatch.setitem(sys.modules, "sagemaker_training", sagemaker_training_module)
    monkeypatch.setitem(sys.modules, "sagemaker_training.environment", sagemaker_training_environment_module)
    monkeypatch.setitem(sys.modules, "s3fs", s3fs_module)

    for parent in Path(__file__).resolve().parents:
        candidate = parent / "bin" / "sagemaker-entrypoint"
        if candidate.exists():
            loader = SourceFileLoader("sagemaker_entrypoint", str(candidate))
            spec = importlib.util.spec_from_loader(loader.name, loader)
            assert spec is not None
            module = importlib.util.module_from_spec(spec)
            loader.exec_module(module)
            return module
    raise FileNotFoundError("Could not locate bin/sagemaker-entrypoint relative to test file")


def test_main_dispatches_slot_evaluation_job(monkeypatch):
    module = _load_entrypoint_module(monkeypatch)
    invoked = []
    monkeypatch.setattr(
        module, "Environment", lambda: SimpleNamespace(hyperparameters={"slot_evaluation_target": "{}"})
    )
    monkeypatch.setattr(module, "setup_logging", lambda _: None)
    monkeypatch.setattr(
        slot_evaluation_worker, "run_slot_evaluation_from_sagemaker_env", lambda: invoked.append("slot")
    )
    monkeypatch.setattr(module, "train", lambda: pytest.fail("Slot evaluation must not start training"))
    monkeypatch.setattr(
        module, "run_one_shot_from_sagemaker_env", lambda: pytest.fail("Slot evaluation is not a one-shot task")
    )

    module.main()

    assert invoked == ["slot"]


def test_train_uses_experiment_management_updater_agent(monkeypatch):
    module = _load_entrypoint_module(monkeypatch)
    captured = {}

    class FakeRebuilder:
        def __init__(self):
            self.sagemaker_env = SimpleNamespace(
                hyperparameters={
                    module.SHOULD_UPDATE_EMS_PARAMETER_VAR: True,
                    module.EMS_S3_OUTPUT_PREFIX_VAR: "s3://bucket/output",
                    module.EMS_URI_VAR: "https://ems.example",
                    module.EMS_TOKEN_SECRET_ID_VAR: "secret-id",
                }
            )
            self.algorithm_pipeline = "pipeline"

        def rebuild_pipeline_and_run(self):
            captured["rebuilt"] = True

    class FakeUpdater:
        def __init__(self, *, algorithm_pipeline, output_s3_path, ems_uri, secret_id):
            captured["init"] = {
                "algorithm_pipeline": algorithm_pipeline,
                "output_s3_path": output_s3_path,
                "ems_uri": ems_uri,
                "secret_id": secret_id,
            }

        def upload_result_and_update_ems(self):
            captured["uploaded"] = True

    monkeypatch.setattr(module, "SagemakerAlgorithmPipelineRebuilder", FakeRebuilder)
    monkeypatch.setattr(module, "ExperimentManagementUpdaterAgent", FakeUpdater)
    monkeypatch.setattr(module, "disable_writing_sagemaker_tar_files", lambda: captured.setdefault("disabled", True))

    module.train()

    assert captured["rebuilt"] is True
    assert captured["disabled"] is True
    assert captured["init"] == {
        "algorithm_pipeline": "pipeline",
        "output_s3_path": "s3://bucket/output",
        "ems_uri": "https://ems.example",
        "secret_id": "secret-id",
    }
    assert captured["uploaded"] is True


@pytest.mark.parametrize("cutoff", ["2000-01-07T00:00:00Z", "2000-01-07T10:05:00Z"])
@pytest.mark.parametrize("kind", [None, "snapshot", "patch"])
def test_ems_parameter_update_uses_artifact_cutoff(monkeypatch, tmp_path, cutoff, kind):
    module = _load_entrypoint_module(monkeypatch)
    captured = {}

    class FakeClient:
        def create_algorithm_parameter(self, parameter):
            captured["parameter"] = parameter

    updater = module.ExperimentManagementUpdaterAgent.__new__(module.ExperimentManagementUpdaterAgent)
    package = tmp_path / "parameter.zip"
    metadata = {
        "algorithm_name": "algorithm",
        "algorithm_version": "1.0.0",
        "parameter_id": "parameter-1",
        "training_cutoff_time": cutoff,
    }
    base = (
        datetime.fromisoformat(cutoff).replace(tzinfo=timezone.utc) - timedelta(minutes=15) if kind == "patch" else None
    )
    if kind is not None:
        metadata["artifact_type"] = kind
    if base is not None:
        metadata["base_training_cutoff_time"] = base.isoformat()
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr("algorithm/algorithm-parameters.json", json.dumps(metadata))
    updater._algorithm_pipeline = SimpleNamespace(
        algorithm_name="algorithm",
        algorithm_version="1.0.0",
        parameter_version="parameter-1",
        materialize_predict_parameter_package=lambda: package,
    )
    updater._output_s3_path = "s3://bucket/output"
    updater._experiment_management_client = FakeClient()

    updater._update_parameter_in_ems()

    assert captured["parameter"].model_dump() == {
        "algorithm_parameter_id": "parameter-1",
        "algorithm": {
            "algorithm_name": "algorithm",
            "algorithm_version": "1.0.0",
        },
        "training_cutoff_time": datetime.fromisoformat(cutoff).replace(tzinfo=timezone.utc),
        "artifact_type": kind or "snapshot",
        "base_training_cutoff_time": base,
        "absolute_s3_path": "s3://bucket/output/parameter-1.parameters.zip",
    }

    for wrong in ({"parameter_id": "another"}, {"training_cutoff_time": "2000-01-07T10:05:00"}):
        with zipfile.ZipFile(package, "w") as archive:
            archive.writestr("algorithm/algorithm-parameters.json", json.dumps(metadata | wrong))
        captured.clear()
        with pytest.raises(ValueError):
            updater._update_parameter_in_ems()
        assert not captured


@pytest.mark.parametrize("response_includes_cutoff", [True, False])
def test_ems_parameter_update_uses_canonical_algorithm_wire_payload(monkeypatch, tmp_path, response_includes_cutoff):
    module = _load_entrypoint_module(monkeypatch)
    fixtures = Path(__file__).parent / "fixtures" / "ems_registration"
    saved_parameter = json.loads((fixtures / "algorithm-parameters-create.json").read_text())
    if not response_includes_cutoff:
        saved_parameter.pop("training_cutoff_time")
    calls = []

    def fake_request(**kwargs):
        calls.append(kwargs)
        response = requests.Response()
        response.status_code = 201
        response._content = json.dumps(saved_parameter).encode()
        return response

    monkeypatch.setattr(requests, "request", fake_request)

    package = tmp_path / "parameter.zip"
    with zipfile.ZipFile(package, "w") as archive:
        archive.writestr(
            "jar_name/algorithm-parameters.json",
            json.dumps(
                {
                    "algorithm_name": "jar_name",
                    "algorithm_version": "v2",
                    "parameter_id": "trained-parameter",
                    "training_cutoff_time": "2000-01-07T10:05:00Z",
                }
            ),
        )
    updater = module.ExperimentManagementUpdaterAgent.__new__(module.ExperimentManagementUpdaterAgent)
    updater._algorithm_pipeline = SimpleNamespace(
        algorithm_name="jar_name",
        algorithm_version="v2",
        parameter_version="trained-parameter",
        materialize_predict_parameter_package=lambda: package,
    )
    updater._output_s3_path = "s3://bucket"
    updater._experiment_management_client = ExperimentManagementClient(
        base_url="https://ems.example", auth=requests.auth.HTTPBasicAuth("test", "test")
    )

    updater._update_parameter_in_ems()

    assert [(call["method"], call["url"]) for call in calls] == [
        ("POST", "https://ems.example/algorithm-parameters"),
    ]
    payload = calls[0]["json"]
    assert payload["algorithm_parameter_id"] == "trained-parameter"
    assert payload["absolute_s3_path"] == "s3://bucket/trained-parameter.parameters.zip"
    assert datetime.fromisoformat(payload["training_cutoff_time"]) == datetime(2000, 1, 7, 10, 5, tzinfo=timezone.utc)
    assert payload["algorithm"] == {"algorithm_name": "jar_name", "algorithm_version": "v2"}
    assert "evaluation_results" not in payload
