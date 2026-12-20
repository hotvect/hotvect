import hashlib
import io
import json
import stat
import subprocess
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import boto3
import pytest
import requests
from botocore.response import StreamingBody
from botocore.stub import Stubber

from hotvect.evaluation.configuration import resolve_evaluation
from hotvect.evaluation.conversion import extract_evaluation
from hotvect.extra.commands.metrics import _load_evaluation_file, _quality_record_from_result
from hotvect.offline.task import DirectAlgorithmSource
from hotvect.pyhotvect import AlgorithmPipeline
from hotvect.python_project import prepare_external_python_project
from hotvect.test.unit.test_algorithm_python_project import EXAMPLE, pipeline, run

SHARED_CODE = """import importlib.util
from helper import VALUE
assert importlib.util.find_spec('hotvect') is None
def metric(path, multiplier=1):
    value = VALUE * multiplier
    return {'retained_value': {'value': value, 'ci95_lower': value - 1, 'ci95_upper': value + 1}}

def unscaled(path):
    return {'second_shared': metric(path)['retained_value']}
"""


@pytest.fixture(autouse=True)
def uv_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    monkeypatch.setenv("UV_OFFLINE", "1")


def project_files(value=42):
    return {
        "pyproject.toml": (EXAMPLE / "pyproject.toml").read_bytes(),
        "uv.lock": (EXAMPLE / "uv.lock").read_bytes(),
        "metric.py": SHARED_CODE.encode(),
        "helper.py": f"VALUE = {value}".encode(),
    }


def make_archive(files=None, *, prefix=""):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as archive:
        for name, content in (project_files() if files is None else files).items():
            archive.writestr(prefix + name, content)
    return output.getvalue()


def git_source(tmp_path, *, value=42, files=None):
    repository = tmp_path / "repository"
    directory = repository / "evaluator"
    directory.mkdir(parents=True)
    for name, content in (project_files(value) | (files or {})).items():
        (directory / name).write_bytes(content)
    subprocess.run(["git", "init", "--quiet", str(repository)], check=True)
    subprocess.run(["git", "-C", str(repository), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repository),
            "-c",
            "user.name=Hotvect Test",
            "-c",
            "user.email=hotvect-test@example.test",
            "commit",
            "--quiet",
            "-m",
            "Add evaluator",
        ],
        check=True,
    )
    revision = subprocess.check_output(["git", "-C", str(repository), "rev-parse", "HEAD"], text=True).strip()
    return f"git+{repository.as_uri()}@{revision}#subdirectory=evaluator"


def mock_https(monkeypatch, content):
    response = MagicMock()
    response.__enter__.return_value = response
    response.iter_content.return_value = [content[:19], content[19:]]
    download = Mock(return_value=response)
    monkeypatch.setattr(requests, "get", download)
    return download, response


def config_for(source):
    return {
        "include_defaults": False,
        "projects": {"shared": source},
        "functions": [{"project": "shared", "function": "metric.py:metric", "arguments": {"multiplier": 2}}],
    }


def test_git_metrics_coexist_with_bundled_metrics_and_defaults(tmp_path):
    source = git_source(tmp_path)
    config = config_for(source)
    config["include_defaults"] = True
    config["functions"].extend(["metric.py:metric", {"project": "shared", "function": "metric.py:unscaled"}])
    p = pipeline(tmp_path, config, {"python/metric.py": "def metric(path): return {'local_value': {'value': 7}}"})
    result = p.evaluate(True)
    assert result["retained_value"] == {"value": 84, "ci95_lower": 83, "ci95_upper": 85}
    assert result["second_shared"]["value"] == 42
    assert result["local_value"]["value"] == 7
    assert "roc_auc" in result and "ndcg_at_50" in result
    projects = result["python_projects"]
    assert projects["algorithm"]["python_executable"] != projects["shared"]["python_executable"]
    assert projects["shared"]["source"]["resolved_commit"] == source.split("@")[-1].split("#")[0]
    assert projects["algorithm"]["source"] == {"jar_path": "python"}
    assert config == result["evaluation_policy"]["metrics"]
    raw = {
        "algorithm_id": "test-algo@1.0.0",
        "test_data_time": "2000-01-01",
        "evaluate": result,
    }
    result_path = tmp_path / "result.json"
    result_path.write_text(json.dumps(raw))
    extracted = extract_evaluation(raw)
    assert extracted["retained_value"] == result["retained_value"]
    assert _quality_record_from_result(raw, extracted=extracted, file_path=result_path)["python_projects"] == projects
    assert _load_evaluation_file(str(result_path))["retained_value"] == result["retained_value"]
    assert not any("python_projects" in key for key in _load_evaluation_file(str(result_path)))


