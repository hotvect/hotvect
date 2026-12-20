import io
import json
from pathlib import PurePosixPath
from types import SimpleNamespace
from zipfile import ZipFile

import pytest

from hotvect.databricks_state import DatabricksStateJob

pytest.importorskip("databricks.sdk.errors")
ROOT = "/Volumes/test/state/artifacts/worker"
BASE = f"{ROOT}/runs/123/same-attempt"


class Files:
    def __init__(self):
        self.data = {}
        self.directories = set()

    def create_directory(self, path):
        self.directories.add(path)

    def upload(self, path, stream, *, overwrite, use_parallel):
        assert overwrite and not use_parallel
        self.data[path] = stream.read()

    def download(self, path):
        return SimpleNamespace(contents=io.BytesIO(self.data[path]))

    def list_directory_contents(self, root):
        paths = sorted(set(self.data) | self.directories)
        for path in paths:
            child = PurePosixPath(path)
            if str(child.parent) == root:
                yield SimpleNamespace(name=child.name, is_directory=path in self.directories)


@pytest.fixture
def job():
    return DatabricksStateJob(SimpleNamespace(files=Files()), 123, ROOT)


def prepare(job, tmp_path, **overrides):
    jar = tmp_path / "algorithm.jar"
    jar.write_bytes(b"algorithm")
    request = {
        "training_cutoff_time": "2000-11-20T01:00:00Z",
        "sources": {"offers": {"table": "dev.catalogue.offers"}},
        "destination_dir": str(tmp_path / "output"),
    }
    args = dict(
        operation="generate-snapshot",
        algorithm_jar=jar,
        algorithm_definition="algorithm",
        request=request,
        attempt="same-attempt",
    )
    return job.prepare(**(args | overrides))


def test_prepare_stages_the_attempt_and_resubmission_returns_its_run(job, tmp_path):
    first = prepare(job, tmp_path)
    assert prepare(job, tmp_path) == first
    parameters = first["parameters"]
    files = job.workspace.files.data
    staged = json.loads(files[parameters["request"]])
    assert staged["sources"] == {"offers": {"table": "dev.catalogue.offers"}}
    assert staged["destination_dir"] == first["destination_dir"] == f"{BASE}/output"
    assert files[parameters["algorithm_jar"]] == b"algorithm"
    submissions = []

    def submit(job_id, **kwargs):
        submissions.append((job_id, kwargs))
        return SimpleNamespace(response=SimpleNamespace(run_id=15))

    job.workspace.jobs = SimpleNamespace(run_now=submit)
    assert job.submit(first) == 15
    assert submissions == [(123, {"job_parameters": parameters, "idempotency_token": "same-attempt"})]


def test_file_definition_and_ordered_jars_are_staged_with_the_attempt(job, tmp_path):
    definition = tmp_path / "definition.json"
    definition.write_bytes(b'{"algorithm_name":"example"}')
    first, second = tmp_path / "a.jar", tmp_path / "b.jar"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    params = prepare(job, tmp_path, algorithm_definition=definition, additional_jars=(second, first))["parameters"]
    files = job.workspace.files.data
    assert params["algorithm_definition"].startswith(BASE + "/")
    assert files[params["algorithm_definition"]] == definition.read_bytes()
    jars = params["additional_jars"].split(",")
    assert all(path.startswith(BASE + "/") for path in jars)
    assert [files[path] for path in jars] == [b"second", b"first"]


def test_selected_file_partitions_and_download(job, tmp_path):
    raw = tmp_path / "input"
    raw.mkdir()
    selected = raw / "one.parquet"
    selected.write_bytes(b"chosen")
    (raw / "two.parquet").write_bytes(b"other")
    request = {
        "training_cutoff_time": "2000-11-20T01:00:00Z",
        "destination_dir": str(tmp_path / "output"),
        "sources": {
            "events": {
                "root": str(raw),
                "partition_duration": "PT1H",
                "partitions": [{"path": str(selected), "start": "2000-11-20T00:00:00Z"}],
            }
        },
    }
    invocation = prepare(job, tmp_path, request=request)
    files = job.workspace.files
    staged = json.loads(files.data[invocation["parameters"]["request"]])["sources"]["events"]
    assert staged["root"].startswith("/Volumes/")
    assert files.data[staged["partitions"][0]["path"]] == b"chosen"
    assert b"other" not in files.data.values()
    out = invocation["destination_dir"]
    files.create_directory(out + "/nested")
    files.data[out + "/nested/state.json"] = b"payload"
    files.data[invocation["parameters"]["metadata_path"] + "/metadata.json"] = b"{}"
    job.download(invocation, tmp_path / "output", tmp_path / "meta")
    assert (tmp_path / "output/nested/state.json").read_bytes() == b"payload"
    assert (tmp_path / "meta/metadata.json").read_bytes() == b"{}"


