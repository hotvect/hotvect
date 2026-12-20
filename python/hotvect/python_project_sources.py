"""Resolve uv-style project URLs into source snapshots; no evaluation logic lives here."""

import fcntl
import hashlib
import os
import re
import stat
import subprocess
import tarfile
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit


def run_project_command(cmd, **kwargs):
    subprocess.run(cmd, check=True, **kwargs)


@dataclass(frozen=True)
class ProjectFile:
    content: bytes
    executable_bits: int


@dataclass(frozen=True)
class ProjectSource:
    url: str
    git: bool
    ref: str | None
    subdirectory: str
    sha256: str | None


def project_relative_path(value: str) -> PurePosixPath:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError(f"Expected a project-relative POSIX path, got {value!r}")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in value.split("/")):
        raise ValueError(f"Expected a project-relative POSIX path, got {value!r}")
    return path


def parse_project_source(source: str) -> ProjectSource:
    if not isinstance(source, str) or not source.strip():
        raise ValueError("A Python project source must be a path or URL string")
    git = source.startswith("git+")
    uri = urlsplit(source[4:] if git else source)
    fragments = parse_qsl(uri.fragment, keep_blank_values=True, strict_parsing=True)
    options = dict(fragments)
    if len(options) != len(fragments):
        raise ValueError("Project URL fragments must not repeat keys")
    if set(options) - {"subdirectory", "sha256"}:
        raise ValueError("Project URL fragments accept subdirectory and sha256")
    subdirectory = str(project_relative_path(options["subdirectory"])) if "subdirectory" in options else ""
    sha256 = options.get("sha256")
    if sha256 is not None and not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
        raise ValueError("Project URL sha256 must be a 64-character SHA-256 checksum")
    if uri.password or (uri.scheme in {"http", "https"} and uri.username):
        raise ValueError("Use runtime credentials, without credentials embedded in the project URL")
    ref = None
    if git:
        if uri.scheme not in {"https", "http", "ssh", "git", "file"}:
            raise ValueError("Git projects require a git+https, git+ssh, git+http, git+git or git+file URL")
        path = uri.path
        if "@" in path:
            path, ref = path.rsplit("@", 1)
            ref = unquote(ref)
            if not ref:
                raise ValueError("The Git reference after @ must not be empty")
        if sha256 is not None or uri.query:
            raise ValueError("Git project URLs accept @ref and #subdirectory, without archive checksums or queries")
        uri = uri._replace(path=path)
    elif uri.scheme not in {"", "file", "https", "s3"}:
        raise ValueError("Project sources must be local paths, file URLs, Git URLs, or HTTPS/S3 archives")
    if uri.scheme == "file" and uri.netloc not in {"", "localhost"}:
        raise ValueError("A file project URL must refer to the local filesystem")
    if uri.scheme in {"https", "http", "ssh", "git", "s3"} and (not uri.netloc or not uri.path.strip("/")):
        raise ValueError("A project URL requires a host and path")
    if not uri.scheme:
        uri = urlsplit(Path(unquote(uri.path)).expanduser().resolve().as_uri())
    return ProjectSource(
        urlunsplit(uri._replace(fragment="")), git, ref, subdirectory, sha256.lower() if sha256 else None
    )


def validate_project_source(source: str) -> None:
    parse_project_source(source)


def _project_file_name(name: str) -> str:
    relative = str(project_relative_path(name))
    if {".venv", ".hotvect-ready"} & set(PurePosixPath(relative).parts):
        raise ValueError(f"Python project must not contain runtime cache files: {name}")
    return relative


def read_project_files(archive: zipfile.ZipFile, prefix: str) -> dict[str, ProjectFile]:
    files = {}
    for info in archive.infolist():
        if not info.filename.startswith(prefix) or info.is_dir():
            continue
        relative = _project_file_name(info.filename[len(prefix) :])
        if stat.S_ISLNK(info.external_attr >> 16):
            raise ValueError(f"Python project must not contain symlinks: {info.filename}")
        if relative in files:
            raise ValueError(f"Duplicate Python project entry: {info.filename}")
        executable_bits = (info.external_attr >> 16) & 0o111 if info.create_system == 3 else 0
        files[relative] = ProjectFile(archive.read(info), executable_bits)
    return files


def _read_archive(path: Path, source: ProjectSource) -> tuple[dict[str, ProjectFile], dict]:
    provenance = {}
    prefix = source.subdirectory + "/" if source.subdirectory else ""
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            files = read_project_files(archive, prefix)
            if source.git:
                provenance["resolved_commit"] = archive.comment.decode("ascii")
    else:
        files = {}
        with tarfile.open(path) as archive:
            for member in archive:
                name = member.name.removeprefix("./")
                if prefix:
                    if not name.startswith(prefix):
                        continue
                    name = name[len(prefix) :]
                if member.isdir():
                    continue
                relative = _project_file_name(name)
                if not member.isfile():
                    raise ValueError(f"Python project must not contain symlinks or special files: {member.name}")
                if relative in files:
                    raise ValueError(f"Duplicate Python project entry: {member.name}")
                with archive.extractfile(member) as content:
                    files[relative] = ProjectFile(content.read(), member.mode & 0o111)
    # Source distributions commonly wrap their project in one archive directory.
    if not prefix and not source.git and files and "pyproject.toml" not in files:
        roots = {name.split("/", 1)[0] for name in files}
        if len(roots) == 1 and all("/" in name for name in files):
            prefix = roots.pop() + "/"
            files = {name[len(prefix) :]: file for name, file in files.items() if name.startswith(prefix)}
    return files, provenance


