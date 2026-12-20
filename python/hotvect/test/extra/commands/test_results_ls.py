"""Tests for hv-ext results ls command."""

import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from hotvect.extra.commands.results import ResultsCommand, ResultsLsCommand


class TestResultsLsCommand(unittest.TestCase):
    def setUp(self) -> None:
        self.command = ResultsCommand()

    def test_local_results_ls(self):
        day = date(2000, 2, 15).isoformat()
        algo_dir = "algo@74.4.5-ordered"

        with tempfile.TemporaryDirectory() as td:
            meta_dir = Path(td)
            run_dir = meta_dir / algo_dir / f"last_test_date_{day}"
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "result.json").write_text("{}")

            args = SimpleNamespace(
                results_command="ls",
                location=str(meta_dir),
                from_date=day,
                to_date=day,
                algorithm_name_regex="algo",
                algorithm_version_regex=r"74\.4\.5",
                job_name_regex="",
                role_arn="",
            )

            with patch("builtins.print") as mock_print:
                self.command.execute(args)

            payload = json.loads(str(mock_print.call_args_list[0][0][0]))
            self.assertEqual(payload["location"], str(meta_dir))
            self.assertEqual(payload["filters"]["from_date"], day)
            self.assertEqual(payload["filters"]["to_date"], day)
            self.assertEqual(len(payload["runs"]), 1)
            run = payload["runs"][0]
            self.assertEqual(run["test_date"], day)
            self.assertEqual(run["algorithm_id"], algo_dir)
            self.assertEqual(run["algorithm_name"], "algo")
            self.assertEqual(run["algorithm_version"], "74.4.5")
            self.assertEqual(run["hyperparameter"], "ordered")
            self.assertTrue(run["result_json"]["path_or_key"].endswith("result.json"))

    def test_local_results_ls_with_runs_with_links_view(self):
        day = date(2000, 2, 15).isoformat()
        algo_dir = "algo@74.4.5-ordered"

        with tempfile.TemporaryDirectory() as td:
            base_dir = Path(td)
            canonical = base_dir / "runs" / "ml-exp-a-2000-02-15" / "meta" / algo_dir / f"last_test_date_{day}"
            canonical.mkdir(parents=True, exist_ok=True)
            (canonical / "result.json").write_text("{}")

            local_dir = base_dir / "meta" / algo_dir / f"last_test_date_{day}"
            local_dir.mkdir(parents=True, exist_ok=True)
            (local_dir / "result.json").symlink_to(canonical / "result.json")

            args = SimpleNamespace(
                results_command="ls",
                location=str(base_dir / "meta"),
                from_date=day,
                to_date=day,
                algorithm_name_regex="algo",
                algorithm_version_regex=r"74\.4\.5",
                job_name_regex="",
                role_arn="",
            )

            with patch("builtins.print") as mock_print:
                self.command.execute(args)

            payload = json.loads(str(mock_print.call_args_list[0][0][0]))
            self.assertEqual(len(payload["runs"]), 1)
            self.assertEqual(payload["runs"][0]["algorithm_id"], algo_dir)
            self.assertTrue(payload["runs"][0]["result_json"]["path_or_key"].endswith("result.json"))

    def test_local_results_ls_filters_cutoff_directories_by_utc_day(self):
        with tempfile.TemporaryDirectory() as td:
            for run in (
                "last_test_date_2000-02-14",
                "training_cutoff_time_20000215T234500Z",
                "training_cutoff_time_20000216T000000Z",
            ):
                directory = Path(td) / "algo@1.0.0" / run
                directory.mkdir(parents=True)
                (directory / "result.json").write_text("{}")

            runs = ResultsLsCommand()._list_local(
                location=td,
                from_date=date(2000, 2, 15),
                to_date=date(2000, 2, 15),
                algorithm_name_re=None,
                algorithm_version_re=None,
            )

            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["test_date"], "2000-02-15")
            self.assertIn("training_cutoff_time_20000215T234500Z", runs[0]["result_json"]["path_or_key"])

    @patch("hotvect.backtest.SageMakerBacktestResultsDownloader")
    def test_s3_results_ls_latest_only(self, mock_downloader_cls):
        # Two keys for the same (test_date, algorithm_id) should be deduped to latest by LastModified.
        # Downloader already returns latest-only in _find_relevant_executions().
        c1 = SimpleNamespace(
            test_data_time=datetime(2000, 2, 15, tzinfo=timezone.utc),
            result_directory="last_test_date_2000-02-15",
            algorithm_name="algo",
            algorithm_version="74.4.0",
            hyperparameter="ordered",
            training_job="ml-exp-a-2000-02-15",
            execution_date=datetime(2000, 2, 25, 0, 0, 1, tzinfo=timezone.utc),
            key="prefix/ml-exp-a-2000-02-15/algo@74.4.0-ordered/result.json",
        )

        downloader = MagicMock()
        downloader._s3_source_bucket = "bucket"
        downloader._find_relevant_executions.return_value = {
            ("2000-02-15", "algo", "74.4.0", "ordered"): c1,
        }
        mock_downloader_cls.return_value = downloader

        args = SimpleNamespace(
            results_command="ls",
            location="s3://bucket/prefix/",
            from_date="2000-02-15",
            to_date="2000-02-15",
            algorithm_name_regex="algo",
            algorithm_version_regex=r"74\\.4\\..*",
            job_name_regex="ml-exp-.*",
            role_arn="",
        )

        with patch("builtins.print") as mock_print:
            ResultsCommand().execute(args)

        payload = json.loads(str(mock_print.call_args_list[0][0][0]))
        self.assertEqual(payload["location"], "s3://bucket/prefix/")
        self.assertEqual(len(payload["runs"]), 1)
        run = payload["runs"][0]
        self.assertEqual(run["algorithm_id"], "algo@74.4.0-ordered")
        self.assertEqual(run["job_name"], "ml-exp-a-2000-02-15")
        self.assertTrue(run["result_json"]["path_or_key"].startswith("s3://bucket/"))
        self.assertEqual(run["result_json"]["last_modified"], "2000-02-25T00:00:01Z")


if __name__ == "__main__":
    unittest.main()
