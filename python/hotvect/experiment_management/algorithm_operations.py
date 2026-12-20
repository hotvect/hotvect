"""Initial training for one registered algorithm package."""

import json
from functools import partial

import boto3
from botocore.config import Config

from hotvect.experiment_management.hotvect_config import worker_registration_parameters
from hotvect.input_revisions import parse_time
from hotvect.schedule.config import ScheduleConfig
from hotvect.schedule.training import build_runtime


def register_parsers(subparsers):
    train = subparsers.add_parser(
        "train", help="Submit package training on SageMaker; the job publishes and registers parameters"
    )
    train.add_argument("--algorithm-name", required=True)
    train.add_argument("--algorithm-version", required=True)
    train.add_argument(
        "--training-cutoff-time",
        type=parse_time,
        help="Exact logical cutoff (ISO date or aware timestamp); omitted selects the latest eligible cutoff",
    )


def _session(config):
    aws = config.get("aws", {})
    return boto3.Session(profile_name=aws.get("profile"), region_name=aws.get("region"))


def train_algorithm(args, client):
    config = ScheduleConfig.read()
    registration = worker_registration_parameters(config.raw_config, url_override=args.url)
    session = _session(config.raw_config)
    api_config = Config(connect_timeout=5, read_timeout=30, retries={"mode": "standard", "total_max_attempts": 3})
    aws_client = partial(session.client, config=api_config)
    runtime = build_runtime(
        config,
        s3=aws_client("s3"),
        sagemaker=aws_client("sagemaker"),
        ems=client,
    )
    spec = {"algorithm": f"{args.algorithm_name}@{args.algorithm_version}"}
    if args.training_cutoff_time is not None:
        spec["training_cutoff_time"] = args.training_cutoff_time.isoformat()
    return runtime.train(
        spec,
        ems_uri=registration["ems_uri"],
        token_secret_id=registration["ems_token_secret_id"],
    )


def execute(args, client):
    print(json.dumps(train_algorithm(args, client), indent=2))
