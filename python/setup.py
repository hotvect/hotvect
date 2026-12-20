# -*- coding: utf-8 -*-
import os
from pathlib import Path

from setuptools import find_namespace_packages, find_packages, setup
from setuptools.command.build_py import build_py as _build_py

# Keep the build account out of source archive headers on Unix.
sdist_options = {}
if os.name == "posix":
    import grp
    import pwd

    sdist_options = {"owner": pwd.getpwuid(0).pw_name, "group": grp.getgrgid(0).gr_name}


class build_py(_build_py):
    def build_package_data(self) -> None:
        # Direct wheel builds reuse build/lib. Drop retired package data before
        # setuptools copies the staged package, and refresh files with older mtimes.
        staged = Path(self.build_lib) / "hotvect"
        source = Path(self.get_package_dir("hotvect"))
        if staged.is_dir() and not staged.samefile(source):
            outputs = {Path(name) for name in self.get_outputs(include_bytecode=False)}
            for path in staged.rglob("*"):
                if path.is_file() and path not in outputs:
                    path.unlink()
            self.force = True

        super().build_package_data()


packages = sorted(
    set(find_packages(exclude=("tests", "docs")) + find_namespace_packages(include=["hotvect.mcp.bundled_docs.docs*"]))
)


setup(
    name="hotvect",
    options={"sdist": sdist_options},
    packages=packages,
    include_package_data=True,
    license_files=["LICENSE", "LICENSE.roc-comparison", "NOTICE"],
    scripts=[
        "bin/hv",
        "bin/hv-qa",
        "bin/hv-ext",
        "bin/hv-mcp",
        "bin/catboost_train",
        "bin/sagemaker-entrypoint",
    ],
    cmdclass={"build_py": build_py},
)