def test_returned_metric_names_are_unique_across_projects(tmp_path):
    config = config_for(git_source(tmp_path))
    config["functions"].append("metric.py:summary")
    p = pipeline(tmp_path, config, {"python/metric.py": "def summary(path): return {'retained_value': {'value': 9}}"})
    with pytest.raises(ValueError, match="duplicate metric 'retained_value'"):
        p.evaluate(True)


def test_https_project_without_bundled_code_is_cached_across_dates(tmp_path, monkeypatch):
    content = make_archive(prefix="release/project/")
    download, response = mock_https(monkeypatch, content)
    source = (
        f"https://example.test/project.zip#sha256={hashlib.sha256(content).hexdigest()}&subdirectory=release/project"
    )
    p = pipeline(tmp_path, config_for(source), include_project=False)
    first = p.evaluate(True)
    assert first["retained_value"]["value"] == 84
    assert set(first["python_projects"]) == {"shared"}
    p.parameter_version = "last_test_date_2000-01-02"
    Path(p.test_result_file_path()).mkdir(parents=True)
    second = p.evaluate(True)
    assert second["python_projects"] == first["python_projects"]
    download.assert_called_once_with(source.split("#")[0], stream=True, timeout=60)
    response.raise_for_status.assert_called_once()


def test_s3_archive_runs_with_aws_sdk_credentials(tmp_path, monkeypatch):
    content = make_archive()
    source = f"s3://project-bucket/evaluator.zip#sha256={hashlib.sha256(content).hexdigest()}"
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
        p = pipeline(tmp_path, config_for(source), include_project=False)
        assert p.evaluate(True)["retained_value"]["value"] == 84
        stubber.assert_no_pending_responses()


def test_same_override_uses_identical_project_across_algorithms(tmp_path, monkeypatch):
    content = make_archive()
    download, _ = mock_https(monkeypatch, content)
    source = f"https://example.test/shared.zip#sha256={hashlib.sha256(content).hexdigest()}"
    shared_cache = tmp_path / "shared-output"
    results = []
    for name, value in (("control", 1), ("treatment", 999)):
        directory = tmp_path / name
        directory.mkdir()
        original = pipeline(directory, {}, {"python/helper.py": f"VALUE = {value}"})
        context = original.algorithm_pipeline_context._replace(output_base_path=shared_cache)
        p = AlgorithmPipeline(
            context,
            ("test-algo", {"evaluation": config_for(source)}),
            original.training_cutoff_time,
            None,
        )
        Path(p.test_result_file_path()).mkdir(parents=True, exist_ok=True)
        results.append(p.evaluate(True))
    assert results[0] == results[1]
    download.assert_called_once()


def test_git_source_download_and_environment_setup_are_serialized(tmp_path):
    source = git_source(tmp_path)
    calls = []

    def record(**kwargs):
        calls.append(kwargs["cmd"])
        run(**kwargs)

    with ThreadPoolExecutor(max_workers=2) as executor:
        projects = list(
            executor.map(
                lambda _: prepare_external_python_project(source, tmp_path / "cache", record),
                range(2),
            )
        )
    assert projects[0] == projects[1]
    assert sum(command[0] == "uv" for command in calls) == 1
    assert sum("fetch" in command for command in calls) == 1


