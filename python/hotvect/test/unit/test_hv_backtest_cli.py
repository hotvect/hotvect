import json
import logging
import sys
from pathlib import Path

import pytest

from hotvect.backtest import BacktestResult
from hotvect.cli import main as cli_main


def test_backtest_passes_history_to_the_candidate_pipeline(monkeypatch, tmp_path):
    from hotvect.offline.task import EmsHistorySource

    captured = {}
    monkeypatch.setattr("hotvect.extra.config.try_load_config", lambda: {})
    monkeypatch.setattr(
        "hotvect.backtest.run_backtest_on_git_references", lambda **kwargs: captured.update(kwargs) or []
    )
    assert (
        cli_main.main(
            [
                "algorithm",
                "backtest",
                "--git-reference",
                "candidate",
                "--algo-repo-url",
                "https://example.invalid/repo",
                "--data-base-dir",
                str(tmp_path / "data"),
                "--output-base-dir",
                str(tmp_path / "out"),
                "--scratch-dir",
                str(tmp_path / "scratch"),
                "--training-cutoff-time",
                "2000-10-29T00:00:00Z",
                "--ems-slot",
                "search",
                "--ems-history",
                str(tmp_path / "history.json"),
                "--request-time-json-pointer",
                "/time",
                "--debug-data-json-pointer",
                "/debug",
            ]
        )
        == 0
    )
    assert captured["algorithm_source"] == EmsHistorySource(
        "search", tmp_path / "history.json", "/time", debug_data_json_pointer="/debug"
    )
    assert captured["additional_jars"] is None


def test_hv_backtest_exits_nonzero_when_remote_submission_returns_errors(monkeypatch, tmp_path: Path, caplog):
    monkeypatch.setattr("hotvect.extra.config.try_load_config", lambda: {})
    monkeypatch.setattr(
        "hotvect.backtest.run_backtest_on_git_references",
        lambda **_kwargs: [
            BacktestResult(algo_git_reference="candidate-a", error="ExpiredToken: token expired"),
        ],
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "backtest",
            "--git-reference",
            "candidate-a",
            "--algo-repo-url",
            "https://example.invalid/repo.git",
            "--output-base-dir",
            str(tmp_path / "out"),
            "--scratch-dir",
            str(tmp_path / "scratch"),
            "--training-cutoff-time",
            "2000-04-01T00:00:00Z",
            "--sagemaker",
            "--sagemaker-job-prefix",
            "ml-exp-test",
            "--role-arn",
            "arn:aws:iam::123456789012:role/SageMakerExecutionRole",
            "--s3-output-base",
            "s3://bucket/prefix",
            "--instance-type",
            "ml.m5.large",
        ],
    )

    with caplog.at_level(logging.INFO):
        with pytest.raises(SystemExit) as excinfo:
            cli_main.main()

    assert excinfo.value.code == 1
    assert "ExpiredToken: token expired" in caplog.text
    assert "SageMaker jobs submitted successfully!" not in caplog.text


def test_hv_backtest_remote_success_keeps_zero_exit(monkeypatch, tmp_path: Path, caplog):
    monkeypatch.setattr("hotvect.extra.config.try_load_config", lambda: {})
    monkeypatch.setattr(
        "hotvect.backtest.run_backtest_on_git_references",
        lambda **_kwargs: [
            BacktestResult(
                algo_git_reference="candidate-a",
                backtest_iteration_results=[],
            ),
        ],
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "backtest",
            "--git-reference",
            "candidate-a",
            "--algo-repo-url",
            "https://example.invalid/repo.git",
            "--output-base-dir",
            str(tmp_path / "out"),
            "--scratch-dir",
            str(tmp_path / "scratch"),
            "--training-cutoff-time",
            "2000-04-01T00:00:00Z",
            "--sagemaker",
            "--sagemaker-job-prefix",
            "ml-exp-test",
            "--role-arn",
            "arn:aws:iam::123456789012:role/SageMakerExecutionRole",
            "--s3-output-base",
            "s3://bucket/prefix",
            "--instance-type",
            "ml.m5.large",
        ],
    )

    with caplog.at_level(logging.INFO):
        cli_main.main()

    assert "SageMaker jobs submitted successfully!" in caplog.text
    assert "Backtest execution completed" in caplog.text


