"""Submit a typed Spark state generator to a managed Databricks job."""

import io
import json
import logging
import shutil
import time
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from uuid import uuid4
from zipfile import ZipFile

logger = logging.getLogger(__name__)


def _volume_path(path):
    value = str(path)
    parts = PurePosixPath(value).parts
    if len(parts) < 5 or parts[:2] != ("/", "Volumes") or ".." in parts or str(PurePosixPath(value)) != value:
        raise ValueError(f"Expected an absolute Unity Catalog /Volumes/catalog/schema/volume path: {value}")
    return value


class DatabricksStateJob:
    def __init__(self, workspace, job_id, volume_root=None, *, workspace_root=None):
        if type(job_id) is not int or job_id <= 0:
            raise ValueError("databricks.job_id must be a positive integer")
        if (volume_root is None) == (workspace_root is None):
            raise ValueError("Configure exactly one of databricks.volume_root or databricks.workspace_root")
        self.job_id = job_id
        self.workspace_files = workspace_root is not None
        if self.workspace_files:
            path = PurePosixPath(workspace_root)
            if (
                path.parts[:3] != ("/", "Workspace", "Users")
                or len(path.parts) < 5
                or ".." in path.parts
                or str(path) != workspace_root
            ):
                raise ValueError("databricks.workspace_root must be /Workspace/Users/<owner>/<private folder>")
            self.root = workspace_root
        else:
            self.root = _volume_path(volume_root)
        self.workspace = workspace

    @classmethod
    def from_config(cls, config):
        section = config.get("databricks")
        if not isinstance(section, dict) or set(section) not in (
            {"job_id", "volume_root"},
            {"job_id", "workspace_root"},
        ):
            raise ValueError("Configure databricks.job_id and either volume_root or workspace_root")
        try:
            from databricks.sdk import WorkspaceClient
        except ModuleNotFoundError as error:
            if error.name not in {"databricks", "databricks.sdk"}:
                raise
            raise RuntimeError("Install hotvect[databricks] to submit Spark state generation") from error
        return cls(
            WorkspaceClient(),
            section["job_id"],
            section.get("volume_root"),
            workspace_root=section.get("workspace_root"),
        )

    def _mkdir(self, path):
        if self.workspace_files:
            self.workspace.workspace.mkdirs(path.removeprefix("/Workspace"))
        else:
            self.workspace.files.create_directory(path)

    def _upload(self, path, source):
        self._mkdir(str(PurePosixPath(path).parent))
        if self.workspace_files:
            from databricks.sdk.service.workspace import ImportFormat

            self.workspace.workspace.upload(
                path.removeprefix("/Workspace"), source, format=ImportFormat.RAW, overwrite=True
            )
        else:
            self.workspace.files.upload(path, source, overwrite=True, use_parallel=False)
        return path

    def _upload_file(self, local, remote):
        with Path(local).open("rb") as stream:
            return self._upload(remote, stream)

    def _stage_path(self, local, remote):
        if local.is_symlink():
            raise ValueError(f"Cannot stage a symbolic link as a Spark input: {local}")
        if local.is_dir():
            self._mkdir(remote)
            for item in sorted(local.iterdir()):
                self._stage_path(item, f"{remote}/{item.name}")
        elif local.is_file():
            self._upload_file(local, remote)
        else:
            raise ValueError(f"Spark input is neither a readable file nor a directory: {local}")

    def _source(self, source, remote):
        if "table" in source:
            return source
        source = dict(source)
        root = Path(source["root"])
        partitions = source.get("partitions")
        if root.parts[:2] == ("/", "Volumes"):
            _volume_path(root)
            for part in partitions or []:
                _volume_path(part["path"])
            return source
        remote = str(PurePosixPath(remote) / root.resolve().name)
        if partitions is None:
            self._stage_path(root, remote)
        else:
            selected = []
            for item in partitions:
                path = Path(item["path"])
                relative = path.resolve(strict=True).relative_to(root.resolve(strict=True))
                staged = str(PurePosixPath(remote) / relative)
                self._stage_path(path, staged)
                selected.append({**item, "path": staged})
            source["partitions"] = selected
        source["root"] = remote
        return source

    def prepare(self, *, operation, algorithm_jar, algorithm_definition, request, attempt, additional_jars=()):
        """Stage every input under the attempt's own directory. Re-preparing an attempt overwrites its files."""
        base = f"{self.root}/runs/{self.job_id}/{attempt}"
        destination = f"{base}/output"
        # Source names need not be path segments.
        sources = {
            name: self._source(source, f"{base}/sources/{index}")
            for index, (name, source) in enumerate(request["sources"].items())
        }
        remote_request = {**request, "sources": sources, "destination_dir": destination}
        definition = str(algorithm_definition)
        if isinstance(algorithm_definition, Path) or definition.lower().endswith(".json"):
            definition = self._upload_file(algorithm_definition, f"{base}/definition.json")
        jars = [self._upload_file(jar, f"{base}/lib/{index}.jar") for index, jar in enumerate(additional_jars)]
        parameters = {
            "operation": operation,
            "algorithm_jar": self._upload_file(algorithm_jar, f"{base}/algorithm.jar"),
            "algorithm_definition": definition,
            "request": self._upload(f"{base}/request.json", io.BytesIO(json.dumps(remote_request).encode())),
            "metadata_path": f"{base}/metadata",
            "additional_jars": ",".join(jars),
        }
        return {"attempt": attempt, "parameters": parameters, "destination_dir": destination}

    def submit(self, prepared):
        # Resubmitting an attempt, e.g. after a lost response, returns its existing run.
        response = self.workspace.jobs.run_now(
            self.job_id, job_parameters=prepared["parameters"], idempotency_token=prepared["attempt"]
        ).response
        if not response.run_id:
            raise RuntimeError(f"Databricks returned no run ID for {prepared['attempt']}")
        return response.run_id

    def run(self, run_id):
        run = self.workspace.jobs.get_run(run_id)
        state = run.state
        lifecycle = state.life_cycle_state.value
        result = state.result_state.value if state.result_state else None
        url = run.run_page_url
        if lifecycle in {"PENDING", "QUEUED", "RUNNING", "TERMINATING", "WAITING_FOR_RETRY", "BLOCKED"}:
            return "InProgress", None, url
        if lifecycle == "TERMINATED" and result == "SUCCESS":
            return "Completed", None, url
        if lifecycle not in {"TERMINATED", "SKIPPED", "INTERNAL_ERROR"}:
            raise ValueError(f"Unknown Databricks lifecycle state {lifecycle}")
        detail = state.state_message
        if run.tasks and len(run.tasks) == 1 and result == "FAILED":
            # Jobs often reports only "Workload failed" on the parent run. The JAR task holds the driver error.
            from databricks.sdk.errors import NotFound, PermissionDenied

            try:
                task_output = self.workspace.jobs.get_run_output(run.tasks[0].run_id)
                detail = task_output.error or detail
            except (NotFound, PermissionDenied):
                pass  # The parent still provides the authoritative status and run URL.
        reason = f"{result or lifecycle}: {detail or ''}".rstrip(": ")
        return ("Stopped" if result == "CANCELED" else "Failed"), reason, url

    def _download_tree(self, remote, destination):
        destination.mkdir(parents=True, exist_ok=True)
        for item in self.workspace.files.list_directory_contents(remote):
            if not item.name or item.name in {".", ".."} or Path(item.name).name != item.name:
                raise ValueError(f"Invalid filename in Databricks output: {item.name!r}")
            target = destination / item.name
            if target.is_symlink():
                raise ValueError(f"Cannot replace a symbolic link with a Databricks output: {target}")
            path = f"{remote}/{item.name}"
            if item.is_directory:
                self._download_tree(path, target)
            else:
                # Co-locate temporary files for an atomic rename, even on another filesystem.
                with NamedTemporaryFile(dir=destination, delete=False) as output:
                    tmp = Path(output.name)
                try:
                    with self.workspace.files.download(path).contents as body, tmp.open("wb") as stream:
                        shutil.copyfileobj(body, stream, 1024 * 1024)
                    tmp.replace(target)
                finally:
                    tmp.unlink(missing_ok=True)

    def download(self, prepared, destination, metadata_path):
        if self.workspace_files:
            from databricks.sdk.service.workspace import ExportFormat

            roots = {"output": Path(destination).resolve(), "metadata": Path(metadata_path).resolve()}
            path = str(PurePosixPath(prepared["destination_dir"]).parent / "result.zip")
            with (
                self.workspace.workspace.download(path.removeprefix("/Workspace"), format=ExportFormat.AUTO) as source,
                NamedTemporaryFile() as archive,
            ):
                shutil.copyfileobj(source, archive, 1024 * 1024)
                archive.flush()
                with ZipFile(archive.name) as result:
                    for entry in result.infolist():
                        parts = PurePosixPath(entry.filename).parts
                        if len(parts) < 2 or parts[0] not in roots or ".." in parts:
                            raise ValueError(f"Invalid Databricks result entry: {entry.filename}")
                        if entry.is_dir():
                            continue
                        target = roots[parts[0]].joinpath(*parts[1:])
                        if target.resolve() != target:
                            raise ValueError(f"Cannot replace a symbolic link with a Databricks output: {target}")
                        target.parent.mkdir(parents=True, exist_ok=True)
                        with result.open(entry) as data, target.open("wb") as output:
                            shutil.copyfileobj(data, output, 1024 * 1024)
            return
        self._download_tree(prepared["destination_dir"], Path(destination))
        self._download_tree(prepared["parameters"]["metadata_path"], Path(metadata_path))

    def generate(
        self, *, operation, algorithm_jar, algorithm_definition, request_path, metadata_path, additional_jars=()
    ):
        request = json.loads(Path(request_path).read_bytes())
        destination = Path(request["destination_dir"])
        prepared = self.prepare(
            operation=operation,
            algorithm_jar=algorithm_jar,
            algorithm_definition=algorithm_definition,
            request=request,
            attempt=uuid4().hex,
            additional_jars=additional_jars,
        )
        run_id = self.submit(prepared)
        logger.info("Submitted Databricks run %s", run_id)
        first = True
        while True:
            status, reason, url = self.run(run_id)
            if first and url:
                print(f"Databricks run {run_id}: {url}", flush=True)
                first = False
            if status == "Completed":
                self.download(prepared, destination, metadata_path)
                return
            if status != "InProgress":
                raise RuntimeError(f"Databricks run {run_id} {status}: {reason} ({url})")
            time.sleep(10)
