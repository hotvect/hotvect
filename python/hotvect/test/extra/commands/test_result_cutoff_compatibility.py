"""Historical and intraday results must retain their identities end to end."""

import argparse
import io
import json
import os
import tarfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from hotvect.backtest import SageMakerBacktestResultsDownloader
from hotvect.extra.commands.inventory_evaluations import ListAvailableResultsCommand
from hotvect.extra.commands.metrics import (
    MetricsCommand,
    _aggregate_by_date,
    _assemble_latest_section_records,
    _build_provenance_lines,
    _records_from_result_files,
)
from hotvect.extra.commands.results import ResultsDownloadCommand, ResultsLsCommand
from hotvect.extra.result_paths import result_run_directory, run_directory_time
from hotvect.qa.commands.run import (
    _copy_date_matched_control_result,
    _materialize_existing_backtest_results,
    _materialize_remote_backtest_result,
)

MIDNIGHT = datetime(2000, 10, 22, tzinfo=timezone.utc)
NOON = MIDNIGHT + timedelta(hours=12)


def payload(anchor, version="1", *, quality=True, performance=True):
    result = {"algorithm_id": f"algo@{version}", "test_data_time": anchor, "parameter_version": f"p-{anchor}"}
    if quality:
        result["evaluate"] = {"roc_auc": {"mean": 0.8}}
    if performance:
        result["performance_test"] = {
            "max_memory_usage": 1000,
            "response_time_metrics": {
                metric: {"mean": 480 if metric == "mean_throughput" else 10}
                for metric in ("mean_throughput", "mean", "p50", "p75", "p95", "p99", "p999")
            },
        }
    return result


class FakeS3:
    def __init__(self):
        self.objects = {}
        self.downloads = []

    def add(self, job, anchor, *, version="1", modified=MIDNIGHT):
        key = f"prefix/{job}/algo@{version}/result.json"
        self.objects[key] = (modified, payload(anchor, version))
        return key

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, **kwargs):
        yield {"Contents": [{"Key": key, "LastModified": value[0]} for key, value in self.objects.items()]}

    def download_file(self, bucket, key, filename):
        assert bucket == "bucket"
        self.downloads.append(key)
        Path(filename).write_text(json.dumps(self.objects[key][1]))


@pytest.fixture
def s3(monkeypatch):
    client = FakeS3()
    monkeypatch.setattr("hotvect.backtest.aws_session", lambda **kwargs: SimpleNamespace(client=lambda service: client))
    return client


def download_args(dest):
    return SimpleNamespace(
        s3_prefix="s3://bucket/prefix",
        dest_base_dir=str(dest),
        from_date="2000-10-22",
        to_date="2000-10-22",
        algorithm_name_regex="",
        algorithm_version_regex="",
        job_name_regex="",
        role_arn="",
        include_metadata=False,
        include_output_data=False,
        no_skip_existing=False,
    )


