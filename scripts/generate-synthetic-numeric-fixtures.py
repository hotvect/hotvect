#!/usr/bin/env python3
"""Generate the synthetic numeric JSONL fixtures used by the Java file tests.

All labels, feature values and list lengths are computed from row and feature
indices. No input data or information about people is used. The six resources
must contain identical records; two copies in each directory exercise multi-file
reads, while the online tests also compare plain and gzip input.

Run from any directory with Python 3. Use --check to verify existing resources.
"""

import argparse
import gzip
import io
import json
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
ONLINE = ROOT / "hotvect-online-util/src/test/resources/com/hotvect/onlineutils/concurrency/fileutils"
OFFLINE = ROOT / "hotvect-offline-util/src/test/resources/com/hotvect/offlineutils/commandline/multiple"
PLAIN = ONLINE / "example.jsons"
COMPRESSED = (
    ONLINE / "example.jsons.gz",
    ONLINE / "multiple/example_01.jsonl.gz",
    ONLINE / "multiple/example_02.jsonl.gz",
    OFFLINE / "example_01.jsonl.gz",
    OFFLINE / "example_02.jsonl.gz",
)


def feature_value(row: int, feature: int, item: int = 0) -> int:
    """Return a deterministic signed 32-bit integer from synthetic indices."""
    value = (row * 1_103_515_245 + feature * 12_345 + item * 2_654_435_761) & 0xFFFFFFFF
    return value - 0x80000000


def records() -> bytes:
    lines = []
    for row in range(1000):
        record = {"l": int(row % 5 == 0)}
        for feature in range(10):
            if feature == 5 and row % 3 == 0:
                continue
            count = 1 + row % 8 if feature == 6 else 1 + row % 13 if feature == 9 else 1
            values = [feature_value(row, feature, item) for item in range(count)]
            # A synthetic row number, not a person or user ID.
            record[f"c{feature}"] = [row] if feature == 8 else values
        lines.append(json.dumps(record, separators=(",", ":")))
    return ("\n".join(lines) + "\n").encode("utf-8")


def compressed_bytes(data: bytes) -> bytes:
    output = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", compresslevel=9, fileobj=output, mtime=0) as stream:
        stream.write(data)
    return output.getvalue()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Verify that all fixture contents match the generator")
    args = parser.parse_args()
    data = records()
    if args.check:
        if PLAIN.read_bytes() != data:
            raise ValueError(f"Fixture differs from synthetic generator: {PLAIN}")
        for path in COMPRESSED:
            if gzip.decompress(path.read_bytes()) != data:
                raise ValueError(f"Fixture differs from synthetic generator: {path}")
        print(f"Verified {len(COMPRESSED) + 1} synthetic fixtures with 1000 records each")
        return
    PLAIN.write_bytes(data)
    compressed = compressed_bytes(data)
    for path in COMPRESSED:
        path.write_bytes(compressed)
    print(f"Wrote {len(COMPRESSED) + 1} synthetic fixtures with 1000 records each")


if __name__ == "__main__":
    main()
