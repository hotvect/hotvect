"""Exercise periodic dispatch and recovery with the actual planner, archive and EMS registration paths."""

import io
import json
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from hotvect.databricks_state import DatabricksStateJob
from hotvect.schedule.config import ScheduleConfig
from hotvect.schedule.inputs import InputReadiness
from hotvect.schedule.training import build_runtime
from hotvect.test.unit.test_training_aws import Ems
from hotvect.test.unit.test_training_cli import document
from hotvect.test.unit.test_training_coordinator import NOW, Ledger
from hotvect.test.unit.test_training_jobs import SageMaker
from hotvect.test.unit.test_training_requests import (
    IMAGE,
    S3,
    algorithm,
    definition,
    jar,
    spec,
    with_registered_definitions,
)
from hotvect.test.unit.test_uri_source_planning import READINESS, TABLE, Publications, state_source


class SparkJob:
    def __init__(self):
        self.preparations = []
        self.submissions = []
        self.downloads = 0
        self.status = "InProgress"
        self.lose_response = False
        self.empty_output = False

    def prepare(self, *, operation, algorithm_jar, algorithm_definition, request, attempt, additional_jars):
        self.preparations.append((json.loads(algorithm_definition.read_text()), request, algorithm_jar.read_bytes()))
        assert additional_jars == []
        base = f"/Volumes/c/s/v/{attempt}"
        return {
            "attempt": attempt,
            "parameters": {"operation": operation, "metadata_path": f"{base}/metadata"},
            "destination_dir": f"{base}/output",
        }

    def submit(self, prepared):
        self.submissions.append(prepared)
        if self.lose_response:
            self.lose_response = False
            raise TimeoutError("lost response after admission")
        return 101

    def run(self, run_id):
        assert run_id == 101
        return self.status, None, "https://workspace.invalid/runs/101"

    def download(self, prepared, destination, metadata):
        self.downloads += 1
        destination.mkdir(parents=True, exist_ok=True)
        if not self.empty_output:
            (destination / "state.json").write_text('{"sku":"123"}')
        metadata.mkdir(parents=True, exist_ok=True)
        operation = prepared["parameters"]["operation"]
        report = {
            "task_type": ("GenerateSnapshotTask" if operation == "generate-snapshot" else "GeneratePatchTask"),
            "state_generator": "example.Generator",
            "destination_file": prepared["destination_dir"],
            "metadata_location": prepared["parameters"]["metadata_path"],
        }
        (metadata / "metadata.json").write_text(json.dumps(report))


@pytest.fixture
def mixed(monkeypatch):
    spark, s3, ems, sm = SparkJob(), S3(), Ems(), SageMaker(Ledger())
    state = state_source(TABLE, **READINESS)
    state.update(hotvect_version="12.0.0", state_output_filename="payload", generator_runtime="spark")
    state["source_data"]["skus"] = {"uri": "table:catalog.schema.skus"}
    jar(s3, state, definition("ordinary"))
    ems.get_algorithm = lambda name, version: algorithm(name)
    with_registered_definitions(ems, s3)
    ems.get_active_algorithms = lambda: [algorithm("state")]
    monkeypatch.setattr(DatabricksStateJob, "from_config", lambda config: spark)
    raw = document(data_environment="production")
    raw["databricks"] = {"job_id": 12, "volume_root": "/Volumes/c/s/v"}
    raw["parameter_store"] = "s3://test/final"
    labels = [(NOW - timedelta(minutes=m)).strftime("%Y%m%d%H%M") for m in (10, 15)]
    readiness = Publications(*labels)

    def runtime(*, targets=None):
        rt = build_runtime(
            ScheduleConfig.from_dict(raw), s3=s3, sagemaker=sm, ems=ems, clock=lambda: NOW, readiness=readiness
        )
        # Pin discovery for determinism. Admission and readiness still validate the actual input windows.
        rt.discover_targets = lambda: ([spec("state@1.0.0")] if targets is None else targets)
        return rt

    return SimpleNamespace(spark=spark, s3=s3, ems=ems, sm=sm, state=state, runtime=runtime, raw=raw)


