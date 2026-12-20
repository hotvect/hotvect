"""Common helpers for version-related scripts.

This module intentionally uses only the Python standard library so scripts can be run directly in CI
without activating a project virtual environment.
"""

from __future__ import annotations

import re
import tomllib
import xml.etree.ElementTree as ET
from pathlib import Path

SEMVER_RE = re.compile(r"^\d+\.\d+\.\d+$")
SDK_PYPROJECT = Path("python/sdk/pyproject.toml")

POM_NS = {"mvn": "http://maven.apache.org/POM/4.0.0"}
MAVEN_VERSION = "${revision}${changelist}"


def is_semver(version: str) -> bool:
    return bool(SEMVER_RE.fullmatch(version))


def parse_semver(version: str) -> tuple[int, int, int]:
    if not is_semver(version):
        raise ValueError(f"Version must match X.Y.Z, got: {version}")
    major, minor, patch = version.split(".")
    return int(major), int(minor), int(patch)


def bump_semver(version: str, bump_kind: str) -> str:
    major, minor, patch = parse_semver(version)
    if bump_kind == "major":
        return f"{major + 1}.0.0"
    if bump_kind == "minor":
        return f"{major}.{minor + 1}.0"
    if bump_kind == "patch":
        return f"{major}.{minor}.{patch + 1}"
    raise ValueError(f"Unknown bump kind: {bump_kind}")


def get_pyproject_version(pyproject_path: Path) -> str:
    with pyproject_path.open("rb") as f:
        pyproject = tomllib.load(f)
    return pyproject["project"]["version"]


def check_sdk_dependency(pyproject_path: Path, sdk_version: str) -> None:
    with pyproject_path.open("rb") as f:
        dependencies = tomllib.load(f)["project"]["dependencies"]
    if f"hotvect-sdk=={sdk_version}" not in dependencies:
        raise ValueError(f"{pyproject_path} must depend on hotvect-sdk=={sdk_version}")


def _check_module_versions(pom: Path, project: ET.Element) -> None:
    modules = project.findall("mvn:modules/mvn:module", POM_NS)
    modules += project.findall("mvn:profiles/mvn:profile/mvn:modules/mvn:module", POM_NS)
    for module in sorted({entry.text.strip() for entry in modules}):
        module_pom = pom.parent / module / "pom.xml"
        child = ET.parse(module_pom).getroot()
        parent_version = child.findtext("mvn:parent/mvn:version", namespaces=POM_NS)
        if child.find("mvn:version", POM_NS) is not None or parent_version != MAVEN_VERSION:
            raise ValueError(f"{module_pom} must inherit its version using {MAVEN_VERSION} in <parent>")
        _check_module_versions(module_pom, child)


def get_maven_revision(pom: Path) -> str:
    project = ET.parse(pom).getroot()
    if project.findtext("mvn:version", namespaces=POM_NS) != MAVEN_VERSION:
        raise ValueError(f"{pom} must use {MAVEN_VERSION} as its project version")
    revision = project.findtext("mvn:properties/mvn:revision", default="", namespaces=POM_NS)
    if not is_semver(revision):
        raise ValueError(f"{pom} must set <revision> to a release version (X.Y.Z)")
    if project.findtext("mvn:properties/mvn:changelist", namespaces=POM_NS) != "":
        raise ValueError(f"{pom} must set an empty <changelist>")
    _check_module_versions(pom, project)
    return revision