def test_s3_downloads_preserve_cutoffs_retries_and_report_inputs(s3, tmp_path, capsys):
    old = s3.add("history-2000-10-22", "2000-10-22")
    command = ResultsDownloadCommand()
    args = download_args(tmp_path)
    command.execute(args)
    capsys.readouterr()
    historical_view = tmp_path / "meta/algo@1/last_test_date_2000-10-22/result.json"
    old_target = historical_view.resolve()
    midnight = s3.add("new-20001022T000000Z", "2000-10-22T00:00:00Z", modified=MIDNIGHT + timedelta(minutes=1))
    noon = s3.add("new-20001022T120000Z", "2000-10-22T12:00:00Z", modified=MIDNIGHT + timedelta(minutes=2))
    s3.add("control-2000-10-22", "2000-10-22", version="2")
    command.execute(args)
    output = json.loads(capsys.readouterr().out)
    assert len(output["matches"]) == 3
    assert {m["job_name"] for m in output["matches"]} == {
        "new-20001022T000000Z",
        "new-20001022T120000Z",
        "control-2000-10-22",
    }
    assert old_target.exists()  # No renaming or deleting historical canonical files.
    assert historical_view.exists()
    assert historical_view.resolve() != old_target
    assert old in s3.downloads and midnight in s3.downloads and noon in s3.downloads
    runs = ResultsLsCommand()._list_local(
        location=str(tmp_path / "meta"), from_date=None, to_date=None, algorithm_name_re=None, algorithm_version_re=None
    )
    assert len(runs) == 3
    assert {r["test_data_time"] for r in runs} == {"2000-10-22T00:00:00Z", "2000-10-22T12:00:00Z"}
    remote_runs = ResultsLsCommand()._list_s3(
        location="s3://bucket/prefix",
        from_date=None,
        to_date=None,
        algorithm_name_re=None,
        algorithm_version_re=None,
        job_name_regex="",
        role_arn="",
    )
    assert [(r["algorithm_id"], r["test_data_time"]) for r in remote_runs] == [
        (r["algorithm_id"], r["test_data_time"]) for r in runs
    ]
    command.execute(args)
    assert json.loads(capsys.readouterr().out)["downloaded"]["result_json"]["count"] == 0
    retry = s3.add("retry-20001022T120000Z", "2000-10-22T12:00:00Z", modified=NOON)
    command.execute(args)
    assert json.loads(capsys.readouterr().out)["downloaded"]["result_json"]["count"] == 1
    assert s3.downloads[-1] == retry
    # A changed object at the same key also invalidates skip-existing.
    s3.objects[retry] = (NOON + timedelta(seconds=1), s3.objects[retry][1])
    command.execute(args)
    assert json.loads(capsys.readouterr().out)["downloaded"]["result_json"]["count"] == 1

    parser = argparse.ArgumentParser()
    MetricsCommand.register_parser(parser.add_subparsers(dest="command"))
    for subcommand in ("compare-quality", "compare-system"):
        metrics_args = parser.parse_args(
            [
                "metrics",
                subcommand,
                "--output-base-dir",
                str(tmp_path / "meta"),
                "--control",
                "algo@1",
                "--treatment",
                "algo@2",
            ]
        )
        MetricsCommand().execute(metrics_args)
        assert json.loads(capsys.readouterr().out)


def test_flat_downloader_skip_requires_selected_cutoff_and_source(s3, tmp_path):
    old = s3.add("old-2000-10-22", "2000-10-22")
    downloader = SageMakerBacktestResultsDownloader(
        s3_base_prefix="s3://bucket/prefix",
        dest_base_dir=str(tmp_path),
        include_metadata=False,
        include_output_data=False,
    )
    downloader.download()
    noon = s3.add("new-20001022T120000Z", "2000-10-22T12:00:00Z")
    downloader.download()
    assert s3.downloads == [old, noon]
    downloader.download()
    assert s3.downloads == [old, noon]
    retry = s3.add("retry-20001022T120000Z", "2000-10-22T12:00:00Z", modified=NOON)
    downloader.download()
    assert s3.downloads == [old, noon, retry]
    assert (tmp_path / "meta/algo@1/last_test_date_2000-10-22/result.json").exists()
    assert (tmp_path / "meta/algo@1/training_cutoff_time_20001022T120000Z/result.json").exists()


def test_local_listing_deduplicates_equivalent_midnights_but_keeps_noon(tmp_path):
    names = [
        "last_train_date_2000-10-20-last_test_date_2000-10-22",
        "training_cutoff_time_20001022T000000Z",
        "training_cutoff_time_20001022T120000Z-retry",
    ]
    for index, name in enumerate(names):
        path = tmp_path / "algo@1" / name / "result.json"
        path.parent.mkdir(parents=True)
        path.write_text("{}")
        os.utime(path, (index + 1, index + 1))
    runs = ResultsLsCommand()._list_local(
        location=str(tmp_path), from_date=None, to_date=None, algorithm_name_re=None, algorithm_version_re=None
    )
    assert len(runs) == 2
    assert names[1] in runs[0]["result_json"]["path_or_key"]
    assert names[2] in runs[1]["result_json"]["path_or_key"]