def test_tick_dispatch_restart_publish_and_register(mixed):
    s = mixed
    del s.raw["schedule"]["sagemaker_training_job_definition"]
    initial = dict(s.s3.objects)
    dry = s.runtime().run(dry_run=True)
    assert dry["errors"] == []
    [action] = dry["actions"]
    assert (action["action"], action["backend"]) == ("submit", "databricks")
    assert s.s3.objects == initial
    assert not s.spark.preparations

    [running] = s.runtime().run()
    assert running["status"] == "Active"
    [(effective, request, jar_bytes)] = s.spark.preparations
    assert effective == s.state and jar_bytes == s.s3.objects["algorithms.jar"]
    assert request["sources"]["events"]["table"] == "catalog.schema.offers"
    assert request["sources"]["skus"] == {"table": "catalog.schema.skus"}
    assert request["training_cutoff_time"] == NOW.isoformat()
    [row] = s.runtime().state_store.read()["targets"]
    [prepared] = s.spark.submissions
    assert row["job_name"] == prepared["attempt"] and row["backend"] == "databricks"
    assert prepared["parameters"]["operation"] == "generate-snapshot"
    s.runtime().run()
    assert len(s.spark.submissions) == 1 and not s.sm.submissions

    s.spark.status = "Completed"
    pending = dict(s.s3.objects)
    dry = s.runtime().run(dry_run=True)
    assert dry["errors"] == []
    assert [action["action"] for action in dry["actions"]] == ["publish"]
    assert s.s3.objects == pending and not s.spark.downloads and not s.ems.calls

    [done] = s.runtime().run()
    assert done["status"] == "Succeeded"
    [parameter] = s.ems.parameters.values()
    assert parameter.artifact_type == "snapshot" and parameter.training_cutoff_time == NOW
    key = parameter.absolute_s3_path.removeprefix("s3://test/")
    with ZipFile(io.BytesIO(s.s3.objects[key])) as packaged:
        assert packaged.read("state/payload/state.json") == b'{"sku":"123"}'
        metadata = json.loads(packaged.read("state/algorithm-parameters.json"))
        assert metadata["static_inputs"] == {"skus": "table:catalog.schema.skus"}
    s.runtime().run()
    assert s.spark.downloads == s.ems.calls == len(s.spark.submissions) == 1
    assert not s.runtime().state_store.read()["targets"]


def test_lost_run_id_reuses_the_checkpointed_attempt(mixed):
    s = mixed
    s.spark.lose_response = True
    submit = s.spark.submit

    def submit_after_checkpoint(prepared):
        [recorded] = s.runtime().state_store.read()["targets"]
        assert recorded["backend"] == "databricks" and recorded["job_name"] == prepared["attempt"]
        return submit(prepared)

    s.spark.submit = submit_after_checkpoint
    with pytest.raises(ExceptionGroup):
        s.runtime().run()
    [receipt] = s.runtime().state_store.read()["targets"]
    assert not any(key.endswith("/databricks-run.json") for key in s.s3.objects)
    checkpoints = [json.loads(data)["targets"] for key, data in s.s3.objects.items() if "/ticks/" in key]
    assert checkpoints == [[receipt], [receipt]]
    s.runtime().run()
    first, recovered = s.spark.submissions
    assert first == recovered and first["attempt"] == receipt["job_name"]
    assert len(s.spark.preparations) == 1


def test_static_tables_publish_and_stage_the_actual_snapshot_plus_patch_chain(mixed):
    s = mixed
    s.state["source_data"] = {"offers": {"uri": TABLE}}
    s.state["patch_requires_parameter_history"] = True
    jar(s.s3, s.state)
    prepare = s.spark.prepare
    histories = []

    def stage(**kwargs):
        source = kwargs["request"]["sources"].get("published_parameter_history")
        if source:
            archives = list(Path(source["root"]).rglob("*.zip"))
            assert all(not path.is_symlink() for path in archives)
            kinds = []
            for path in archives:
                with ZipFile(path) as archive:
                    kinds.append(json.loads(archive.read("state/algorithm-parameters.json"))["artifact_type"])
            histories.append(sorted(kinds))
        return prepare(**kwargs)

    s.spark.prepare = stage
    start = NOW - timedelta(minutes=10)
    for step in range(3):
        target = {**spec("state@1.0.0"), "training_cutoff_time": (start + timedelta(minutes=step * 5)).isoformat()}
        if step:
            target["base_training_cutoff_time"] = (start + timedelta(minutes=(step - 1) * 5)).isoformat()
        s.spark.status = "InProgress"
        s.runtime(targets=[target]).run()
        s.spark.status = "Completed"
        [done] = s.runtime(targets=[target]).run()
        assert done["status"] == "Succeeded"
    assert histories == [["snapshot"], ["patch", "snapshot"]]
    assert len(s.ems.parameters) == s.ems.calls == 3
    assert not s.sm.submissions


def test_empty_result_never_publishes(mixed):
    s = mixed
    s.runtime().run()
    s.spark.status = "Completed"
    s.spark.empty_output = True
    with pytest.raises(ExceptionGroup):
        s.runtime().run()
    [failed] = s.runtime().state_store.read()["targets"]
    assert failed["output_error"]
    with pytest.raises(ExceptionGroup):
        s.runtime().run()
    assert s.spark.downloads == 1
    assert not s.ems.calls and not any(key.startswith("final/") for key in s.s3.objects)


def test_mixed_backends(mixed):
    s = mixed
    s.state["training_container"] = IMAGE
    jar(s.s3, s.state, definition("ordinary"))
    rt = s.runtime(targets=[spec("state@1.0.0"), spec("ordinary@1.0.0")])
    rt.observe_inputs = lambda prepared: InputReadiness(set(prepared.nodes))
    rt.run()
    assert s.sm.submissions == len(s.spark.submissions) == 1


def test_manual_spark_submission_requires_tracked_tick(mixed):
    s = mixed
    report = s.runtime().submit(worker_registration={"ems_uri": "https://ems.invalid"}, dry_run=True)
    assert "tracked training tick" in str(report["errors"])
    assert not s.spark.preparations and not s.sm.submissions


