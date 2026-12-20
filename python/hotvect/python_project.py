"""Locked, algorithm-owned Python environments for offline training and evaluation."""

import fcntl
import hashlib
import json
import os
import platform
import shutil
import sys
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from hotvect.python_project_sources import ProjectFile, read_project_files, resolve_project_source

if TYPE_CHECKING:
    from hotvect.evaluation.configuration import EvaluatorDeclaration

PYTHON_PROJECT_PATH = "python"


def isolated_environment() -> dict[str, str]:
    env = os.environ.copy()
    for key in ("PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV"):
        env.pop(key, None)
    env["PYTHONNOUSERSITE"] = "1"
    return env


@dataclass(frozen=True)
class PythonProject:
    path: Path
    digest: str
    source: dict

    @property
    def python(self) -> Path:
        return self.path / ".venv" / "bin" / "python"

    def environment(self) -> dict[str, str]:
        env = isolated_environment()
        env["VIRTUAL_ENV"] = str(self.path / ".venv")
        env["PATH"] = str(self.python.parent) + os.pathsep + env.get("PATH", "")
        env["HOTVECT_PYTHON_EXECUTABLE"] = str(self.python)
        return env

    def metadata(self) -> dict:
        return {
            "source": self.source,
            "project_sha256": self.digest,
            "python_executable": str(self.python),
            "python_version": platform.python_version(),
        }

    def evaluate(
        self, functions: list["EvaluatorDeclaration"], prediction_path: Path, metadata_dir: Path, run
    ) -> list[dict]:
        """Return each function's named estimates in declaration order."""
        request = metadata_dir / "python-metrics-request.json"
        response = metadata_dir / "python-metrics-result.json"
        request.write_text(
            json.dumps(
                {
                    "project_path": str(self.path),
                    "prediction_path": str(prediction_path.resolve()),
                    "functions": [declaration.model_dump(exclude_unset=True) for declaration in functions],
                }
            )
        )
        worker = Path(__file__).with_name("_metric_worker.py")
        run(
            cmd=[str(self.python), "-I", str(worker), str(request), str(response)],
            cwd=str(self.path),
            env=self.environment(),
        )
        return json.loads(response.read_text())


def has_bundled_python_project(jar: Path) -> bool:
    """Inspect the JAR directory without unpacking the project or preparing its environment."""
    with zipfile.ZipFile(jar) as archive:
        return any(
            info.filename.startswith(PYTHON_PROJECT_PATH + "/") and not info.is_dir() for info in archive.infolist()
        )


def prepare_python_project(jar: Path, cache: Path, run) -> PythonProject | None:
    """Discover python/ in the JAR and prepare its locked environment once."""
    prefix = PYTHON_PROJECT_PATH + "/"
    with zipfile.ZipFile(jar) as archive:
        files = read_project_files(archive, prefix)
    if not files:
        return None
    return _prepare_project(files, cache, run, {"jar_path": PYTHON_PROJECT_PATH})


def prepare_external_python_project(source: str, cache: Path, run) -> PythonProject:
    files, provenance = resolve_project_source(source, cache, run)
    return _prepare_project(files, cache, run, provenance)


def _prepare_project(files: dict[str, ProjectFile], cache: Path, run, source: dict) -> PythonProject:
    for required in ("pyproject.toml", "uv.lock"):
        if required not in files:
            raise ValueError(f"Python project is missing {required}")

    digest = hashlib.sha256()
    for name, file in sorted(files.items()):
        digest.update(name.encode() + b"\0" + bytes([file.executable_bits]) + hashlib.sha256(file.content).digest())
    content_hash = digest.hexdigest()
    # Environments contain absolute paths and interpreter/platform-specific wheels.
    runtime_hash = hashlib.sha256(f"{sys.executable}:{sys.version}:{platform.platform()}".encode()).hexdigest()[:16]
    cache = cache.resolve()
    cache.mkdir(parents=True, exist_ok=True)
    key = f"{content_hash}-{runtime_hash}"
    target = cache / key
    with (cache / f"{key}.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ready = target / ".hotvect-ready"
        if not ready.exists():
            if target.exists():
                shutil.rmtree(target)
            for name, file in files.items():
                dest = target / name
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(file.content)
                if file.executable_bits:
                    dest.chmod(dest.stat().st_mode | file.executable_bits)
            env = isolated_environment()
            env["UV_PROJECT_ENVIRONMENT"] = str(target / ".venv")
            run(
                cmd=[
                    "uv",
                    "sync",
                    "--locked",
                    "--no-dev",
                    "--no-python-downloads",
                    "--python",
                    sys.executable,
                ],
                cwd=str(target),
                env=env,
            )
            ready.touch()
    return PythonProject(target, content_hash, source)
