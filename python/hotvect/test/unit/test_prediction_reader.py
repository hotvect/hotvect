import gzip
import json
import logging
from pathlib import Path

import pytest

from hotvect.prediction_reader import MissingRewardPolicy, PredictionReader, PredictionRow, ReadStats

EXAMPLE_PREDICTION_1 = PredictionRow(
    example_id="example-1",
    rewards=[1.0],
    ranks=[0],
    scores=[0.5],
    online_ranks={},
    online_scores={},
    categories=None,
)
EXAMPLE_PREDICTION_1_SERIALISED = {
    "example_id": "example-1",
    "result": [{"action_id": "sku1", "reward": 1.0, "rank": 0, "score": 0.5}],
}
EXAMPLE_PREDICTION_2 = PredictionRow(
    example_id="example-2",
    rewards=[0.0],
    ranks=[0],
    scores=[0.1],
    online_ranks={},
    online_scores={},
    categories=None,
)
EXAMPLE_PREDICTION_2_SERIALISED = {
    "example_id": "example-2",
    "result": [{"action_id": "sku2", "reward": 0.0, "rank": 0, "score": 0.1}],
}


def _write_prediction_rows(path: Path, rows: list[dict]) -> None:
    opener = gzip.open if path.name.lower().endswith(".gz") else open
    with opener(path, "wt") as prediction_file:
        for row in rows:
            prediction_file.write(json.dumps(row) + "\n")


def test_read_single_prediction_file(tmp_path: Path) -> None:
    prediction_file = tmp_path / "prediction.jsonl"
    rows = [EXAMPLE_PREDICTION_1_SERIALISED, EXAMPLE_PREDICTION_2_SERIALISED]
    _write_prediction_rows(prediction_file, rows)

    predictions = list(PredictionReader(prediction_file).iter_rows())
    assert predictions == [
        EXAMPLE_PREDICTION_1,
        EXAMPLE_PREDICTION_2,
    ]


def test_sdk_streams_complete_records_and_empty_results(tmp_path: Path) -> None:
    from hotvect_sdk.predictions import PredictionReader as SdkReader

    rows = [
        {"example_id": "empty", "result": [], "action_list_metadata": {"theme": "summer"}},
        {"example_id": "one", "result": [{"action_id": "sku", "additional_properties": {"gmv": 12.5}}]},
    ]
    _write_prediction_rows(tmp_path / "part-00001.jsonl.gz", rows[1:])
    _write_prediction_rows(tmp_path / "part-00000.jsonl", rows[:1])
    (tmp_path / "_SUCCESS").touch()

    assert SdkReader is PredictionReader
    assert list(SdkReader(tmp_path).iter_records()) == rows


def test_sdk_rejects_non_object_records(tmp_path: Path) -> None:
    path = tmp_path / "predictions.jsonl"
    path.write_text('{"result": []}\n[]\n')
    with pytest.raises(ValueError, match=r"Expected a prediction object .* at line 2"):
        list(PredictionReader(path).iter_records())


def test_readsdirectory_with_single_non_part_prediction_file(tmp_path: Path) -> None:
    prediction_file = tmp_path / "manual_results.json"
    rows = [EXAMPLE_PREDICTION_1_SERIALISED]
    _write_prediction_rows(prediction_file, rows)

    predictions = list(PredictionReader(tmp_path).iter_rows())
    assert predictions == [EXAMPLE_PREDICTION_1]