def test_hv_backtest_with_explicit_directories_still_loads_shared_training_config(monkeypatch, tmp_path: Path):
    captured = {}
    monkeypatch.setattr("hotvect.extra.config.try_load_config", lambda: {"parameter_store": "s3://test/final"})

    def run(**kwargs):
        captured.update(kwargs)
        return []

    monkeypatch.setattr(
        "hotvect.backtest.run_backtest_on_git_references",
        run,
    )

    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "backtest",
            "--git-reference",
            "candidate-a",
            "--algo-repo-url",
            "https://example.invalid/repo.git",
            "--data-base-dir",
            str(tmp_path / "data"),
            "--output-base-dir",
            str(tmp_path / "out"),
            "--scratch-dir",
            str(tmp_path / "scratch"),
            "--training-cutoff-time",
            "2000-04-01T00:00:00Z",
        ],
    )

    cli_main.main()
    assert captured["training_options"].parameter_store == "s3://test/final"
    assert captured["training_options"].publish is False


def test_hv_backtest_records_algorithm_override_metadata(monkeypatch, tmp_path: Path):
    captured = {}
    override_path = tmp_path / "candidate.override.json"
    override = {
        "hotvect_execution_parameters": {
            "with_parameter": "s3://bucket/params.zip",
        }
    }
    override_path.write_text(json.dumps(override))

    def fake_run_backtest_on_git_references(**kwargs):
        captured.update(kwargs)
        return [
            BacktestResult(
                algo_git_reference="candidate-a",
                backtest_iteration_results=[],
            ),
        ]

    monkeypatch.setattr("hotvect.extra.config.load_config", lambda: {})
    monkeypatch.setattr("hotvect.backtest.run_backtest_on_git_references", fake_run_backtest_on_git_references)
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "backtest",
            "--git-reference",
            "candidate-a",
            "--algorithm-override",
            str(override_path),
            "--algorithm-override-reason",
            "Use date-aligned production parameters",
            "--algo-repo-url",
            "https://example.invalid/repo.git",
            "--data-base-dir",
            str(tmp_path / "data"),
            "--output-base-dir",
            str(tmp_path / "out"),
            "--scratch-dir",
            str(tmp_path / "scratch"),
            "--training-cutoff-time",
            "2000-04-01T00:00:00Z",
        ],
    )

    cli_main.main()

    assert captured["algo_git_references"] == [
        (
            "candidate-a",
            override,
            {
                "supplied": True,
                "fields": ["hotvect_execution_parameters.with_parameter"],
                "files": [str(override_path.resolve())],
                "reasons": ["Use date-aligned production parameters"],
            },
        )
    ]


def test_hv_backtest_rejects_override_reason_without_override(monkeypatch, tmp_path: Path, capsys):
    monkeypatch.setattr("hotvect.extra.config.load_config", lambda: {})
    monkeypatch.setattr("hotvect.extra.config.try_load_config", lambda: {})
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "hv",
            "backtest",
            "--git-reference",
            "candidate-a",
            "--algorithm-override-reason",
            "Use date-aligned production parameters",
            "--algo-repo-url",
            "https://example.invalid/repo.git",
            "--data-base-dir",
            str(tmp_path / "data"),
            "--output-base-dir",
            str(tmp_path / "out"),
            "--scratch-dir",
            str(tmp_path / "scratch"),
            "--training-cutoff-time",
            "2000-04-01T00:00:00Z",
        ],
    )

    with pytest.raises(SystemExit) as excinfo:
        cli_main.main()

    assert excinfo.value.code == 2
    assert "--algorithm-override-reason requires --algorithm-override" in capsys.readouterr().err
