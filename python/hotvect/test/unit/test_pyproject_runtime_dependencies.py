import tomllib
from pathlib import Path


def test_hotvect_runtime_declares_direct_runtime_dependencies() -> None:
    pyproject_path = Path(__file__).resolve().parents[3] / "pyproject.toml"
    pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))

    from packaging.requirements import Requirement

    dependencies = {Requirement(value).name for value in pyproject["project"]["dependencies"]}
    assert {"packaging", "jsonpointer"} <= dependencies
