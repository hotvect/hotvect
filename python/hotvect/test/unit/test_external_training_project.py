import hashlib
import io
import json
import subprocess
import sys
import zipfile
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import Stubber

from hotvect.offline.task import DirectAlgorithmSource
from hotvect.pyhotvect import AlgorithmPipeline
from hotvect.test.unit.test_algorithm_python_project import DEFINITION, PREDICTIONS, make_jar, pipeline
from hotvect.test.unit.test_external_python_projects import (
    config_for,
    git_source,
    make_archive,
    mock_https,
    project_files,
)

TRAINER = b"""import importlib.util
import json
import sys
from pathlib import Path
from helper import VALUE
assert importlib.util.find_spec('hotvect') is None
paths = [Path(arg) for arg in sys.argv[1:]]
assert all(path.is_absolute() for path in paths)
output, encoded, schema, definition, jar, scratch, parameters, project = paths
assert Path.cwd() == project
assert Path(sys.prefix) == project / '.venv'
assert encoded.is_dir() and schema.is_file() and jar.is_file() and parameters.is_dir()
assert 'project' in json.loads(definition.read_text())['training']
(scratch / 'scratch.txt').write_text('temporary')
output.mkdir(parents=True)
(output / 'model.json').write_text(json.dumps({'value': VALUE, 'python': sys.executable}))
"""
TRAINING_COMMAND = '"{{ python_executable }}" train.py ' + " ".join(
    '"{{ ' + name + ' }}"'
    for name in (
        "parameter_output_path",
        "encoded_data_file_path",
        "encoded_schema_description_file_path",
        "algorithm_definition_path",
        "algorithm_jar_path",
        "scratch_dir",
        "encode_parameter_path",
        "python_project_path",
    )
)


@pytest.fixture(autouse=True)
def uv_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    monkeypatch.setenv("UV_OFFLINE", "1")


@pytest.fixture(params=["git", "https", "s3"])
def training_source(request, tmp_path, monkeypatch):
    files = project_files() | {"train.py": TRAINER}
    if request.param == "git":
        yield git_source(tmp_path, files=files)
    else:
        content = make_archive(files, prefix="trainer/")
        fragment = f"#sha256={hashlib.sha256(content).hexdigest()}&subdirectory=trainer"
        if request.param == "https":
            download, _ = mock_https(monkeypatch, content)
            yield "https://example.test/trainer.zip" + fragment
            download.assert_called_once()
        else:
            client = boto3.client(
                "s3",
                aws_access_key_id="testing",
                aws_secret_access_key="testing",
                region_name="eu-central-1",
            )
            monkeypatch.setattr(boto3, "client", lambda service: client)
            with Stubber(client) as stubber:
                stubber.add_response("head_object", {"ContentLength": len(content)})
                stubber.add_response(
                    "get_object",
                    {
                        "Body": StreamingBody(io.BytesIO(content), len(content)),
                        "ContentLength": len(content),
                    },
                )
                yield "s3://project-bucket/trainer.zip" + fragment
                stubber.assert_no_pending_responses()


def train(p):
    Path(p.encoded_data_file_path()).mkdir(parents=True, exist_ok=True)
    schema = Path(p.encoded_schema_description_file_path())
    schema.parent.mkdir(parents=True, exist_ok=True)
    schema.write_text("schema")
    Path(p.metadata_path()).mkdir(parents=True, exist_ok=True)
    p._write_algorithm_definition()
    return p.train()


def test_external_training_runs_and_reuses_environment_across_dates(tmp_path, training_source):
    p = pipeline(
        tmp_path,
        {"include_defaults": False},
        extra_definition={"training": {"command": TRAINING_COMMAND, "project": training_source}},
        include_project=False,
    )
    first = train(p)
    model = json.loads((Path(p.parameter_file_path()) / "model.json").read_text())
    assert model == {"value": 42, "python": first["python_project"]["python_executable"]}
    assert first["python_project"]["source"]["url"] == training_source
    ready = Path(model["python"]).parents[2] / ".hotvect-ready"
    prepared_at = ready.stat().st_mtime_ns
    later = AlgorithmPipeline(p.algorithm_pipeline_context, "test-algo", date(2000, 1, 2), None)
    assert train(later)["python_project"] == first["python_project"]
    assert ready.stat().st_mtime_ns == prepared_at