def test_section_assembly_uses_exact_utc_anchor_before_daily_aggregation(tmp_path):
    fixtures = [
        ("old", payload("2000-10-22", performance=False)),
        ("midnight-system", payload("2000-10-21T19:00:00-05:00", quality=False)),
        ("noon", payload("2000-10-22T12:00:00Z", quality=False)),
        ("midnight-retry", payload("2000-10-22T00:00:00Z", performance=False)),
    ]
    fixtures[-1][1]["evaluate"]["roc_auc"]["mean"] = 0.9
    paths = []
    for index, (job, result) in enumerate(fixtures):
        path = tmp_path / "runs" / job / "meta/algo@1" / result_run_directory(result["test_data_time"]) / "result.json"
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(result))
        os.utime(path, (index + 1, index + 1))
        paths.append(str(path))
    dataset = _assemble_latest_section_records(
        output_base_dir=str(tmp_path),
        algorithm_name_pattern=".*",
        algorithm_version_pattern=".*",
        from_date=None,
        to_date=None,
    )
    assert len(dataset.records) == 2
    midnight, noon = dataset.records
    assert midnight["roc_auc"]["value"] == 0.9
    assert midnight["mean_throughput"] == 480
    assert "roc_auc" not in noon
    for record in dataset.records:
        assert {s["test_data_time"] for s in record["section_sources"].values()} == {record["test_data_time"]}
    provenance = "\n".join(_build_provenance_lines(dataset.records))
    assert "2000-10-22T00:00:00+00:00" in provenance
    assert "2000-10-22T12:00:00+00:00" in provenance
    parser = argparse.ArgumentParser()
    MetricsCommand.register_parser(parser.add_subparsers(dest="command"))
    export_path = tmp_path / "export.json"
    args = parser.parse_args(["metrics", "export", "--result-files", *paths, "--out", str(export_path)])
    MetricsCommand().execute(args)
    exported = json.loads(export_path.read_text())
    assert {r["test_data_time"] for r in exported} == {MIDNIGHT.isoformat(), NOON.isoformat()}
    records = _records_from_result_files(paths)
    assert {r["test_date"] for r in records} == {date(2000, 10, 22)}
    assert _aggregate_by_date(dataset.records, ["roc_auc"])[date(2000, 10, 22)]["roc_auc"] == 0.9


@pytest.mark.parametrize("anchor", ["2000-10-22", "2000-10-22T00:00:00Z", "2000-10-21T19:00:00-05:00"])
def test_qa_saved_remote_and_control_results_accept_equivalent_daily_anchors(anchor, tmp_path, monkeypatch):
    source = tmp_path / "source.json"
    source.write_text(json.dumps(payload(anchor)))
    output = tmp_path / "saved"
    materialized = _materialize_existing_backtest_results(
        result_sources=[str(source)],
        output_base_dir=output,
        offline_context={"backtest_date_window": {"start_date": "2000-10-22", "end_date": "2000-10-22"}},
    )
    result_path = Path(materialized["results"][0]["materialized_result_path"])
    assert run_directory_time(result_path.parent.name) == MIDNIGHT
    if anchor == "2000-10-22":
        result_path.parent.rename(result_path.parent.with_name("last_train_date_2000-10-20-last_test_date_2000-10-22"))
    copied = _copy_date_matched_control_result(
        source_output_base_dir=output, aggregate_output_base_dir=tmp_path / "aggregate", dt="2000-10-22"
    )
    assert json.loads(copied.read_text())["test_data_time"] == anchor

    def download(**kwargs):
        kwargs["dest_path"].parent.mkdir(parents=True)
        kwargs["dest_path"].write_text(source.read_text())

    monkeypatch.setattr("hotvect.qa.commands.run._download_s3_uri_to_path", download)
    remote = _materialize_remote_backtest_result(
        job={"training_job_name": "job", "s3_uri_result_file": "s3://bucket/result.json"},
        description={"TrainingJobStatus": "Completed"},
        output_base_dir=tmp_path / "remote",
        s3_client=object(),
    )
    assert run_directory_time(Path(remote["materialized_result_path"]).parent.name) == MIDNIGHT