def test_git_evaluator_can_execute_project_helper(tmp_path):
    source = git_source(tmp_path)
    repository = tmp_path / "repository"
    helper = repository / "evaluator" / "helper.sh"
    helper.write_text("#!/bin/sh\nprintf 42\n")
    helper.chmod(0o755)
    (helper.parent / "metric.py").write_text(
        "import subprocess\n"
        "from pathlib import Path\n"
        "def metric(path, multiplier=1):\n"
        "    value = int(subprocess.check_output([str(Path(__file__).with_name('helper.sh'))]))\n"
        "    return {'retained_value': {'value': value * multiplier}}\n"
    )
    subprocess.run(["git", "-C", str(repository), "add", "."], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repository),
            "-c",
            "user.name=Hotvect Test",
            "-c",
            "user.email=hotvect-test@example.test",
            "commit",
            "--quiet",
            "-m",
            "Add executable helper",
        ],
        check=True,
    )
    revision = subprocess.check_output(["git", "-C", str(repository), "rev-parse", "HEAD"], text=True).strip()
    source = f"git+{repository.as_uri()}@{revision}#subdirectory=evaluator"
    assert subprocess.check_output([str(helper)]) == b"42"

    p = pipeline(tmp_path, config_for(source), include_project=False)
    assert p.evaluate(True)["retained_value"] == {"value": 84}


def test_missing_git_revision_fails_without_using_repository_head(tmp_path):
    source = git_source(tmp_path).split("@", 1)[0] + "@" + "f" * 40 + "#subdirectory=evaluator"
    calls = []

    def record(**kwargs):
        calls.append(kwargs["cmd"])
        run(**kwargs)

    with pytest.raises(subprocess.CalledProcessError):
        prepare_external_python_project(source, tmp_path / "cache", record)
    assert not any(command[0] == "uv" for command in calls)
    assert not list((tmp_path / "cache").rglob("*.zip"))
    assert not list((tmp_path / "cache").rglob(".hotvect-ready"))


def test_external_evaluation_does_not_replace_training_project(tmp_path):
    config = config_for(git_source(tmp_path))
    p = pipeline(
        tmp_path,
        config,
        {"python/train.py": "from pathlib import Path\nimport sys\nPath(sys.argv[1]).mkdir(parents=True)"},
        extra_definition={"training": {"command": '"{{ python_executable }}" train.py "{{ parameter_output_path }}"'}},
    )
    Path(p.encoded_data_file_path()).mkdir(parents=True)
    training = p.train()
    evaluation = p.evaluate(True)
    assert training["python_project"]["source"] == {"jar_path": "python"}
    assert (
        training["python_project"]["python_executable"] != evaluation["python_projects"]["shared"]["python_executable"]
    )


def test_sagemaker_source_manifest_preserves_external_projects(tmp_path, monkeypatch):
    from hotvect.sagemaker.execution import OFFLINE_SOURCE_MANIFEST_HYPERPARAMETER, SagemakerAlgorithmPipelineRebuilder

    original = pipeline(tmp_path, config_for(git_source(tmp_path)), include_project=False)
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
    result = rebuilt.evaluate(True)
    assert result["retained_value"]["value"] == 84
    assert (
        result["python_projects"]["shared"]["source"]["resolved_commit"]
        == original.algorithm_definition["evaluation"]["projects"]["shared"].split("@")[-1].split("#")[0]
    )


@pytest.mark.parametrize(
    "source",
    [
        "git+https://github.com/example/project.git@",
        "https://example.test/project.zip#sha256=abc",
        "https://example.test/project.zip#subdirectory=a&subdirectory=b",
        "git+https://github.com/example/project.git#subdirectory=../secret",
        {"git": "https://github.com/example/project.git", "revision": "a" * 40},
        "ftp://example.test/project.zip",
        "https://user:secret@example.test/project.zip",
    ],
)
def test_invalid_sources_fail_before_execution(source):
    with pytest.raises(ValueError):
        resolve_evaluation(config_for(source))


@pytest.mark.parametrize(
    "config",
    [
        {"projects": []},
        {"projects": {"algorithm": "git+https://example.test/project.git"}},
        {"projects": {"../escape": "https://example.test/project.zip"}},
        {"metrics": {"roc_auc": {"project": "algorithm"}}},
        {"functions": [{"project": "unknown", "function": "metric.py:metric"}]},
        {"functions": [{"project": [], "function": "metric.py:metric"}]},
        {"metrics": {"python_projects": {"function": "metric.py:metric"}}},
    ],
)
def test_invalid_project_declarations_fail_early(config):
    with pytest.raises(ValueError):
        resolve_evaluation(config)