def test_training_override_selects_external_project_without_changing_bundled_metrics(
    tmp_path,
):
    source = git_source(tmp_path, files={"train.py": TRAINER})
    original = pipeline(
        tmp_path,
        {"include_defaults": False, "functions": ["evaluation/custom_metrics.py:sum_reward"]},
        {"python/train.py": "raise AssertionError('bundled trainer must not run')"},
        extra_definition={"training": {"command": TRAINING_COMMAND}},
    )
    p = AlgorithmPipeline(
        original.algorithm_pipeline_context,
        ("test-algo", {"training": {"project": source}}),
        original.training_cutoff_time,
        None,
    )
    training = train(p)
    prediction_path = Path(p.test_result_file_path())
    prediction_path.mkdir(parents=True, exist_ok=True)
    (prediction_path / "part-00000.jsonl").write_text(json.dumps(PREDICTIONS) + "\n")
    evaluation = p.evaluate(True)
    assert evaluation["sum_reward"] == {"value": 30}
    assert training["python_project"]["source"]["resolved_commit"] == source.split("@")[-1].split("#")[0]
    assert evaluation["python_projects"]["algorithm"]["source"] == {"jar_path": "python"}
    assert (
        training["python_project"]["python_executable"]
        != evaluation["python_projects"]["algorithm"]["python_executable"]
    )