@pytest.mark.parametrize(
    "lifecycle,result,expected",
    [
        ("RUNNING", None, "InProgress"),
        ("TERMINATED", "SUCCESS", "Completed"),
        ("TERMINATED", "FAILED", "Failed"),
        ("TERMINATED", "CANCELED", "Stopped"),
        ("INTERNAL_ERROR", None, "Failed"),
    ],
)
def test_run_reports_databricks_state(job, lifecycle, result, expected):
    state = SimpleNamespace(
        life_cycle_state=SimpleNamespace(value=lifecycle),
        result_state=SimpleNamespace(value=result) if result else None,
        state_message="detail",
    )
    response = SimpleNamespace(state=state, run_page_url="https://workspace/run/77", tasks=[SimpleNamespace(run_id=78)])
    job.workspace.jobs = SimpleNamespace(
        get_run=lambda run_id: response, get_run_output=lambda task: SimpleNamespace(error="missing READ VOLUME")
    )
    status, reason, url = job.run(77)
    assert status == expected and url == response.run_page_url
    assert bool(reason) == (expected in {"Stopped", "Failed"})
    if result == "FAILED":
        assert reason == "FAILED: missing READ VOLUME"


def test_rejects_symlink_and_remote_parent_segments(job, tmp_path):
    request = {"destination_dir": "out", "sources": {"a": {"root": "/Volumes/dev/schema/vol/../elsewhere"}}}
    with pytest.raises(ValueError, match="absolute Unity Catalog"):
        prepare(job, tmp_path, request=request)
    link = tmp_path / "link"
    link.symlink_to(tmp_path / "outside")
    request["sources"]["a"] = {"root": str(link)}
    with pytest.raises(ValueError, match="symbolic link"):
        prepare(job, tmp_path, request=request)


class WorkspaceFiles:
    def __init__(self):
        self.data = {}

    def mkdirs(self, path):
        assert path.startswith("/Users/app/state/")

    def upload(self, path, stream, *, format, overwrite):
        assert format.value == "RAW" and overwrite
        self.data[path] = stream.read()

    def download(self, path, *, format):
        assert format.value == "AUTO"
        return io.BytesIO(self.data[path])


def test_workspace_transport_stages_history_and_downloads_compressed_results(tmp_path):
    workspace = SimpleNamespace(workspace=WorkspaceFiles())
    job = DatabricksStateJob(workspace, 123, workspace_root="/Workspace/Users/app/state")
    history = tmp_path / "history"
    history.mkdir()
    (history / "prior.zip").write_bytes(b"published")
    request = {"destination_dir": "output", "sources": {"published_parameter_history": {"root": str(history)}}}
    prepared = prepare(job, tmp_path, request=request)
    data = workspace.workspace.data
    document = json.loads(data[prepared["parameters"]["request"].removeprefix("/Workspace")])
    root = document["sources"]["published_parameter_history"]["root"]
    assert data[(root + "/prior.zip").removeprefix("/Workspace")] == b"published"
    archive = io.BytesIO()
    with ZipFile(archive, "w") as result:
        result.writestr("output/state/state.json", b"[]")
        result.writestr("metadata/metadata.json", b'{"rows":0}')
    remote = str(PurePosixPath(prepared["destination_dir"]).parent / "result.zip").removeprefix("/Workspace")
    data[remote] = archive.getvalue()
    local = tmp_path / "local"
    local.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(local, target_is_directory=True)
    job.download(prepared, alias / "result", alias / "metadata")
    assert (local / "result/state/state.json").read_bytes() == b"[]"
    assert json.loads((local / "metadata/metadata.json").read_bytes()) == {"rows": 0}

    unsafe = local / "unsafe"
    unsafe.mkdir()
    (unsafe / "state").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic link"):
        job.download(prepared, alias / "unsafe", alias / "metadata")
    assert not (tmp_path / "state.json").exists()

    for bad in ("output/../../outside", "/output/state.json", "elsewhere/file"):
        archive = io.BytesIO()
        with ZipFile(archive, "w") as result:
            result.writestr(bad, b"bad")
        data[remote] = archive.getvalue()
        with pytest.raises(ValueError, match="Invalid Databricks result entry"):
            job.download(prepared, tmp_path / "result", tmp_path / "metadata")
