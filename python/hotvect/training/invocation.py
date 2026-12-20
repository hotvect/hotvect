"""Shared setup for native train and each backtest invocation."""

import zipfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory

from hotvect.extra import config as hv_config
from hotvect.s3_utils import require_s3_uri


@dataclass(frozen=True)
class TrainingOptions:
    parameter_store: str | None = None
    publish: bool = False
    retrain: bool = False
    config: dict = field(default_factory=dict, repr=False)

    def __post_init__(self):
        if self.publish and not self.parameter_store:
            raise ValueError("--publish requires --parameter-store or parameter_store in Hotvect config")

    @classmethod
    def read(cls, *, parameter_store=None, publish=False, retrain=False):
        config = hv_config.try_load_config() or {}
        return cls(parameter_store or config.get("parameter_store"), publish, retrain, config)


def aws_session(config=None, *, role_arn=None):
    """One credential/region selection for discovery, uploads and submission."""
    import boto3

    config = (hv_config.try_load_config() or {}) if config is None else config
    aws = config.get("aws", {})
    session = boto3.Session(profile_name=aws.get("profile"), region_name=aws.get("region"))
    if role_arn:
        credentials = session.client("sts").assume_role(RoleArn=role_arn, RoleSessionName="HotvectTraining")[
            "Credentials"
        ]
        session = boto3.Session(
            aws_access_key_id=credentials["AccessKeyId"],
            aws_secret_access_key=credentials["SecretAccessKey"],
            aws_session_token=credentials["SessionToken"],
            region_name=session.region_name,
        )
    return session


def fetch_training_jar(s3, uri, destination):
    bucket, key = require_s3_uri(uri)
    response = s3.get_object(Bucket=bucket, Key=key)
    with response["Body"] as source, destination.open("wb") as output:
        while chunk := source.read(1024 * 1024):
            output.write(chunk)


@contextmanager
def training_graph(options, *, context, algorithm_definition, training_cutoff_time, data_environment, s3=None):
    """Resolve independent code once; keep downloaded JARs alive through execution/submission."""
    from dataclasses import replace

    from hotvect.offline.task import EmsHistorySource, FixedCompositionSource

    source = context.algorithm_source
    if isinstance(source, FixedCompositionSource) or (
        isinstance(source, EmsHistorySource) and source.composition_path is not None
    ):
        import json

        document = json.loads(source.composition_path.read_text())
        parameter_store = source.parameter_store or document.get("parameter_store")
        if parameter_store is None and "parameter_revisions" not in document:
            parameter_store = options.parameter_store
        source = replace(source, parameter_store=parameter_store)
        yield context._replace(algorithm_source=source), {}
        return
    if not options.parameter_store:
        yield context, {}
        return
    from hotvect.algorithm_inspection import inspect_algorithms
    from hotvect.experiment_management.algorithm_definitions import bundled_definitions
    from hotvect.experiment_management.hotvect_config import create_client_from_hotvect_config
    from hotvect.pyhotvect import read_algorithm_definition_from_jar

    if isinstance(algorithm_definition, tuple):
        name, override = algorithm_definition
    elif isinstance(algorithm_definition, dict):
        name, override = algorithm_definition["algorithm_name"], None
    else:
        name, override = algorithm_definition, None
    root_jar = Path(context.algorithm_jar_path).resolve()
    definition = read_algorithm_definition_from_jar(algorithm_name=name, algorithm_jar_path=root_jar)
    identity = f"{name}@{definition['algorithm_version']}"
    root_uri = root_jar.as_uri()

    @lru_cache(maxsize=1)
    def ems():
        return create_client_from_hotvect_config(config=options.config)

    with TemporaryDirectory(prefix="hotvect-shared-algorithms-") as directory:
        jars = {root_uri: root_jar}

        def definitions(algorithm_id, uri):
            nonlocal s3
            if uri not in jars:
                if s3 is None:
                    s3 = aws_session(options.config).client("s3")
                jars[uri] = Path(directory) / f"{len(jars)}.jar"
                fetch_training_jar(s3, uri, jars[uri])
            with zipfile.ZipFile(jars[uri]) as archive:
                return bundled_definitions(archive, algorithm_id.split("@", 1)[0])

        with inspect_algorithms(
            providers={identity: root_uri},
            resolve_algorithm=lambda name, version: ems().get_algorithm(name, version),
            definitions=definitions,
            training_cutoff_time=training_cutoff_time,
            data_environment=data_environment,
            overrides={identity: override} if override else {},
        ) as inspected:
            shared = {key: item.jar_uri for key, item in inspected.items() if key != identity}
        yield context._replace(shared_algorithm_jars={key: jars[uri] for key, uri in shared.items()}), shared


def prepare_invocation(pipeline, options, *, s3=None, shared_artifacts=None, target=None):
    if not options.parameter_store:
        return
    from hotvect.parameter_store import ParameterStore
    from hotvect.training.execution import prepare_training

    source = pipeline.algorithm_pipeline_context.algorithm_source
    from hotvect.offline.task import EmsHistorySource, FixedCompositionSource

    explicit = isinstance(source, FixedCompositionSource) or (
        isinstance(source, EmsHistorySource) and source.composition_path is not None
    )
    if explicit and options.publish:
        raise ValueError(
            "--publish is not supported with an explicit offline composition; publish generated artifacts separately"
        )
    if not explicit:
        if s3 is None and options.parameter_store.startswith("s3://"):
            s3 = aws_session(options.config).client("s3")
        execution = prepare_training(
            pipeline,
            ParameterStore(options.parameter_store, client=s3),
            shared_artifacts=shared_artifacts,
            publish=options.publish,
            retrain=options.retrain,
            target=target,
        )
        pipeline.run_target = execution.target(pipeline)


def add_training_options(parser):
    parser.add_argument(
        "--parameter-store",
        help="file:// or s3:// parameter discovery root (default: parameter_store in Hotvect config)",
    )
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Publish new root/shared parameters to the parameter store after configured evaluation",
    )
    parser.add_argument(
        "--retrain",
        action="store_true",
        help="Retrain the requested root even when reusable parameters exist; private children still reuse or train as needed",
    )