@pytest.mark.parametrize(
    "anchors, message",
    [
        (["2000-10-22", "2000-10-21T19:00:00-05:00"], "Duplicate saved"),
        (["2000-10-22T12:00:00Z"], "requested QA cutoff"),
    ],
)
def test_daily_qa_rejects_duplicate_or_intraday_saved_anchors(anchors, message, tmp_path):
    sources = []
    for index, anchor in enumerate(anchors):
        path = tmp_path / f"source-{index}.json"
        path.write_text(json.dumps(payload(anchor)))
        sources.append(str(path))
    with pytest.raises(ValueError, match=message):
        _materialize_existing_backtest_results(
            result_sources=sources,
            output_base_dir=tmp_path / "out",
            offline_context={"backtest_date_window": {"start_date": "2000-10-22", "end_date": "2000-10-22"}},
        )


@pytest.mark.parametrize(
    "anchor, mismatched",
    [
        ("2000-10-21T19:00:00-05:00", False),
        ("2000-10-22T12:00:00Z", True),
    ],
)
def test_inventory_validates_exact_folder_anchor(anchor, mismatched, tmp_path, capsys):
    path = tmp_path / "algo@1/training_cutoff_time_20001022T000000Z/result.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(payload(anchor)))
    ListAvailableResultsCommand().execute(
        SimpleNamespace(
            meta_dir=str(tmp_path),
            from_date=None,
            to_date=None,
            algorithm_name="",
            algorithm_name_regex="",
            algorithm_version_regex="",
        )
    )
    run = json.loads(capsys.readouterr().out)["runs"][0]
    assert bool(run["errors"]) == mismatched
    if mismatched:
        assert "test_data_time mismatch" in run["errors"][0]


def test_requesting_archives_after_json_only_download_does_not_skip(s3, tmp_path, monkeypatch, capsys):
    s3.add("new-20001022T120000Z", "2000-10-22T12:00:00Z")
    args = download_args(tmp_path)
    command = ResultsDownloadCommand()
    archives = []
    monkeypatch.setattr(command, "_download_and_extract_tar", lambda **kwargs: archives.append(kwargs["key"]))
    command.execute(args)
    args.include_metadata = True
    args.include_output_data = True
    command.execute(args)
    assert len(archives) == 2
    command.execute(args)
    assert len(archives) == 2
    # A JSON-only request must not forget that archives are already present.
    args.include_metadata = args.include_output_data = False
    command.execute(args)
    args.include_metadata = args.include_output_data = True
    command.execute(args)
    assert len(archives) == 2


def test_flat_metadata_download_keeps_prefixed_historical_path(s3, tmp_path, monkeypatch):
    s3.add("old-2000-10-22", "2000-10-22")
    member_name = "meta/algo@1/last_train_date_2000-10-20-last_test_date_2000-10-22/result.json"
    archive_calls = []

    def download_archive(bucket, key, fileobj):
        archive_calls.append(key)
        content = json.dumps(payload("2000-10-22")).encode()
        with tarfile.open(fileobj=fileobj, mode="w:gz") as archive:
            info = tarfile.TarInfo(member_name)
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))

    monkeypatch.setattr(s3, "download_fileobj", download_archive, raising=False)
    downloader = SageMakerBacktestResultsDownloader(s3_base_prefix="s3://bucket/prefix", dest_base_dir=str(tmp_path))
    downloader.download()
    downloader.download()
    assert archive_calls == ["prefix/old-2000-10-22/output/output.tar.gz"]
    assert (tmp_path / member_name).is_file()