def test_disabled_external_metrics_do_not_download_a_project(tmp_path, monkeypatch):
    config = config_for(f"https://example.test/project.zip#sha256={'a' * 64}")
    config["functions"][0]["enabled"] = False
    monkeypatch.setattr(requests, "get", Mock(side_effect=AssertionError("must not download")))
    p = pipeline(tmp_path, config, include_project=False)
    assert p.evaluate(True) == {"evaluation_policy": {"metrics": config}}


def test_archive_checksum_failure_never_prepares_or_caches_project(tmp_path, monkeypatch):
    mock_https(monkeypatch, make_archive())
    source = f"https://example.test/project.zip#sha256={'0' * 64}"
    with pytest.raises(ValueError, match="SHA-256"):
        prepare_external_python_project(source, tmp_path / "cache", Mock(side_effect=AssertionError("must not run")))
    assert not list((tmp_path / "cache").rglob("*.zip"))
    assert not list((tmp_path / "cache").rglob(".hotvect-ready"))


def test_http_failure_propagates_without_an_environment(tmp_path, monkeypatch):
    _, response = mock_https(monkeypatch, b"")
    response.raise_for_status.side_effect = requests.HTTPError("403 Forbidden")
    source = f"https://example.test/project.zip#sha256={'0' * 64}"
    with pytest.raises(requests.HTTPError, match="403"):
        prepare_external_python_project(source, tmp_path / "cache", run)
    assert not list((tmp_path / "cache").rglob(".hotvect-ready"))


@pytest.mark.parametrize("entry", ["../escape.py", ".venv/file", ".hotvect-ready"])
def test_unsafe_remote_archive_is_rejected(tmp_path, monkeypatch, entry):
    content = make_archive(project_files() | {entry: b"unsafe"})
    mock_https(monkeypatch, content)
    source = f"https://example.test/project.zip#sha256={hashlib.sha256(content).hexdigest()}"
    with pytest.raises(ValueError):
        prepare_external_python_project(source, tmp_path / "cache", run)
    assert not (tmp_path / "escape.py").exists()


def test_remote_symlink_is_rejected(tmp_path, monkeypatch):
    output = io.BytesIO(make_archive())
    with zipfile.ZipFile(output, "a") as archive:
        link = zipfile.ZipInfo("helper-link.py")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        archive.writestr(link, "helper.py")
    content = output.getvalue()
    mock_https(monkeypatch, content)
    source = f"https://example.test/project.zip#sha256={hashlib.sha256(content).hexdigest()}"
    with pytest.raises(ValueError, match="symlinks"):
        prepare_external_python_project(source, tmp_path / "cache", run)


@pytest.mark.parametrize("kind", ["zip", "tar.gz"])
def test_archive_subdirectory_ignores_unrelated_symlinks(tmp_path, monkeypatch, kind):
    import tarfile

    output = io.BytesIO()
    if kind == "zip":
        with zipfile.ZipFile(output, "w") as archive:
            for name, content in project_files().items():
                archive.writestr(f"release/project/{name}", content)
            link = zipfile.ZipInfo("unrelated/link.py")
            link.create_system = 3
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(link, "target.py")
    else:
        with tarfile.open(fileobj=output, mode="w:gz") as archive:
            for name, content in project_files().items():
                entry = tarfile.TarInfo(f"release/project/{name}")
                entry.size = len(content)
                archive.addfile(entry, io.BytesIO(content))
            link = tarfile.TarInfo("unrelated/link.py")
            link.type = tarfile.SYMTYPE
            link.linkname = "target.py"
            archive.addfile(link)
    content = output.getvalue()
    mock_https(monkeypatch, content)
    source = (
        f"https://example.test/project.{kind}#sha256={hashlib.sha256(content).hexdigest()}"
        "&subdirectory=release/project"
    )

    from hotvect.python_project_sources import resolve_project_source

    files, _ = resolve_project_source(source, tmp_path / "cache", run)
    assert {name: file.content for name, file in files.items()} == project_files()