def _download_archive(uri: str, destination: Path) -> None:
    if urlsplit(uri).scheme == "s3":
        import boto3

        from hotvect.s3_utils import download_s3_file

        download_s3_file(uri, destination, boto3.client("s3"))
    else:
        import requests

        with requests.get(uri, stream=True, timeout=60) as response:
            response.raise_for_status()
            with destination.open("wb") as output:
                for chunk in response.iter_content(chunk_size=1024 * 1024):
                    output.write(chunk)


def _snapshot_directory(directory: Path, destination: Path, subdirectory: str = "") -> None:
    selected_directory = directory
    for part in PurePosixPath(subdirectory).parts:
        selected_directory /= part
        if selected_directory.is_symlink():
            raise ValueError(f"Python project must not contain symlinks: {selected_directory}")
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for parent, directories, filenames in os.walk(selected_directory):
            directories[:] = sorted(
                name for name in directories if name not in {".git", ".venv", "__pycache__", ".python-projects"}
            )
            for name in directories + sorted(filenames):
                path = Path(parent) / name
                if path.is_symlink():
                    raise ValueError(f"Python project must not contain symlinks: {path}")
                if path.is_file() and name != ".hotvect-ready":
                    relative = PurePosixPath(subdirectory, path.relative_to(selected_directory).as_posix())
                    archive.write(path, relative.as_posix())


def resolve_project_source(source: str, cache: Path, run) -> tuple[dict[str, ProjectFile], dict]:
    """Snapshot each source once in this output cache, including mutable Git refs."""
    parsed = parse_project_source(source)
    cache = cache.resolve() / "sources"
    cache.mkdir(parents=True, exist_ok=True)
    local_directory_subdirectory = ""
    if parsed.subdirectory and urlsplit(parsed.url).scheme == "file":
        local = Path(unquote(urlsplit(parsed.url).path))
        if local.is_dir():
            local_directory_subdirectory = parsed.subdirectory
    key_source = (parsed.url, parsed.git, parsed.ref, parsed.sha256)
    if local_directory_subdirectory:
        key_source += (local_directory_subdirectory,)
    key = hashlib.sha256(repr(key_source).encode()).hexdigest()
    archive_path = cache / f"{key}.zip"
    with (cache / f"{key}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not archive_path.exists():
            with tempfile.TemporaryDirectory(dir=cache) as temporary:
                temporary = Path(temporary)
                downloaded = temporary / "project.zip"
                if parsed.git:
                    repository = temporary / "repository"
                    env = os.environ | {"GIT_TERMINAL_PROMPT": "0"}
                    run(
                        cmd=["git", "init", "--bare", "--quiet", str(repository)],
                        env=env,
                    )
                    run(
                        cmd=[
                            "git",
                            "--git-dir",
                            str(repository),
                            "fetch",
                            "--depth=1",
                            "--",
                            parsed.url,
                            parsed.ref or "HEAD",
                        ],
                        env=env,
                    )
                    run(
                        cmd=[
                            "git",
                            "--git-dir",
                            str(repository),
                            "archive",
                            "--format=zip",
                            f"--output={downloaded}",
                            "FETCH_HEAD^{commit}",
                        ],
                        env=env,
                    )
                elif urlsplit(parsed.url).scheme == "file":
                    local = Path(unquote(urlsplit(parsed.url).path))
                    if local.is_dir():
                        if parsed.sha256:
                            raise ValueError("sha256 applies to archive bytes, not local directories")
                        _snapshot_directory(local, downloaded, parsed.subdirectory)
                    else:
                        downloaded.write_bytes(local.read_bytes())
                else:
                    _download_archive(parsed.url, downloaded)
                if parsed.sha256 and hashlib.sha256(downloaded.read_bytes()).hexdigest() != parsed.sha256:
                    raise ValueError("Python project archive SHA-256 does not match the URL checksum")
                downloaded.replace(archive_path)
    files, provenance = _read_archive(archive_path, parsed)
    return files, {"url": source, **provenance}


def snapshot_project_bindings(definitions, cache: Path, run, stage_archive) -> dict[str, str]:
    """Freeze external sources without changing definitions or dependency ownership."""
    from hotvect.evaluation.configuration import resolve_evaluation

    snapshots = {}

    def snapshot(source):
        if source in snapshots:
            return snapshots[source]
        parsed = parse_project_source(source)
        if not parsed.git and urlsplit(parsed.url).scheme in {"https", "s3"}:
            # Remote archives are used as addressed; callers pin bytes with a versioned URI or #sha256=.
            snapshots[source] = source
            return source
        files, provenance = resolve_project_source(source, cache, run)
        options = {"subdirectory": parsed.subdirectory} if parsed.subdirectory else {}
        if parsed.git and urlsplit(parsed.url).scheme != "file":
            url = "git+" + parsed.url + "@" + provenance["resolved_commit"]
        else:
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "project.zip"
                with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    for name, file in sorted(files.items()):
                        info = zipfile.ZipInfo(name)
                        info.create_system = 3
                        info.external_attr = (stat.S_IFREG | 0o644 | file.executable_bits) << 16
                        archive.writestr(info, file.content)
                url = stage_archive(path)
                options = {}
        snapshots[source] = url + ("#" + urlencode(options, quote_via=quote, safe="/") if options else "")
        return snapshots[source]

    for node in definitions:
        training = node.get("training", {})
        if "project" in training:
            snapshot(training["project"])
        if "evaluation" in node:
            config = node["evaluation"]
            _, functions, _ = resolve_evaluation(config)
            for name in sorted({entry.project for entry in functions if entry.project != "algorithm"}):
                snapshot(config["projects"][name])
    return snapshots