@pytest.mark.parametrize("command", ["compare-quality", "compare-system"])
@pytest.mark.parametrize(
    "treatment_anchor, matches",
    [("2000-10-22T00:00:00Z", True), ("2000-10-22T02:00:00+02:00", True), ("2000-10-22T12:00:00Z", False)],
)
def test_directory_comparisons_pair_exact_utc_cutoffs(tmp_path, capsys, command, treatment_anchor, matches):
    for version, anchor in [("1", "2000-10-22"), ("2", treatment_anchor)]:
        result = tmp_path / f"algo@{version}" / result_run_directory(anchor) / "result.json"
        result.parent.mkdir(parents=True)
        result.write_text(json.dumps(payload(anchor, version)))
    parser = argparse.ArgumentParser()
    MetricsCommand.register_parser(parser.add_subparsers(dest="command"))
    args = parser.parse_args(
        ["metrics", command, "--output-base-dir", str(tmp_path), "--control", "algo@1", "--treatment", "algo@2"]
    )
    if matches:
        MetricsCommand().execute(args)
        report = json.loads(capsys.readouterr().out)
        assert report["cutoffs_used"] == [MIDNIGHT.isoformat()]
        assert report["dates_used"] == ["2000-10-22"]
    else:
        with pytest.raises(SystemExit) as error:
            MetricsCommand().execute(args)
        assert error.value.code == 1
        assert "No common test cutoffs" in capsys.readouterr().err


@pytest.mark.parametrize("command,metric", [("compare-quality", "roc_auc"), ("compare-system", "max_memory_usage")])
def test_directory_comparisons_exclude_unmatched_intraday_results(tmp_path, capsys, command, metric):
    for version, anchor, value in [
        ("1", "2000-10-22", 0.7),
        ("1", "2000-10-22T12:00:00Z", 99),
        ("2", "2000-10-22", 0.8),
    ]:
        result = tmp_path / f"algo@{version}" / result_run_directory(anchor) / "result.json"
        result.parent.mkdir(parents=True)
        data = payload(anchor, version)
        data["evaluate"]["roc_auc"]["mean"] = value
        data["performance_test"]["max_memory_usage"] = value * 1000
        result.write_text(json.dumps(data))
    parser = argparse.ArgumentParser()
    MetricsCommand.register_parser(parser.add_subparsers(dest="command"))
    args = parser.parse_args(
        ["metrics", command, "--output-base-dir", str(tmp_path), "--control", "algo@1", "--treatment", "algo@2"]
    )
    MetricsCommand().execute(args)
    report = json.loads(capsys.readouterr().out)
    assert report["cutoffs_used"] == [MIDNIGHT.isoformat()]
    assert report["metrics"][metric]["absolute_change"] == pytest.approx(0.1 if command == "compare-quality" else 100)


@pytest.mark.parametrize("command", ["compare-quality", "compare-system"])
def test_directory_comparison_does_not_pair_different_cutoffs_with_partial_sections(tmp_path, capsys, command):
    for version in ("1", "2"):
        for hour in (0, 12):
            anchor = (MIDNIGHT + timedelta(hours=hour)).isoformat()
            quality = (version == "1") == (hour == 0)
            result = tmp_path / f"algo@{version}" / result_run_directory(anchor) / "result.json"
            result.parent.mkdir(parents=True)
            result.write_text(json.dumps(payload(anchor, version, quality=quality, performance=not quality)))
    parser = argparse.ArgumentParser()
    MetricsCommand.register_parser(parser.add_subparsers(dest="command"))
    args = parser.parse_args(
        ["metrics", command, "--output-base-dir", str(tmp_path), "--control", "algo@1", "--treatment", "algo@2"]
    )
    with pytest.raises(SystemExit) as error:
        MetricsCommand().execute(args)
    assert error.value.code == 1
    assert "No common metrics" in capsys.readouterr().err