def test_local_directory_subdirectory_snapshots_only_selected_files(tmp_path):
    from hotvect.python_project_sources import resolve_project_source

    repository = tmp_path / "repository"
    selected = repository / "examples" / "algorithm-python-project"
    selected.mkdir(parents=True)
    for name, content in project_files().items():
        (selected / name).write_bytes(content)
    other = repository / "other-project"
    other.mkdir()
    for name, content in project_files(value=13).items():
        (other / name).write_bytes(content)
    unrelated = repository / "python" / "sdk"
    unrelated.mkdir(parents=True)
    (unrelated / "LICENSE").symlink_to(tmp_path / "license")
    (repository / "unrelated-large-file").write_bytes(b"not part of either project")
    cache = tmp_path / "cache"

    source = repository.as_uri() + "#subdirectory=examples/algorithm-python-project"
    files, _ = resolve_project_source(source, cache, run)
    assert {name: file.content for name, file in files.items()} == project_files()
    selected_archive = None
    for candidate in (cache / "sources").glob("*.zip"):
        with zipfile.ZipFile(candidate) as archive:
            if "examples/algorithm-python-project/pyproject.toml" in archive.namelist():
                selected_archive = candidate
                break
    assert selected_archive is not None
    with zipfile.ZipFile(selected_archive) as archive:
        assert set(archive.namelist()) == {f"examples/algorithm-python-project/{name}" for name in project_files()}

    other_files, _ = resolve_project_source(repository.as_uri() + "#subdirectory=other-project", cache, run)
    assert other_files["helper.py"].content == b"VALUE = 13"


def test_subdirectory_must_contain_a_locked_project(tmp_path, monkeypatch):
    content = make_archive(prefix="actual/")
    mock_https(monkeypatch, content)
    source = f"https://example.test/project.zip#sha256={hashlib.sha256(content).hexdigest()}&subdirectory=missing"
    with pytest.raises(ValueError, match="missing pyproject.toml"):
        prepare_external_python_project(source, tmp_path / "cache", run)


@pytest.mark.parametrize("reference", ["v1.2.3", "experiment/candidate", None])
def test_git_refs_resolve_once_per_output_cache(tmp_path, reference):
    from hotvect.python_project_sources import resolve_project_source

    pinned = git_source(tmp_path)
    repository = tmp_path / "repository"
    expected = subprocess.check_output(["git", "-C", str(repository), "rev-parse", "HEAD"], text=True).strip()
    if reference == "v1.2.3":
        subprocess.run(["git", "-C", str(repository), "tag", reference], check=True)
    elif reference:
        subprocess.run(["git", "-C", str(repository), "branch", reference], check=True)
    source = pinned.split("@", 1)[0] + ("@" + reference if reference else "") + "#subdirectory=evaluator"
    cache = tmp_path / "cache"
    files, metadata = resolve_project_source(source, cache, run)
    assert metadata["resolved_commit"] == expected
    assert files["helper.py"].content == b"VALUE = 42"
    # A later evaluation on this output cache must not refetch a moved ref.
    again = resolve_project_source(source, cache, Mock(side_effect=AssertionError("must not refetch")))
    assert again == (files, metadata)


@pytest.mark.parametrize("kind", ["directory", "file-directory", "zip", "tar.gz"])
def test_local_project_sources_run_in_locked_uv_environment(tmp_path, monkeypatch, kind):
    import tarfile

    project = tmp_path / "project"
    project.mkdir()
    for name, content in project_files().items():
        (project / name).write_bytes(content)
    if kind == "directory":
        monkeypatch.chdir(tmp_path)
        (project / ".venv").mkdir()
        (project / ".venv" / "ignored").write_text("local environment")
        source = "./project"
    elif kind == "file-directory":
        source = project.as_uri()
    elif kind == "zip":
        archive = tmp_path / "project.zip"
        archive.write_bytes(make_archive())
        source = archive.as_uri()
    else:
        archive = tmp_path / "project.tar.gz"
        with tarfile.open(archive, "w:gz") as stream:
            stream.add(project, arcname="project-1.0")
        source = archive.as_uri()
    p = pipeline(tmp_path, config_for(source), include_project=False)
    assert p.evaluate(True)["retained_value"]["value"] == 84