def test_spark_patch_publishes_its_own_window_and_operation(mixed, monkeypatch):
    s = mixed
    s.state["patch_requires_parameter_history"] = True
    s.state["source_data"]["snapshot_only"] = {
        **s.state["source_data"]["events"],
        "uri": "s3://test/snapshot-only/",
        "read_by": "snapshot",
    }
    s.state["source_data"]["events"]["uri"] = "file:///Volumes/custom/sources/events"
    jar(s.s3, s.state)
    base = NOW - timedelta(minutes=5)

    def localize(store, definition, *, start, end, destination):
        assert definition == s.state
        assert start == base and end == base + timedelta(microseconds=1)
        destination.mkdir(parents=True)
        snapshot = destination / "snapshot.zip"
        snapshot.write_bytes(b"published snapshot and patch history")
        return snapshot

    monkeypatch.setattr("hotvect.parameter_store.ParameterStore.localize_replay_history", localize)
    targets = [{**spec("state@1.0.0"), "base_training_cutoff_time": base.isoformat()}]
    s.runtime(targets=targets).run()
    [prepared] = s.spark.submissions
    [(_, request, _)] = s.spark.preparations
    assert prepared["parameters"]["operation"] == "generate-patch"
    assert request["base_training_cutoff_time"] == base.isoformat()
    assert set(request["sources"]) == {"events", "published_parameter_history", "skus"}
    assert request["sources"]["published_parameter_history"]["root"].startswith("/")
    [part] = request["sources"]["events"]["partitions"]
    label = base - timedelta(minutes=5)
    assert part == {
        "start": label.isoformat(),
        "path": label.strftime("/Volumes/custom/sources/events/dt=%Y-%m-%d/hour=%H/minute=%M"),
    }
    s.spark.status = "Completed"
    s.runtime(targets=targets).run()
    [parameter] = s.ems.parameters.values()
    assert parameter.artifact_type == "patch" and parameter.base_training_cutoff_time == base


@pytest.mark.parametrize("configure_databricks", [False, True])
def test_file_generator_uses_sagemaker_without_fetching_unneeded_domains(mixed, configure_databricks):
    s = mixed
    if not configure_databricks:
        del s.raw["databricks"]
    del s.state["generator_runtime"]
    s.state["training_container"] = IMAGE
    s.state["source_data"] = {"events": {**s.state["source_data"]["events"], "uri": "s3://test/inputs/events"}}
    jar(s.s3, s.state)
    s.raw["schedule"]["domain_model_jar_s3_uris"] = ["s3://test/domain.jar"]
    # Admission must not download domain JARs.
    dry = s.runtime().run(dry_run=True)
    assert not dry["errors"] and "backend" not in dry["actions"][0]
    # The pre-existing SageMaker invocation transport needs the configured domain JAR at actual staging time.
    jar(s.s3, key="domain.jar")
    s.runtime().run()
    assert s.sm.submissions == 1 and not s.spark.preparations


def test_spark_state_with_dependencies_fails_before_submission(mixed):
    s = mixed
    s.state["dependencies"] = {"lookup": {}}
    jar(s.s3, s.state, definition("lookup", train=False))
    rt = s.runtime()
    rt.observe_inputs = lambda prepared: InputReadiness(set(prepared.nodes))
    dry = rt.run(dry_run=True)
    assert "independently packageable state" in str(dry["errors"])
    with pytest.raises(ExceptionGroup):
        rt.run()
    assert not s.spark.preparations and not s.sm.submissions


def test_spark_rejects_direct_s3_source_before_upload(mixed):
    s = mixed
    s.state["source_data"]["skus"] = {"uri": "s3://test/catalogue"}
    jar(s.s3, s.state)
    dry = s.runtime().run(dry_run=True)
    assert "Databricks input skus requires a table or file URI" in str(dry["errors"])
    assert not dry["actions"] and not s.spark.preparations


def test_sagemaker_parent_consumes_the_independently_published_spark_child(mixed):
    s = mixed
    parent = definition("parent", {"state@1.0.0": {"scope": "shared"}})
    jar(s.s3, parent, {**s.state, "snapshot_generator_factory_classname": "wrong.Bundle"})
    jar(s.s3, s.state, key="state.jar")
    s.ems.get_algorithm = lambda name, version: (
        algorithm("state").model_copy(update={"absolute_s3_jar_path": "s3://test/state.jar"})
        if name == "state"
        else algorithm(name)
    )
    targets = [spec("parent@1.0.0"), spec("state@1.0.0")]

    def tick():
        rt = s.runtime(targets=targets)
        rt.observe_inputs = lambda prepared: InputReadiness(set(prepared.nodes))
        return rt.run()

    tick()
    assert len(s.spark.submissions) == 1 and not s.sm.submissions
    [(effective, _, jar_bytes)] = s.spark.preparations
    assert effective == s.state and jar_bytes == s.s3.objects["state.jar"]
    s.spark.status = "Completed"
    tick()
    assert s.sm.submissions == len(s.spark.submissions) == s.ems.calls == 1
    [parent_job] = s.sm.configs.values()
    assert parent_job["HyperParameters"]["training_root"] == "parent@1.0.0"
