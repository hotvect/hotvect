"""Run a scheduled Spark state generator as a managed Databricks job and publish its finished parameters."""

import json
import shutil
from datetime import datetime, timedelta, timezone
from functools import cached_property
from pathlib import Path
from tempfile import TemporaryDirectory

from hotvect.input_revisions import Generation
from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext
from hotvect.s3_utils import require_s3_uri
from hotvect.schedule.aws import read_json
from hotvect.schedule.jobs import JobObservation
from hotvect.source_uri import file_path, table_name
from hotvect.training.invocation import fetch_training_jar


def _location(name, uri):
    if uri.startswith("table:"):
        return {"table": table_name(uri)}
    if uri.startswith("file:"):
        return {"root": str(file_path(uri))}
    raise ValueError(f"Databricks input {name} requires a table or file URI; got {uri}")


class DatabricksTrainingJobs:
    """The job integration for attempts recorded with backend "databricks"."""

    def __init__(self, config, s3, store):
        self.config = config
        self.s3 = s3
        self.store = store

    @cached_property
    def spark(self):
        from hotvect.databricks_state import DatabricksStateJob

        return DatabricksStateJob.from_config(self.config.raw_config)

    def _domain_jars(self, directory, uris):
        jars = []
        for index, uri in enumerate(uris):
            path = directory / f"domain-{index}.jar"
            if not path.exists():
                fetch_training_jar(self.s3, uri, path)
            jars.append(path)
        return jars

    def backend_profile(self, pipeline):
        if pipeline.algorithm_definition.get("generator_runtime") != "spark":
            return None
        if pipeline.algorithm_definition.get("dependencies"):
            raise ValueError(
                f"A Databricks state job requires one independently packageable state: {pipeline.algorithm_id_slug()}"
            )
        # Each Spark JAR invocation generates one state. Distinct producers cannot share that invocation.
        return {
            "backend": "databricks",
            "algorithm": pipeline.algorithm_id_slug(),
            "domain_model_jar_s3_uris": self.config.domain_model_jar_s3_uris,
        }

    def _read(self, name, filename):
        return read_json(self.s3, *require_s3_uri(f"{self.config.jobs_prefix}/{name}/{filename}"))

    def _save(self, name, filename, value):
        bucket, key = require_s3_uri(f"{self.config.jobs_prefix}/{name}/{filename}")
        self.s3.put_object(
            Bucket=bucket, Key=key, Body=json.dumps(value, sort_keys=True).encode(), ContentType="application/json"
        )

    def prepare(self, plan, preparation, name, *, dry_run=False):
        node = preparation.nodes[plan.root]
        if set(plan.produce) != {plan.root}:
            raise ValueError(f"A Databricks state job requires one independently packageable state: {plan.root}")
        output = plan.produce[plan.root]
        if not output.publish:
            raise ValueError("A scheduled Databricks state must publish its parameter for downstream consumers")
        # The manifest is saved after staging, so a recovered attempt submits exactly what it staged.
        prior = self._read(name, "databricks.json")
        if prior is not None:
            return {"databricks": prior["prepared"]}
        requires_parameter_history = node.definition.get("patch_requires_parameter_history", False)
        if type(requires_parameter_history) is not bool:
            raise ValueError("patch_requires_parameter_history must be a boolean")
        request = self._request(node)
        if dry_run:
            return {"databricks": None}
        with TemporaryDirectory(prefix="hotvect-spark-plan-") as directory:
            root = Path(directory)
            if node.generation.artifact_type == "patch" and requires_parameter_history:
                if "published_parameter_history" in request["sources"]:
                    raise ValueError("published_parameter_history is reserved for the scheduled patch base")
                base = node.generation.base_training_cutoff_time
                history = root / "published-parameter-history"
                self.store.localize_replay_history(
                    node.definition, start=base, end=base + timedelta(microseconds=1), destination=history
                )
                request["sources"]["published_parameter_history"] = {"root": str(history)}
            jar = root / "algorithm.jar"
            fetch_training_jar(self.s3, node.provider, jar)
            effective = root / "definition.json"
            effective.write_text(json.dumps(node.definition))
            prepared = self.spark.prepare(
                operation=f"generate-{node.generation.artifact_type}",
                algorithm_jar=jar,
                algorithm_definition=effective,
                request=request,
                attempt=name,
                additional_jars=self._domain_jars(root, node.profile.get("domain_model_jar_s3_uris", [])),
            )
        # Use the same production timestamp if the job is recovered days later.
        timestamp = name.rsplit("-", 3)[1]
        manifest = {
            "definition": node.definition,
            "generation": node.generation.to_dict(),
            "parameter_id": output.parameter_id,
            "data_environment": plan.data_environment,
            "ran_at": datetime.strptime(timestamp, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc).isoformat(),
            "prepared": prepared,
        }
        self._save(name, "databricks.json", manifest)
        return {"databricks": prepared}

    @staticmethod
    def _request(node):
        # Admission has frozen and checked the input partitions. UC paths are resolved on the driver.
        generation = node.generation
        generation.require_complete()
        sources = {name: _location(name, uri) for name, uri in generation.static_inputs.items()}
        for name, window in generation.inputs.items():
            if window.start == window.end:
                continue  # Frozen for provenance; the other operation reads this source.
            partitions = [{"start": p.label.isoformat()} for p in window.partitions]
            location = _location(name, window.source_uri)
            if "root" in location:
                for entry, part in zip(partitions, window.partitions, strict=True):
                    entry["path"] = str(file_path(part.data_uri))
            sources[name] = {
                **location,
                "partition_duration": node.definition["source_data"][name]["partition_duration"],
                "partitions": partitions,
            }
        request = {
            "sources": sources,
            "training_cutoff_time": generation.training_cutoff_time.isoformat(),
            "destination_dir": "state",
        }
        if generation.artifact_type == "patch":
            request["base_training_cutoff_time"] = generation.base_training_cutoff_time.isoformat()
        return request

    @staticmethod
    def _pipeline(root, manifest):
        generation = Generation.from_dict(manifest["generation"])
        pipeline = AlgorithmPipeline(
            AlgorithmPipelineContext(root / "algorithm.jar", root / "data", root / "metadata", root / "output"),
            manifest["definition"],
            generation.training_cutoff_time,
            evaluation_func=None,
            parameter_version=manifest["parameter_id"],
            run_target="parameters",
            data_environment=manifest["data_environment"],
            ran_at=manifest["ran_at"],
        )
        pipeline.input_generation, pipeline._inputs_prepared = generation, True
        return pipeline

    def submit(self, name, config):
        run_id = self.spark.submit(config["databricks"])
        self._save(name, "databricks-run.json", {"run_id": run_id})

    def describe(self, name):
        receipt = self._read(name, "databricks-run.json")
        if receipt is None:
            return None
        status, reason, url = self.spark.run(receipt["run_id"])
        return JobObservation(status, reason or "", {"run_id": receipt["run_id"], "run_url": url})

    @staticmethod
    def retryable_failure(reason):
        return reason.split(":", 1)[0] == "INTERNAL_ERROR"

    def outputs(self, name, preparation, plan, *, dry_run):
        """Return only published, readable outputs. A dry run may leave publication pending."""
        manifest = self._read(name, "databricks.json")
        if manifest is None:
            raise FileNotFoundError(f"Missing Databricks invocation for {name}")
        path, parameter_id = plan.root, manifest["parameter_id"]
        requirement = preparation.requirement(path)
        uri = self.store.uri_for(requirement, parameter_id)
        try:
            binding = self.store.inspect(uri).bind(requirement)
        except FileNotFoundError:
            if dry_run:
                return None
            with TemporaryDirectory(prefix="hotvect-spark-result-") as directory:
                root = Path(directory)
                pipeline = self._pipeline(root, manifest)
                destination, metadata_dir = (Path(pipeline.state_output_path()), root / "spark-report")
                self.spark.download(manifest["prepared"], destination, metadata_dir)
                shutil.copyfile(metadata_dir / "metadata.json", pipeline._generate_state_metadata_parameter_path())
                pipeline._prepare_parameter_source(is_encode=False, package_path=pipeline.predict_parameter_file_path())
                binding = self.store.publish(Path(pipeline.materialize_predict_parameter_package()), requirement)
        return {path: {**binding.to_dict(), "uri": uri}}