def test_readssupported_prediction_files_and_warns_for_ignored_files(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    rows = [
        {"example_id": f"example-{i}", "result": [{"action_id": "sku1", "reward": 0.0, "rank": 0, "score": 0.5}]}
        for i in range(1, 6)
    ]
    prediction_paths = [
        tmp_path / "2026-03-25-results.json.gz",
        tmp_path / "manual_results.json",
        tmp_path / "part-00000",
        tmp_path / "part-00001.gz",
        tmp_path / "prediction.jsonl",
        tmp_path / "prediction.ndjson",
    ]
    for path, row in zip(prediction_paths, rows):
        _write_prediction_rows(path, [row])

    (tmp_path / ".DS_Store").write_text("not predictions\n")
    (tmp_path / "_SUCCESS").write_text("\n")
    (tmp_path / "_metadata.json").write_text("{}\n", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("not predictions\n")
    (tmp_path / "part-").write_text("not predictions\n")
    (tmp_path / "part-.gz").write_bytes(gzip.compress(b"not predictions\n"))
    (tmp_path / "part-00002.parquet").write_text("not predictions\n")
    (tmp_path / "part-00003.parquet.gz").write_bytes(gzip.compress(b"not predictions\n"))
    (tmp_path / "nested.json").mkdir()

    with caplog.at_level(logging.WARNING):
        predictions = list(PredictionReader(tmp_path).iter_rows())

    assert len(predictions) == len(rows)
    warning_messages = [record.getMessage() for record in caplog.records]
    assert any("Ignoring 8 non-prediction files" in message for message in warning_messages)
    for ignored_name in [
        ".DS_Store",
        "_SUCCESS",
        "_metadata.json",
        "notes.txt",
        "part-",
        "part-.gz",
        "part-00002.parquet",
        "part-00003.parquet.gz",
    ]:
        assert any(ignored_name in message for message in warning_messages)


def test_reject_corrupt_part_files_in_directory(tmp_path: Path) -> None:
    (tmp_path / "part-00000.jsonl").write_text('{"example_id": "example-1", "result": []}\n', encoding="utf-8")
    (tmp_path / "part-00001.jsonl").write_text('{"example_id": "example-2", "result": [', encoding="utf-8")

    with pytest.raises(json.JSONDecodeError):
        list(PredictionReader(tmp_path).iter_rows())


def test_reject_empty_part_files_in_directory(tmp_path: Path) -> None:
    _write_prediction_rows(tmp_path / "part-00000.jsonl", [{"example_id": "example-1", "result": []}])
    (tmp_path / "part-00001.jsonl").write_text("", encoding="utf-8")

    with pytest.raises(ValueError, match="Prediction file is empty"):
        list(PredictionReader(tmp_path).iter_records())


def test_reject_empty_prediction_file(tmp_path: Path) -> None:
    prediction_file = tmp_path / "prediction.jsonl"
    prediction_file.write_text("", encoding="utf-8")

    with pytest.raises(ValueError, match="Prediction file is empty"):
        list(PredictionReader(prediction_file).iter_rows())


def test_reject_directories_without_supported_prediction_files(tmp_path: Path) -> None:
    (tmp_path / "_metadata.json").write_text("{}\n", encoding="utf-8")

    with pytest.raises(FileNotFoundError, match="No supported prediction files found"):
        list(PredictionReader(tmp_path).iter_rows())


def test_read_synthetic_predictions(tmp_path: Path) -> None:
    prediction_file = tmp_path / "prediction.jsonl"
    _write_prediction_rows(
        prediction_file,
        [
            {
                "example_id": "example-1",
                "result": [
                    {
                        "action_id": "item-a",
                        "reward": 1.5,
                        "rank": 0,
                        "score": 0.8,
                        "additional_properties": {
                            "action_category": "category-a",
                            "online": {"algorithm": {"rank": 1, "score": 0.4}, "impression": {"rank": 0}},
                        },
                    },
                    {
                        "action_id": "item-b",
                        "reward": 0.0,
                        "rank": 1,
                        "score": 0.5,
                        "additional_properties": {
                            "action_category": "category-b",
                            "online": {"algorithm": {"rank": 0, "score": 0.7}, "impression": {"rank": 1}},
                        },
                    },
                ],
            },
            {
                "example_id": "example-2",
                "result": [
                    {
                        "action_id": "item-c",
                        "reward": 0.0,
                        "rank": 0,
                        "score": 0.2,
                        "additional_properties": {
                            "action_category": "category-a",
                            "online": {"algorithm": {"rank": 0, "score": 0.3}, "impression": {"rank": 0}},
                        },
                    },
                ],
            },
        ],
    )
    reader = PredictionReader(prediction_file)

    predictions = list(reader.iter_rows())

    assert predictions == [
        PredictionRow(
            example_id="example-1",
            rewards=[1.5, 0.0],
            ranks=[0, 1],
            scores=[0.8, 0.5],
            online_ranks={"algorithm": [1, 0]},
            online_scores={"algorithm": [0.4, 0.7]},
            categories=["category-a", "category-b"],
        ),
        PredictionRow(
            example_id="example-2",
            rewards=[0.0],
            ranks=[0],
            scores=[0.2],
            online_ranks={"algorithm": [0]},
            online_scores={"algorithm": [0.3]},
            categories=["category-a"],
        ),
    ]
    assert [row.binary_rewards for row in predictions] == [[1.0, 0.0], [0.0]]
    assert reader.get_stats() == ReadStats(
        total_examples=2,
        examples_with_missing_reward=0,
        total_results=3,
        missing_reward_count=0,
    )


def test_missing_reward_error(tmp_path: Path) -> None:
    prediction_file = tmp_path / "prediction.jsonl"
    rows = [
        {
            "example_id": "example-1",
            "result": [
                {"action_id": "sku1", "reward": 1.0, "rank": 0, "score": 0.5},
                {"action_id": "sku2", "rank": 1, "score": 0.1},
            ],
        }
    ]
    _write_prediction_rows(prediction_file, rows)

    with pytest.raises(ValueError, match="missing reward data"):
        list(PredictionReader(prediction_file).iter_rows())


def test_missing_reward_zero(tmp_path: Path) -> None:
    prediction_file = tmp_path / "prediction.jsonl"
    rows = [
        {
            "example_id": "example-1",
            "result": [
                {"action_id": "sku1", "reward": 1.0, "rank": 0, "score": 0.5},
                {"action_id": "sku2", "rank": 1, "score": 0.1},
            ],
        }
    ]
    _write_prediction_rows(prediction_file, rows)

    reader = PredictionReader(prediction_file, missing_reward_policy=MissingRewardPolicy.ZERO)
    predictions = list(reader.iter_rows())

    assert predictions == [
        PredictionRow(
            example_id="example-1",
            rewards=[1.0, 0.0],
            ranks=[0, 1],
            scores=[0.5, 0.1],
            online_ranks={},
            online_scores={},
            categories=None,
        )
    ]


def test_incomplete_online_dimensions(tmp_path: Path) -> None:
    prediction_file = tmp_path / "prediction.jsonl"
    rows = [
        {
            "example_id": "example-1",
            "result": [
                {
                    "action_id": "sku1",
                    "reward": 1.0,
                    "rank": 0,
                    "score": 0.5,
                    "additional_properties": {
                        "online": {
                            "dim1": {"rank": 0},
                            "dim2": {"rank": 0, "score": 0.6},
                            "dim3": {"rank": 1, "score": 0.2},
                        },
                    },
                },
                {
                    "action_id": "sku2",
                    "reward": 0.0,
                    "rank": 1,
                    "score": 0.1,
                    "additional_properties": {
                        "online": {
                            "dim1": {"rank": 1},
                            "dim2": {"rank": 1, "score": 0.2},
                            "dim3": {"rank": 0, "score": 0.4},
                        },
                    },
                },
            ],
        },
        {
            "example_id": "example-2",
            "result": [
                {
                    "action_id": "sku3",
                    "reward": 0.0,
                    "rank": 0,
                    "score": 0.5,
                    "additional_properties": {
                        "online": {
                            "dim2": {"rank": 0, "score": 0.6},
                            "dim3": {"rank": 1, "score": 0.2},
                        },
                    },
                },
                {
                    "action_id": "sku2",
                    "reward": 0.0,
                    "rank": 1,
                    "score": 0.1,
                    "additional_properties": {
                        "online": {
                            "dim2": {"rank": 0, "score": 0.2},
                        },
                    },
                },
            ],
        },
    ]
    _write_prediction_rows(prediction_file, rows)

    reader = PredictionReader(prediction_file)
    predictions = list(reader.iter_rows())

    expected_predictions = [
        PredictionRow(
            example_id="example-1",
            rewards=[1.0, 0.0],
            ranks=[0, 1],
            scores=[0.5, 0.1],
            online_ranks={"dim2": [0, 1], "dim3": [1, 0]},
            online_scores={"dim2": [0.6, 0.2], "dim3": [0.2, 0.4]},
            categories=None,
        ),
        PredictionRow(
            example_id="example-2",
            rewards=[0.0, 0.0],
            ranks=[0, 1],
            scores=[0.5, 0.1],
            online_ranks={"dim2": [0, 0]},
            online_scores={"dim2": [0.6, 0.2]},
            categories=None,
        ),
    ]

    assert predictions == expected_predictions
    assert reader.get_complete_online_dimensions() == {"dim2"}
