"""Databricks Python-task bootstrap for the Spark state runner; no UC output volume."""

import argparse
import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile


def invoke(spark, runner_jar, arguments):
    """Load the runner on the driver without installing a Workspace JAR library."""
    jvm, gateway = spark.sparkContext._jvm, spark.sparkContext._gateway
    thread = jvm.java.lang.Thread.currentThread()
    parent = thread.getContextClassLoader()
    urls = gateway.new_array(jvm.java.net.URL, 1)
    urls[0] = jvm.java.io.File(str(runner_jar)).toURI().toURL()
    loader = jvm.java.net.URLClassLoader.newInstance(urls, parent)
    try:
        thread.setContextClassLoader(loader)
        types = gateway.new_array(jvm.java.lang.Class, 2)
        types[0] = jvm.java.lang.Class.forName("org.apache.spark.sql.SparkSession")
        types[1] = jvm.java.lang.Class.forName("[Ljava.lang.String;")
        method = loader.loadClass("com.hotvect.spark.SparkStateGeneration").getMethod("run", types)
        strings = gateway.new_array(jvm.java.lang.String, len(arguments))
        for index, value in enumerate(arguments):
            strings[index] = value
        values = gateway.new_array(jvm.java.lang.Object, 2)
        values[0], values[1] = spark._jsparkSession, strings
        method.invoke(None, values)
    finally:
        thread.setContextClassLoader(parent)
        loader.close()


def generate(
    spark,
    workspace,
    *,
    runner_jar,
    operation,
    algorithm_jar,
    algorithm_definition,
    request,
    metadata_path,
    additional_jars="",
):
    from databricks.sdk.service.workspace import ImportFormat

    document = json.loads(Path(request).read_text())
    remote = Path(document["destination_dir"]).parent
    if remote != Path(metadata_path).parent:
        raise ValueError("State output and metadata must belong to the same attempt")
    with TemporaryDirectory(prefix="hotvect-state-") as directory:
        root = Path(directory)

        def copy(source, name):
            target = root / name
            shutil.copyfile(source, target)
            return str(target)

        runner = copy(runner_jar, "runner.jar")
        algorithm = copy(algorithm_jar, "algorithm.jar")
        definition = (
            copy(algorithm_definition, "definition.json")
            if algorithm_definition.lower().endswith(".json")
            else algorithm_definition
        )
        jars = [
            copy(path, f"domain-{index}.jar")
            for index, path in enumerate(additional_jars.split(",") if additional_jars else [])
        ]
        for index, source in enumerate(document["sources"].values()):
            if "root" in source and source["root"].startswith("/Workspace/"):
                old = Path(source["root"])
                local = root / f"source-{index}"
                if old.is_dir():
                    shutil.copytree(old, local)
                else:
                    shutil.copyfile(old, local)
                source["root"] = str(local)
                for part in source.get("partitions", []):
                    part["path"] = str(local / Path(part["path"]).relative_to(old))
        document["destination_dir"] = str(root / "output")
        local_request = root / "request.json"
        local_request.write_text(json.dumps(document))
        invoke(
            spark,
            runner,
            [
                operation,
                "--algorithm-jar",
                algorithm,
                "--algorithm-definition",
                definition,
                "--request",
                str(local_request),
                "--metadata-path",
                str(root / "metadata"),
                "--additional-jars=" + ",".join(jars),
            ],
        )
        archive = root / "result.zip"
        with ZipFile(archive, "w", compression=ZIP_DEFLATED) as result:
            for name in ("output", "metadata"):
                for file in sorted((root / name).rglob("*")):
                    if file.is_file():
                        result.write(file, file.relative_to(root).as_posix())
        with archive.open("rb") as stream:
            workspace.workspace.upload(
                str(remote / "result.zip").removeprefix("/Workspace"), stream, format=ImportFormat.RAW, overwrite=True
            )


def main():
    from databricks.sdk import WorkspaceClient
    from pyspark.sql import SparkSession

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=["generate-snapshot", "generate-patch"])
    for name in ("runner-jar", "algorithm-jar", "algorithm-definition", "request", "metadata-path"):
        parser.add_argument("--" + name, required=True)
    parser.add_argument("--additional-jars", default="")
    generate(SparkSession.builder.getOrCreate(), WorkspaceClient(), **vars(parser.parse_args()))


if __name__ == "__main__":
    main()