def test_https_archive_checksum_is_optional(tmp_path, monkeypatch):
    mock_https(monkeypatch, make_archive())
    p = pipeline(tmp_path, config_for("https://example.test/project.zip"), include_project=False)
    assert p.evaluate(True)["retained_value"]["value"] == 84


def test_remote_snapshot_stages_local_git_and_directory(tmp_path):
    from hotvect.python_project_sources import snapshot_project_bindings

    source = git_source(tmp_path)
    repository = tmp_path / "repository"
    project = repository / "evaluator"
    requested = source.split("@", 1)[0] + "#subdirectory=evaluator"
    uploaded = []

    def stage(path):
        uploaded.append(path.read_bytes())
        return "s3://bucket/snapshot.zip"

    definition = {"training": {"project": str(project), "command": "train"}, "evaluation": config_for(requested)}
    frozen = snapshot_project_bindings([definition], tmp_path / "cache", run, stage)
    assert frozen[definition["evaluation"]["projects"]["shared"]] == "s3://bucket/snapshot.zip"
    assert frozen[definition["training"]["project"]] == "s3://bucket/snapshot.zip"
    assert definition["training"]["project"] == str(project)
    with zipfile.ZipFile(io.BytesIO(uploaded[0])) as archive:
        assert archive.read("helper.py") == b"VALUE = 42"


def test_remote_snapshot_pins_git_tag_and_uses_archives_as_addressed(tmp_path, monkeypatch):
    from hotvect.python_project_sources import snapshot_project_bindings

    source = git_source(tmp_path)
    repository = tmp_path / "repository"
    subprocess.run(["git", "-C", str(repository), "tag", "v1.2.3"], check=True)
    commit = source.split("@", 1)[1].split("#", 1)[0]
    remote = "https://example.test/project.git"

    def git_run(cmd, **kwargs):
        # Use a real local Git server fixture for the requested remote transport.
        subprocess.run([repository.as_uri() if arg == remote else arg for arg in cmd], check=True, **kwargs)

    monkeypatch.setattr(requests, "get", Mock(side_effect=AssertionError("must not download")))
    definition = {
        "training": {"command": "train", "project": "git+" + remote + "@v1.2.3#subdirectory=evaluator"},
        "evaluation": config_for("https://example.test/project.zip"),
    }
    frozen = snapshot_project_bindings([definition], tmp_path / "cache", git_run, Mock(side_effect=AssertionError))
    assert frozen[definition["training"]["project"]] == "git+" + remote + "@" + commit + "#subdirectory=evaluator"
    assert frozen[definition["evaluation"]["projects"]["shared"]] == "https://example.test/project.zip"


def test_local_snapshot_excludes_its_own_output_cache(tmp_path):
    from hotvect.python_project_sources import resolve_project_source

    for name, content in project_files().items():
        (tmp_path / name).write_bytes(content)
    files, _ = resolve_project_source(str(tmp_path), tmp_path / ".python-projects", run)
    assert set(files) == set(project_files())


def test_frozen_project_binding_executes_after_original_source_is_removed(tmp_path, monkeypatch):
    import shutil

    from hotvect.python_project_sources import snapshot_project_bindings

    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    monkeypatch.setenv("UV_OFFLINE", "1")
    original = tmp_path / "project"
    original.mkdir()
    for name, content in project_files().items():
        (original / name).write_bytes(content)
    policy = config_for(str(original))

    def stage(path):
        saved = tmp_path / "staged.zip"
        shutil.copyfile(path, saved)
        return saved.as_uri()

    bindings = snapshot_project_bindings([{"evaluation": policy}], tmp_path / "freeze", run, stage)
    original.rename(tmp_path / "unavailable")
    worker = tmp_path / "worker"
    worker.mkdir()
    p = pipeline(worker, policy, include_project=False)
    p.algorithm_pipeline_context = p.algorithm_pipeline_context._replace(python_project_sources=bindings)
    result = p.evaluate(True)
    assert result["retained_value"]["value"] == 84
    assert result["python_projects"]["shared"]["project_sha256"]
    assert result["evaluation_policy"]["definition_sha256"]
