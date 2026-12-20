"""Local end-to-end admission -> worker -> JVM encoding -> training -> publication.

Uses in-memory S3, real parameter ZIPs, independent algorithm JARs, the real JVM
encoder, and a tiny external trainer. No AWS jobs or production objects are touched.
Run after `mvn clean install -Pintegration-test` and `python/scripts/copy_jar.py`.
"""

import io
import json
import tomllib
import zipfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from subprocess import CalledProcessError
from types import SimpleNamespace

import pytest

from hotvect.parameter_store import ParameterStore
from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext
from hotvect.sagemaker.execution import SagemakerAlgorithmPipelineRebuilder, SagemakerTrainingExecutor
from hotvect.schedule.admission import freeze_preparation
from hotvect.schedule.aws import SageMakerJobIntegration
from hotvect.schedule.inputs import observe_ready_inputs
from hotvect.test.unit.test_training_admission import Registry, jar
from hotvect.test.unit.test_training_execution import PREFIX, MemoryS3, add_object, archive, mount_parameter_channels
from hotvect.test.unit.test_training_requests import IMAGE
from hotvect.training.execution import prepare_training
from hotvect.training.sources import CommittedInputs

FACTORY = "com.hotvect.integrationtest.state.SharedHistoryTrainingFixture$"
TARGET = datetime(2000, 9, 22, 0, 45, tzinfo=timezone.utc)


def source(root, *, window="PT15M", lag="PT0S"):
    return {"data_prefix": "events", "window": window, "lag": lag, "partition_duration": "PT15M", "uri": root}


class WorkerS3(MemoryS3):
    def upload_file(self, *, Filename, Bucket, Key):
        self.objects[Key] = (Path(Filename).read_bytes(), {})

    def download_fileobj(self, *, Bucket, Key, Fileobj):
        Fileobj.write(self.objects[Key][0])

    def download_file(self, *, Bucket, Key, Filename):
        with open(Filename, "wb") as destination:
            self.download_fileobj(Bucket=Bucket, Key=Key, Fileobj=destination)

    def put_object(self, **request):
        if "ContentType" in request:
            assert request.get("IfNoneMatch") in {None, "*"}
            assert request["Key"] not in self.objects
            self.objects[request["Key"]] = (request["Body"], {})
        else:
            super().put_object(**request)