def test_external_trainer_installs_its_declared_dependency(tmp_path, monkeypatch):
    project = tmp_path / "trainer"
    project.mkdir()
    wheel_name = "trainer_dependency-1.0.0-py3-none-any.whl"
    distribution = "trainer_dependency-1.0.0.dist-info"
    with zipfile.ZipFile(project / wheel_name, "w") as wheel:
        files = {
            "trainer_dependency.py": "VALUE = 123\n",
            f"{distribution}/METADATA": "Metadata-Version: 2.1\nName: trainer-dependency\nVersion: 1.0.0\n",
            f"{distribution}/WHEEL": "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        }
        files[f"{distribution}/RECORD"] = "".join(f"{name},,\n" for name in [*files, f"{distribution}/RECORD"])
        for name, content in files.items():
            wheel.writestr(name, content)
    (project / "pyproject.toml").write_text(
        '[project]\nname = "trainer"\nversion = "1.0.0"\nrequires-python = ">=3.11"\n'
        'dependencies = ["trainer-dependency==1.0.0"]\n'
        f'[tool.uv.sources]\ntrainer-dependency = {{path = "{wheel_name}"}}\n'
    )
    (project / "train.py").write_bytes(
        TRAINER.replace(b"from helper import VALUE", b"from trainer_dependency import VALUE")
    )
    subprocess.run(["uv", "lock", "--offline", "--python", sys.executable], cwd=project, check=True)
    content = make_archive({file.name: file.read_bytes() for file in project.iterdir()})
    mock_https(monkeypatch, content)
    p = pipeline(
        tmp_path,
        {},
        extra_definition={
            "training": {
                "command": TRAINING_COMMAND,
                "project": f"https://example.test/trainer.zip#sha256={hashlib.sha256(content).hexdigest()}",
            }
        },
        include_project=False,
    )
    train(p)
    assert json.loads((Path(p.parameter_file_path()) / "model.json").read_text())["value"] == 123


def test_sagemaker_rebuild_runs_external_training_and_shared_evaluation(tmp_path, monkeypatch):
    from hotvect.sagemaker.execution import OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER, SagemakerAlgorithmPipelineRebuilder

    project_source = git_source(tmp_path, files={"train.py": TRAINER})
    original = pipeline(
        tmp_path,
        config_for(project_source),
        extra_definition={"training": {"command": TRAINING_COMMAND, "project": project_source}},
        include_project=False,
    )
    definition_path = tmp_path / "definition.json"
    definition_path.write_text(json.dumps(original.algorithm_definition))
    source = DirectAlgorithmSource(original.algorithm_jar_path(), definition_path)
    monkeypatch.setattr(
        "hotvect.sagemaker.execution.materialize_offline_algorithm_source",
        lambda *a, **kw: source,
    )
    manifest_directory = tmp_path / "metadata" / "offline-source"
    manifest_directory.mkdir(parents=True)
    (manifest_directory / "manifest.json").write_text(
        json.dumps({"source": {"algorithm_jar_s3_uri": "s3://bucket/root.jar"}})
    )
    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder.sagemaker_env = SimpleNamespace(
        hyperparameters={OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER: "s3://bucket/source.json"}
    )
    rebuilder._s3_client = None
    rebuilder._get_metadata_dir = lambda: str(tmp_path / "metadata")
    rebuilder._rebuild_algorithm_pipeline_context = lambda *_: original.algorithm_pipeline_context
    rebuilder._load_algorithm_pipeline_hyperparameter = lambda: {
        "params": {
            "training_cutoff_time": "2000-01-01T00:00:00+00:00",
            "parameter_version": original.parameter_version,
            "execute_performance_test": False,
            "encode_test_data": False,
            "execute_audit": False,
            "run_target": "evaluate",
            "data_environment": "production",
            "ran_at": original.ran_at,
        }
    }
    rebuilt = rebuilder.rebuild_algorithm_pipeline()
    training = train(rebuilt)
    evaluation = rebuilt.evaluate(True)
    assert evaluation["retained_value"]["value"] == 84
    assert training["python_project"] == evaluation["python_projects"]["shared"]


@pytest.mark.parametrize("source", [None, "", {}, "git+https://example.test/repo.git@"])
def test_invalid_training_source_fails_at_construction(tmp_path, source):
    with pytest.raises(ValueError):
        pipeline(tmp_path, {}, extra_definition={"training": {"command": TRAINING_COMMAND, "project": source}})


def test_training_project_requires_command(tmp_path):
    with pytest.raises(ValueError, match="training.project requires training.command"):
        pipeline(
            tmp_path, {}, extra_definition={"training": {"project": f"git+https://example.test/repo.git@{'a' * 40}"}}
        )


def test_cached_parameters_do_not_prepare_training_project(tmp_path, monkeypatch):
    p = pipeline(
        tmp_path,
        {},
        extra_definition={
            "training": {"command": TRAINING_COMMAND, "project": f"https://example.test/trainer.zip#sha256={'a' * 64}"}
        },
    )
    monkeypatch.setattr(
        "hotvect.pyhotvect.as_locally_available_content",
        lambda *args: "cached-parameters.zip",
    )
    p._prepare_python_project = Mock(side_effect=AssertionError("must not prepare"))
    assert "skipped" in p.train()


def test_invalid_archive_does_not_run_bundled_trainer(tmp_path, monkeypatch):
    mock_https(monkeypatch, make_archive(project_files() | {"train.py": TRAINER}))
    p = pipeline(
        tmp_path,
        {},
        {"python/train.py": "raise AssertionError('bundled trainer must not run')"},
        extra_definition={
            "training": {"command": TRAINING_COMMAND, "project": f"https://example.test/trainer.zip#sha256={'0' * 64}"}
        },
    )
    with pytest.raises(ValueError, match="SHA-256"):
        train(p)
    assert not (Path(p.parameter_file_path()) / "model.json").exists()


def test_parent_training_project_does_not_apply_to_child(tmp_path):
    from hotvect.pyhotvect import AlgorithmPipelineContext

    parent = DEFINITION | {
        "dependencies": ["child"],
        "training": {"command": TRAINING_COMMAND, "project": f"git+https://example.test/repo.git@{'a' * 40}"},
    }
    child = DEFINITION | {"algorithm_name": "child", "training": {"command": "child-trainer"}}
    jar = make_jar(tmp_path / "algorithm.jar", {"child-algorithm-definition.json": json.dumps(child)}, parent)
    context = AlgorithmPipelineContext(jar, tmp_path / "data", tmp_path / "meta", tmp_path / "out")
    p = AlgorithmPipeline(context, "test-algo", date(2000, 1, 1), None)
    assert "project" not in p.dependency_pipelines["child"].algorithm_definition["training"]


def test_sagemaker_stages_local_projects_for_root_and_dependency(tmp_path, monkeypatch):
    import shutil
    from unittest.mock import MagicMock
    from urllib.parse import urlsplit

    from hotvect.sagemaker.execution import (
        OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER,
        SagemakerAlgorithmPipelineRebuilder,
        SagemakerTrainingExecutor,
    )

    project_source = git_source(tmp_path, files={"train.py": TRAINER})
    definition = DEFINITION | {
        "training": {"command": TRAINING_COMMAND, "project": project_source},
        "evaluation": config_for(project_source),
        "dependencies": ["child"],
    }
    child = DEFINITION | {
        "algorithm_name": "child",
        "training": {"command": TRAINING_COMMAND, "project": str(tmp_path / "repository" / "evaluator")},
    }
    jar = make_jar(
        tmp_path / "algorithm.jar",
        {"child-algorithm-definition.json": json.dumps(child)},
        definition,
        include_project=False,
    )
    from hotvect.pyhotvect import AlgorithmPipelineContext

    context = AlgorithmPipelineContext(jar, tmp_path / "data", tmp_path / "meta", tmp_path / "out")
    original = AlgorithmPipeline(context, "test-algo", date(2000, 1, 1), evaluation_func=None)
    objects = {}
    client = MagicMock()
    client.upload_file.side_effect = lambda *, Filename, Bucket, Key: objects.update(
        {(Bucket, Key): Path(Filename).read_bytes()}
    )
    client.download_file.side_effect = lambda *, Filename, Bucket, Key: Path(Filename).write_bytes(
        objects[(Bucket, Key)]
    )
    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor._s3_client = client
    executor.algorithm_pipeline = original
    executor.training_job_definition = {
        "HyperParameters": {"s3_uri_metadata": "s3://bucket/job/metadata"},
        "AlgorithmSpecification": {"TrainingImage": "registry.example/hotvect:12.2.0"},
    }
    executor._prepare_algorithm_source_for_sagemaker_execution()
    manifest_uri = executor.hyperparameters[OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER]
    manifest = json.loads(objects[("bucket", urlsplit(manifest_uri).path.lstrip("/"))])
    assert manifest["source"]["algorithm_definition"] == original.algorithm_definition
    frozen = manifest["python_project_sources"]
    assert frozen[project_source].startswith("s3://")
    assert frozen[child["training"]["project"]].startswith("s3://")
    assert original.algorithm_definition["training"]["project"] == project_source
    shutil.rmtree(tmp_path / "repository")
    monkeypatch.setattr(boto3, "client", lambda *_: client)
    rebuilder = SagemakerAlgorithmPipelineRebuilder.__new__(SagemakerAlgorithmPipelineRebuilder)
    rebuilder._s3_client = client
    rebuilder.sagemaker_env = SimpleNamespace(
        hyperparameters=executor.hyperparameters, input_dir=str(tmp_path / "remote-input")
    )
    rebuilder._get_metadata_dir = lambda: str(tmp_path / "remote-meta")
    rebuilder._get_output_dir = lambda: str(tmp_path / "remote-out")
    rebuilder._load_algorithm_pipeline_hyperparameter = lambda: {
        "params": {
            "training_cutoff_time": "2000-01-01T00:00:00+00:00",
            "parameter_version": original.parameter_version,
            "execute_performance_test": False,
            "encode_test_data": False,
            "execute_audit": False,
            "run_target": "evaluate",
            "data_environment": "production",
            "ran_at": original.ran_at,
        },
        "context": {},
    }
    rebuilt = rebuilder.rebuild_algorithm_pipeline()
    for node in (rebuilt, rebuilt.dependency_pipelines["child"]):
        metadata = train(node)
        assert metadata["python_project"]["source"]["url"].startswith("s3://")
        assert json.loads((Path(node.parameter_file_path()) / "model.json").read_text())["value"] == 42


def test_remote_shared_child_projects_do_not_become_parent_overrides(tmp_path):
    from unittest.mock import MagicMock
    from urllib.parse import urlsplit

    from hotvect.pyhotvect import AlgorithmPipelineContext
    from hotvect.sagemaker.execution import OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER, SagemakerTrainingExecutor

    source = git_source(tmp_path, files={"train.py": TRAINER})
    definition = DEFINITION | {"dependencies": {"child@1.0.0": {"scope": "shared"}}}
    child = DEFINITION | {"algorithm_name": "child", "training": {"command": TRAINING_COMMAND, "project": source}}
    jar = make_jar(tmp_path / "algorithm.jar", {"child-algorithm-definition.json": json.dumps(child)}, definition)
    context = AlgorithmPipelineContext(
        jar, tmp_path / "data", tmp_path / "meta", tmp_path / "out", shared_algorithm_jars={"child@1.0.0": jar}
    )
    original = AlgorithmPipeline(context, "test-algo", date(2000, 1, 1), evaluation_func=None)
    objects = {}
    client = MagicMock()
    client.upload_file.side_effect = lambda *, Filename, Bucket, Key: objects.update(
        {(Bucket, Key): Path(Filename).read_bytes()}
    )
    executor = SagemakerTrainingExecutor.__new__(SagemakerTrainingExecutor)
    executor._s3_client = client
    executor.algorithm_pipeline = original
    executor.training_job_definition = {
        "HyperParameters": {"s3_uri_metadata": "s3://bucket/job/metadata"},
        "AlgorithmSpecification": {"TrainingImage": "registry.example/hotvect:12.2.0"},
    }
    executor._prepare_algorithm_source_for_sagemaker_execution()
    uri = executor.hyperparameters[OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER]
    manifest = json.loads(objects["bucket", urlsplit(uri).path.lstrip("/")])
    assert manifest["source"]["algorithm_definition"]["dependencies"] == {"child@1.0.0": {"scope": "shared"}}
    assert manifest["python_project_sources"][source].startswith("s3://")
