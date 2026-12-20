import json
from datetime import datetime, timezone
from zipfile import ZipFile

import pytest

from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext
from hotvect.test.unit.test_pyhotvect_cache import _write_batched_encoded_partitions


@pytest.fixture
def daily_model(tmp_path):
    jar = tmp_path / "daily.jar"
    definition = {
        "algorithm_name": "daily",
        "algorithm_version": "1.0.0",
        "algorithm_factory_classname": "example.Model",
        "training": {"command": "train"},
        "number_of_training_days": 1,
        "training_lag_days": 1,
        "train_data_spec": {"data_prefix": "old-train", "uri": {"local": "s3://inputs/train/"}},
        "test_data_spec": {"data_prefix": "old-test", "uri": {"local": "s3://inputs/test/"}},
        "hotvect_execution_parameters": {"cache_base_dir": str(tmp_path / "cache"), "encode": {"cache": "partition"}},
    }
    with ZipFile(jar, "w") as archive:
        archive.writestr("daily-algorithm-definition.json", json.dumps(definition))
    for name, day in (("train", "06"), ("test", "07")):
        (tmp_path / "data" / f"old-{name}" / f"dt=2000-09-{day}").mkdir(parents=True)

    def load(override=None, mounts=None):
        return AlgorithmPipeline(
            algorithm_pipeline_context=AlgorithmPipelineContext(
                algorithm_jar_path=jar,
                data_base_path=tmp_path / "data",
                output_base_path=tmp_path / "out",
                metadata_base_path=tmp_path / "meta",
                input_data_channels=mounts,
            ),
            algorithm_definition=("daily", override) if override else "daily",
            training_cutoff_time=datetime(2000, 9, 7, tzinfo=timezone.utc),
            data_environment="local",
            evaluation_func=None,
            run_target="encode-cache",
        )

    return load


def test_daily_file_overrides_select_training_testing_and_cache_inputs(daily_model, tmp_path, monkeypatch):
    train = tmp_path / "new train" / "dt=2000-09-06"
    test = tmp_path / "new test" / "dt=2000-09-07"
    train.mkdir(parents=True)
    test.mkdir(parents=True)
    pipeline = daily_model(
        {
            "train_data_spec": {"uri": {"local": train.parent.as_uri()}},
            "test_data_spec": {"uri": {"local": test.parent.as_uri()}},
        }
    )
    assert pipeline.training_data_paths() == [str(train)]
    assert pipeline.test_data_paths() == [str(test)]
    monkeypatch.setattr(pipeline, "_do_encode_source_dest_mappings", _write_batched_encoded_partitions)
    assert pipeline.encode()["partitions"][0]["source_paths"] == [str(train)]


def test_daily_table_overrides_reject_the_file_runner_even_with_old_directories(daily_model):
    pipeline = daily_model({"train_data_spec": {"uri": "table:training"}, "test_data_spec": {"uri": "table:heldout"}})
    with pytest.raises(ValueError, match="train requires a Spark table reader: table:training"):
        pipeline.training_data_paths()
    with pytest.raises(ValueError, match="test requires a Spark table reader: table:heldout"):
        pipeline.test_data_paths()
    with pytest.raises(ValueError, match="train requires a Spark table reader: table:training"):
        pipeline.encode()


def test_daily_s3_uses_the_configured_train_and_test_mounts(daily_model, tmp_path):
    canonical = tmp_path / "hv-input-0" / "dt=2000-09-06"
    canonical.mkdir(parents=True)
    old_test = tmp_path / "data" / "old-test"
    mounts = {"s3://inputs/train/": canonical.parent, "s3://inputs/test/": old_test}
    pipeline = daily_model({"train_data_spec": {"uri": "s3://inputs/train"}}, mounts)
    assert pipeline.training_data_paths() == [str(canonical)]
    assert pipeline.test_data_paths() == [str(old_test / "dt=2000-09-07")]