@pytest.mark.parametrize("entrypoint", ["scheduled", "train", "train-sagemaker"])
@pytest.mark.parametrize(
    "history",
    ["complete", "logged_stale", "logged_gap", "unknown_id", "same_cutoff", "missing_baseline", "gap"],
)
def test_two_parents_reuse_child_and_encode_exact_and_simulated_history(tmp_path, monkeypatch, history, entrypoint):
    repository_root = Path(__file__).resolve().parents[3]
    hotvect_version = tomllib.loads((repository_root / "python/pyproject.toml").read_text())["project"]["version"]
    fixture_jar = repository_root / f"hotvect-integration-test/target/hotvect-integration-test-{hotvect_version}.jar"
    assert fixture_jar.is_file(), "Build the JVM integration fixture before running this test"
    child = {
        "algorithm_name": "state",
        "algorithm_version": "1.0.0",
        "hotvect_version": hotvect_version,
        "algorithm_factory_classname": FACTORY + "StateFactory",
        "snapshot_generator_factory_classname": "must.never.Run",
        "patch_generator_factory_classname": "must.never.Run",
        "state_output_filename": "value.txt",
        "source_data": {"events": source("s3://test/state-events/", lag="PT15M")},
        "parameter_updates": {"snapshot_interval": "PT15M", "patch_interval": "PT15M", "assumed_delay": "PT15M"},
    }
    exact = history in {"logged_stale", "logged_gap", "unknown_id", "same_cutoff"}
    expected = (
        [10, 30]
        if history == "logged_stale"
        else [12]
        if history == "unknown_id"
        else [10]
        if exact
        else [10, 12, 12, 12]
    )
    trainer = (
        "{{ python_executable }} -c 'import pathlib,sys; "
        'values=sorted(int(v) for p in pathlib.Path(sys.argv[1]).rglob("*.txt") for v in p.read_text().split()); '
        f"assert values == {expected!r}, values; "
        "pathlib.Path(sys.argv[2]).write_text(str(values))' "
        '"{{ encoded_data_file_path }}" "{{ parameter_output_path }}"'
    )
    parents = [
        {
            "algorithm_name": name,
            "algorithm_version": "1.0.0",
            "hotvect_version": hotvect_version,
            "algorithm_factory_classname": FACTORY + "UntrainedModel",
            "transformer_factory_classname": FACTORY + "Features",
            "decoder_factory_classname": FACTORY + "Decoder",
            "encoder_factory_classname": FACTORY + "Encoder",
            "reward_function_factory_classname": FACTORY + "Reward",
            "training_command": trainer,
            "number_of_training_days": 1,
            "train_data_spec": source("s3://test/parent-events/", window="PT15M" if exact else "PT30M"),
            "dependencies": {"state@1.0.0": {"scope": "shared"}},
            "parameter_updates": {"snapshot_interval": "PT15M"},
        }
        for name in ("parent", "other")
    ]
    # Contract classes live only in the common domain JAR; each implementation
    # lives in its own provider JAR, exercising the real classloader boundary.
    with zipfile.ZipFile(fixture_jar) as built:
        classes = {name: built.read(name) for name in built.namelist() if name.startswith(FACTORY.replace(".", "/"))}
        outer = FACTORY.removesuffix("$").replace(".", "/") + ".class"
        classes[outer] = built.read(outer)
    domain_names = {outer, FACTORY.replace(".", "/") + "Value.class"}
    domain = io.BytesIO()
    with zipfile.ZipFile(domain, "w") as output:
        for name in domain_names:
            output.writestr(name, classes[name])
    artifacts = {"s3://test/domain.jar": domain.getvalue()}
    for item in [child, *parents]:
        provider = io.BytesIO(jar(item))
        with zipfile.ZipFile(provider, "a") as output:
            for name, content in classes.items():
                if name not in domain_names and ("$StateFactory" in name or "$ValueState" in name) == (item is child):
                    output.writestr(name, content)
        artifacts[f"s3://test/{item['algorithm_name']}.jar"] = provider.getvalue()
    registry = Registry(artifacts)
    contracts = ["s3://test/domain.jar"]
    profile = {
        "domain_model_jar_s3_uris": contracts,
        "job_definition": {
            "AlgorithmSpecification": {"TrainingImage": IMAGE},
            "ResourceConfig": {"InstanceType": "ml.m5.large", "InstanceCount": 1, "VolumeSizeInGB": 30},
            "StoppingCondition": {"MaxRuntimeInSeconds": 600},
        },
    }
    client = WorkerS3()
    client.objects.update({uri.removeprefix("s3://test/"): (content, {}) for uri, content in artifacts.items()})
    jobs = SageMakerJobIntegration("s3://test/jobs", client, None)
    inputs = CommittedInputs(client, data_environment="test")
    store = ParameterStore(PREFIX, client=client)
    published = [(45, "current", 99, "snapshot", None)]
    if history != "missing_baseline":
        published += [
            (-15, "earliest", 10, "snapshot", None),
            (0, "baseline", 10, "snapshot", None),
            (15, "patch", 2, "patch", 0),
            (15, "rollover", 12, "snapshot", None),
        ]
    if history == "gap":
        published = [item for item in published if item[0] != 15]
    if exact:
        published = [item for item in published if item[3] == "snapshot" and item[0] != 15]
        if history == "logged_stale":
            published += [(15, "rollover", 20, "snapshot", None), (30, "fast", 30, "snapshot", None)]
        elif history in {"unknown_id", "same_cutoff"}:
            published += [(15, "rollover", 12, "snapshot", None)]
    for minute, name, value, kind, base in published:
        cutoff = TARGET.replace(minute=0) + timedelta(minutes=minute)
        parameter_id = cutoff.strftime("training_cutoff_time_%Y%m%dT%H%M%SZ") + "-" + name
        generation = inputs.selection(
            child,
            cutoff,
            artifact_type=kind,
            base_training_cutoff_time=TARGET.replace(minute=base) if base is not None else None,
        )
        path = archive(tmp_path, child, parameter_id=parameter_id, generation=generation)
        with zipfile.ZipFile(path, "a") as output:
            output.writestr("state/value.txt", str(value))
        add_object(client, path, "state", parameter_id, artifact_type=kind)
    # Only parent raw inputs exist. Reusing the child must not require its old raw events.
    for minute in (15, 30):
        key = "parent-events/" + TARGET.replace(minute=minute).strftime("dt=%Y-%m-%d/hour=%H/minute=%M/_SUCCESS")
        client.objects[key] = (b"", {})
    current_id = "training_cutoff_time_20000922T004500Z-current"
    for definition in parents:
        name = definition["algorithm_name"]
        root = tmp_path / name
        root.mkdir()
        spec = {
            "training_cutoff_time": TARGET.isoformat(),
            "algorithm": name + "@1.0.0",
        }
        if entrypoint == "scheduled":
            prepared = freeze_preparation(
                spec=spec,
                algorithm=registry.resolve(name, "1.0.0"),
                resolve_algorithm=registry.resolve,
                store=store,
                algorithm_definitions=registry.definitions,
                execution_profile=lambda *args: profile,
                data_environment="test",
                source_inputs=inputs,
            )
            assert prepared.bindings[name + "@1.0.0/state"].parameter_id == current_id
            ready = observe_ready_inputs(prepared, source_inputs=inputs, parameter_store=store).ready
            if history in {"missing_baseline", "gap", "logged_gap"}:
                assert ready == set()
                assert prepared.ready_jobs(ready_inputs=ready, running=set(), attempt_id=name) == []
                continue
            assert ready == {name + "@1.0.0"}
            [(plan, _)] = prepared.ready_jobs(ready_inputs=ready, running=set(), attempt_id=name)
            config = jobs.prepare(plan, prepared, name)
            mount_parameter_channels(
                client,
                [item for item in config.get("InputDataConfig", []) if item["ChannelName"] == "hotvect-parameters"],
                root / "input/data",
            )
            monkeypatch.chdir(root)
            worker = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
            worker.sagemaker_env = SimpleNamespace(
                hyperparameters={
                    key: (
                        json.loads(value)
                        if key
                        in {
                            "schedule_target",
                            "produce",
                            "initial_training",
                            "shared_algorithm_jar_s3_uris",
                            "domain_model_jar_s3_uris",
                        }
                        else value
                    )
                    for key, value in config["HyperParameters"].items()
                },
                job_name=config["TrainingJobName"],
                input_dir=root / "input",
                channel_input_dirs={
                    item["ChannelName"]: str(root / "input/data" / item["ChannelName"])
                    for item in config.get("InputDataConfig", [])
                },
            )
            worker._s3_client = client
            worker._download_algorithm_jar = lambda path, uri: registry.download(uri, Path(path))
            worker._get_metadata_dir = lambda: str(root / "metadata")
            worker._get_output_dir = lambda: str(root / "output")
            pipeline = worker.rebuild_algorithm_pipeline()
        else:
            for artifact in (name, "state", "domain"):
                registry.download(f"s3://test/{artifact}.jar", root / f"{artifact}.jar")
            pipeline = AlgorithmPipeline(
                AlgorithmPipelineContext(
                    root / f"{name}.jar",
                    root / "input/data",
                    root / "metadata",
                    root / "output",
                    additional_jar_files=[root / "domain.jar"],
                    shared_algorithm_jars={"state@1.0.0": root / "state.jar"},
                ),
                name,
                TARGET,
                evaluation_func=None,
                data_environment="test",
            )
            execution = prepare_training(
                pipeline,
                store,
                boundary=TARGET,
                publish=True,
                shared_artifacts={"state@1.0.0": "s3://test/state.jar"},
            )
            plan = execution.plan
            if entrypoint == "train-sagemaker":
                monkeypatch.chdir(root)
                channels = plan.parameter_input_channels(client)
                mount_parameter_channels(client, channels, root / "input/data")
                channels += [
                    {
                        "ChannelName": channel,
                        "DataSource": {"S3DataSource": {"S3Uri": uri}},
                    }
                    for channel, uri in plan.committed_input_channels().items()
                ]
                pipeline.run_target = plan.target(plan.root)
                executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
                executor.algorithm_pipeline = pipeline
                executor._s3_client = client
                executor._partition_cache_channel_names_by_root = {}
                executor._build_pipeline_benchmark_contract = lambda: {}
                executor.training_job_definition = {
                    "HyperParameters": {"s3_uri_metadata": f"s3://test/{name}/metadata"},
                    "InputDataConfig": channels,
                }
                executor._add_algorithm_pipeline_as_hyperparameter()
                payload = json.loads(client.objects[f"{name}/metadata/pipeline.json"][0])
                for uri in payload["context"]["domain_model_jar_s3_uris"]:
                    registry.artifacts[uri] = client.objects[uri.removeprefix("s3://test/")][0]
                worker = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
                worker.sagemaker_env = SimpleNamespace(
                    input_dir=root / "input",
                    hyperparameters={
                        "s3_uri_algorithm_jar": f"s3://test/{name}.jar",
                    },
                )
                worker._s3_client = client
                worker._load_algorithm_pipeline_hyperparameter = lambda: payload
                worker._get_algorithm_definition = lambda _: definition
                worker._download_algorithm_jar = lambda path, uri: registry.download(uri, Path(path))
                worker._get_metadata_dir = lambda: str(root / "metadata")
                worker._get_output_dir = lambda: str(root / "output")
                pipeline = worker.rebuild_algorithm_pipeline()
        assert set(plan.produce) == {name + "@1.0.0"}
        assert len(pipeline.algorithm_pipeline_context.additional_jar_files) == 1
        pipeline.algorithm_pipeline_context = pipeline.algorithm_pipeline_context._replace(max_threads=1)
        assert pipeline.algorithm_pipeline_context.training_execution.plan == plan
        assert (
            pipeline.algorithm_pipeline_context.additional_jar_files[0].read_bytes()
            == artifacts["s3://test/domain.jar"]
        )
        for channel, uri in plan.committed_input_channels().items():
            for partition in plan.generations[plan.root].inputs["train"].partitions:
                directory = (
                    root / "input/data" / channel / partition.data_uri[len(uri) :]
                    if entrypoint != "train"
                    else root / "input/data/events" / partition.data_uri[len("s3://test/parent-events/") :]
                )
                directory.mkdir(parents=True)
                (directory / "_SUCCESS").touch()
                rows = (
                    [{"request_time": "2000-09-22T00:15:00Z"}]
                    if partition.label.minute == 15
                    else [
                        {"parameter_id": "training_cutoff_time_20000922T001500Z-patch"},
                        {"parameter_id": "training_cutoff_time_20000922T001500Z-rollover"},
                        {"request_time": "2000-09-22T00:30:00Z"},
                    ]
                )
                if exact:
                    rows = [{"parameter_id": "training_cutoff_time_20000922T000000Z-baseline"}]
                    if history == "logged_stale":
                        rows.append({"parameter_id": "training_cutoff_time_20000922T003000Z-fast"})
                    elif history == "unknown_id":
                        rows = [{"parameter_id": "training_cutoff_time_20000921T233000Z-never-published"}]
                    elif history == "same_cutoff":
                        rows = [{"parameter_id": "training_cutoff_time_20000922T000000Z-never-published"}]
                elif history == "gap":
                    rows = [{"request_time": "2000-09-22T00:30:00Z"}]
                for row in rows:
                    row.setdefault("request_time", partition.label.strftime("%Y-%m-%dT%H:%M:%SZ"))
                (directory / "part-00000.jsonl").write_text("\n".join(json.dumps(row) for row in rows) + "\n")
        if history == "missing_baseline":
            with pytest.raises(ValueError, match="No replay snapshot before"):
                pipeline.run_all(target="parameters")
            continue
        if history == "gap":
            with pytest.raises(CalledProcessError):
                pipeline.run_all(target="parameters")
            log = Path(pipeline.metadata_path()) / "encode" / "hotvect-offline-utils.log"
            assert "History has no state available" in log.read_text()
            continue
        result = pipeline.run_all(target="parameters")
        assert result["train"]["training_command"]
        assert Path(pipeline.parameter_file_path()).read_text() == repr(expected)
        assert result["published_parameters"][plan.root]["child_parameter_ids"] == {"state": current_id}
        composition = json.loads(Path(pipeline._write_fixed_composition("predict")).read_text())
        assert composition["algorithms"]["state@1.0.0"]["parameter"]["uri"].endswith(
            "/training_cutoff_time_20000921T234500Z-earliest/training_cutoff_time_20000921T234500Z-earliest-snapshot.zip"
        )
        if entrypoint == "scheduled":
            repeated = freeze_preparation(
                spec=spec,
                algorithm=registry.resolve(name, "1.0.0"),
                resolve_algorithm=registry.resolve,
                store=store,
                algorithm_definitions=registry.definitions,
                execution_profile=lambda *args: profile,
                data_environment="test",
                source_inputs=inputs,
            )
            assert repeated.bindings[plan.root].parameter_id == result["parameter_version"]
            assert observe_ready_inputs(repeated, source_inputs=inputs, parameter_store=store).ready == set()
            assert repeated.ready_jobs(ready_inputs=set(), running=set(), attempt_id="repeat") == []
    assert len([key for key in client.objects if key.startswith("final/state/")]) == len(published)
