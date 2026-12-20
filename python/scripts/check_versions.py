"""Script to check that the versions have been updated correctly.

This script checks that all the versions match the target version as specified in the parameters.
It also checks that the version has changed in comparison to a previous revision.
Useful to run from the CI/CD. It only uses built-in libraries to make easy to run it.
It assumes that git is installed in the system.
"""

import subprocess
import sys
import tomllib
from pathlib import Path

from _version_common import SDK_PYPROJECT, check_sdk_dependency, get_maven_revision, get_pyproject_version

MAIN_POM_PATH = Path("pom.xml")


def main():
    base_dir = Path(__file__).parent.parent.parent
    print(f"base_dir: {base_dir}")
    pyproject_path = base_dir / "python" / "pyproject.toml"

    if len(sys.argv) < 2:
        print("Usage: python check_versions.py <target_version> [git_rev]")
        sys.exit(1)

    target_version = sys.argv[1]
    git_rev = sys.argv[2] if len(sys.argv) >= 3 else None

    print(f"🔍 Target version: {target_version}")

    #  Check pyproject.toml
    try:
        for path in (pyproject_path, base_dir / SDK_PYPROJECT):
            py_version = get_pyproject_version(path)
            print(f"📦 {path.relative_to(base_dir)} => {py_version}")
            if py_version != target_version:
                raise ValueError(f"{path} version mismatch: {py_version} != {target_version}")
        check_sdk_dependency(pyproject_path, target_version)
    except Exception as e:
        print(f"❌ Failed to read pyproject.toml: {e}")
        sys.exit(1)

    # Check the root revision and that modules inherit it.
    maven_revision = get_maven_revision(base_dir / MAIN_POM_PATH)
    print(f"📄 {MAIN_POM_PATH} => {maven_revision}")
    if maven_revision != target_version:
        print(f"❌ Maven version mismatch: {maven_revision} != {target_version}")
        sys.exit(1)

    # Compare the release version at the target commit.
    if git_rev:
        file_at_revision = subprocess.check_output(
            ["git", "show", f"{git_rev}:python/pyproject.toml"], cwd=base_dir, text=True
        )
        old_version = tomllib.loads(file_at_revision)["project"]["version"]
        print(f"python/pyproject.toml at {git_rev} => {old_version}")
        if old_version == target_version:
            print(f"\n❌ Version has not changed from {git_rev}")
            sys.exit(1)
        else:
            print("✅ Version has changed from previous revision.")

    print("\n✅ All versions match.")


if __name__ == "__main__":
    main()
