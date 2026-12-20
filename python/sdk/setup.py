import os

from setuptools import setup

# Keep the build account out of source archive headers on Unix.
sdist_options = {}
if os.name == "posix":
    import grp
    import pwd

    sdist_options = {"owner": pwd.getpwuid(0).pw_name, "group": grp.getgrgid(0).gr_name}

setup(options={"sdist": sdist_options})
