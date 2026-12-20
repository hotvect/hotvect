"""Append-only recovery snapshots; only the latest is read."""

import json
from datetime import datetime, timezone

from hotvect.s3_utils import require_s3_uri
from hotvect.utils import generate_runid

# Per-row fields besides the originating target (algorithm, training_cutoff_time, patch base).
ATTEMPT_DETAILS = ("backend", "submission_error", "output_error", "completed_parameters")
JOB_FIELDS = {"job_name", "attempt_count", "root", "produce", *ATTEMPT_DETAILS}


def new_tick_record():
    return {"targets": []}


def recorded_target(row):
    """The originating target of a recorded job; the job itself may train only a child."""
    return {key: value for key, value in row.items() if key not in JOB_FIELDS}


class S3TickState:
    """List, read and append snapshots for one namespace. S3 lifecycle owns expiration."""

    def __init__(self, client, control_prefix, namespace):
        self.client = client
        self.bucket, prefix = require_s3_uri(control_prefix)
        self.prefix = f"{prefix.rstrip('/')}/{namespace}/ticks/"

    def inspect(self):
        keys = (
            item["Key"]
            for page in self.client.get_paginator("list_objects_v2").paginate(Bucket=self.bucket, Prefix=self.prefix)
            for item in page.get("Contents", [])
        )
        latest = max(keys, default=None)
        if latest is None:
            return {"tick_uri": None, "state": new_tick_record()}
        with self.client.get_object(Bucket=self.bucket, Key=latest)["Body"] as body:
            return {"tick_uri": f"s3://{self.bucket}/{latest}", "state": json.load(body)}

    def read(self):
        return self.inspect()["state"]

    def write(self, record, *, started_at):
        """Append a complete snapshot ordered by tick start, not completion."""
        seconds, nanoseconds = divmod(started_at, 10**9)
        timestamp = datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y%m%dT%H%M%S")
        key = f"{self.prefix}{timestamp}.{nanoseconds:09d}Z-{generate_runid()}.json"
        self.client.put_object(
            Bucket=self.bucket,
            Key=key,
            Body=json.dumps(record, sort_keys=True, separators=(",", ":")).encode(),
            ContentType="application/json",
            IfNoneMatch="*",
        )
