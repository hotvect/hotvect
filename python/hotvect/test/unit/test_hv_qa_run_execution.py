from __future__ import annotations

import argparse
import dataclasses
import gzip
import json
import os
import subprocess
import zipfile
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest

from hotvect.cli import main as cli_main
from hotvect.qa import cli as qa_cli
from hotvect.qa.commands import run as run_module


def _run_args(meta_dir: Path, **overrides) -> SimpleNamespace:
    payload = {
        "resume": "",
        "control": "v1.2.3",
        "prod_default_of_slot_as_control": "",
        "treatments": ["feature/v1.2.4-cleanup"],
        "slot_name": "",
        "last_test_date": "2000-01-18",
        "training_cutoff_time": "",
        "backtest_days": "7",
        "parameter_source": "",
        "composition": "",
        "domain_model_jar": [],
        "control_parameter_source": "",
        "treatment_parameter_sources": [],
        "evaluation_criteria": "noninferiority",
        "algo_repo_url": "/tmp/fake-repo",
        "control_algo_repo_url": "",
        "treatment_algo_repo_urls": [],
        "algorithm_name": "",
        "encode_algorithm_name": "",
        "control_encode_algorithm_name": "",
        "treatment_encode_algorithm_names": [],
        "source_path": "",
        "predict_source_path": "",
        "performance_source_path": "",
        "control_performance_source_path": "",
        "treatment_performance_source_paths": [],
        "encode_source_path": "",
        "performance_runner": "",
        "performance_sagemaker_job_prefix": "",
        "performance_sagemaker_config": "",
        "performance_role_arn": "",
        "performance_assume_role_arn": "",
        "performance_s3_output_base": "",
        "performance_instance_type": "",
        "performance_volume_gb": None,
        "performance_max_runtime_seconds": None,
        "performance_training_image": "",
        "performance_samples": None,
        "performance_sample_pool_size": None,
        "performance_target_rps": None,
        "performance_target_throughput_fraction": None,
        "performance_workload_mode": "",
        "performance_max_threads": None,
        "performance_poll_seconds": None,
        "performance_trials": None,
        "data_base_dir": "",
        "scratch_dir": "",
        "algorithm_overrides": [],
        "backtest_runner": "",
        "backtest_sagemaker_job_prefix": "",
        "backtest_sagemaker_config": "",
        "backtest_role_arn": "",
        "backtest_assume_role_arn": "",
        "backtest_s3_output_base": "",
        "backtest_instance_type": "",
        "backtest_volume_gb": None,
        "backtest_max_runtime_seconds": None,
        "backtest_training_image": "",
        "backtest_auto_attach_data_default_s3_base": "",
        "backtest_auto_attach_data_environment": "",
        "backtest_poll_seconds": None,
        "backtest_no_performance_test": False,
        "backtest_performance_test_samples": None,
        "backtest_performance_test_sample_pool_size": None,
        "until": "encode_parity",
        "only": "",
        "meta_dir": str(meta_dir),
    }
    payload.update(overrides)
    return SimpleNamespace(**payload)


def _patch_config_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_module.hv_config, "load_qa_run_defaults", lambda: {})
    monkeypatch.setattr(run_module.hv_config, "load_qa_run_execution_context", lambda: {})
    monkeypatch.setattr(run_module.hv_config, "load_qa_run_system_performance", lambda: {"trials": 3})
    monkeypatch.setattr(run_module.hv_config, "load_qa_run_backtest", lambda: {})
    monkeypatch.setattr(run_module.hv_config, "load_directory_defaults", lambda: {})
    monkeypatch.setattr(run_module.hv_config, "load_sagemaker_defaults", lambda: {})


def _catalog_parameter(parameter_id: str, created_at: datetime) -> SimpleNamespace:
    return SimpleNamespace(
        algorithm_parameter_id=parameter_id,
        algorithm=SimpleNamespace(algorithm_name="catalog", algorithm_version="1.0.0"),
        created_at=created_at,
        training_cutoff_time=created_at,
        absolute_s3_path=f"s3://parameters/{parameter_id}.zip",
    )


def _patch_builds(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_build_ref_artifact(*, run_dir: Path, algo_repo_url: str, git_ref: str):
        version = "1.2.3" if git_ref in {"v1.2.3", "1.2.3"} else "1.2.4"
        jar_path = run_dir / "fake-artifacts" / f"{run_module.sanitize_path_component(git_ref)}.jar"
        jar_path.parent.mkdir(parents=True, exist_ok=True)
        jar_path.write_text(git_ref, encoding="utf-8")
        return run_module._BuiltRefArtifact(
            git_ref=git_ref,
            resolved_git_ref=git_ref,
            artifact_name="example-ranking-algorithm",
            artifact_version=version,
            git_commit=f"{run_module.sanitize_path_component(git_ref)}-commit",
            jar_path=jar_path,
            build_dir=jar_path.parent,
        )

    monkeypatch.setattr(run_module, "_build_ref_artifact", fake_build_ref_artifact)


def _patch_algorithm_definition_derivation(
    monkeypatch: pytest.MonkeyPatch,
    *,
    control_performance_spec: dict | None = None,
    treatment_performance_spec: dict | None = None,
    missing_control_performance_spec: bool = False,
    missing_treatment_performance_spec: bool = False,
) -> None:
    default_performance_spec = {
        "samples": 722,
        "sample_pool_size": 64,
        "target_rps": 10.0,
        "workload_mode": "realtime",
    }
    control_performance_spec = (
        default_performance_spec if control_performance_spec is None else control_performance_spec
    )
    treatment_performance_spec = (
        default_performance_spec if treatment_performance_spec is None else treatment_performance_spec
    )
    definitions = {
        "example-ranking-algorithm": {
            "algorithm_name": "example-ranking-algorithm",
            "dependencies": ["example-ranking-model"],
            "test_data_spec": {
                "uri": {"production": ("s3://example-dataset-bucket/example_datasets/" "example_training_data/")}
            },
        },
        "example-ranking-model": {
            "algorithm_name": "example-ranking-model",
            "training_command": "catboost_train --foo",
            "test_data_spec": {
                "uri": {"production": ("s3://example-dataset-bucket/example_datasets/" "example_training_data/")}
            },
        },
        "example-treatment-model": {
            "algorithm_name": "example-treatment-model",
            "training_command": "catboost_train --foo",
            "test_data_spec": {
                "uri": {"production": ("s3://example-dataset-bucket/example_datasets/" "example_training_data/")}
            },
        },
    }

    def fake_read_algorithm_definition_from_jar(*, algorithm_name: str, algorithm_jar_path: Path, additional_jars=None):
        del additional_jars
        definition = json.loads(json.dumps(definitions[algorithm_name]))
        if algorithm_name == "example-ranking-algorithm":
            performance_spec = (
                control_performance_spec if "v1.2.3" in algorithm_jar_path.name else treatment_performance_spec
            )
            if "v1.2.3" in algorithm_jar_path.name and missing_control_performance_spec:
                performance_spec = None
            if "v1.2.3" not in algorithm_jar_path.name and missing_treatment_performance_spec:
                performance_spec = None
            if performance_spec is not None:
                definition["hotvect_execution_parameters"] = {"performance-test": performance_spec}
        return definition

    def fake_as_locally_available_content(cache_path: str | None, local_cache_path: str) -> str | None:
        if cache_path is None:
            return None
        if cache_path.startswith("s3://"):
            local_dir = Path(local_cache_path) / "downloaded"
            local_dir.mkdir(parents=True, exist_ok=True)
            (local_dir / "part-000.jsonl").write_text('{"example_id":"ex-1"}\n', encoding="utf-8")
            return str(local_dir)
        path = Path(cache_path)
        return str(path) if path.exists() else None

    monkeypatch.setattr(run_module, "read_algorithm_definition_from_jar", fake_read_algorithm_definition_from_jar)
    monkeypatch.setattr(run_module, "as_locally_available_content", fake_as_locally_available_content)
    monkeypatch.setattr(
        run_module,
        "_localize_sampled_input_content",
        lambda source, cache_dir, sample_count: fake_as_locally_available_content(source, str(cache_dir)),
    )


def _write_fake_parameter_zip(
    path: Path,
    *,
    root_version: str = "1.2.3",
    child_version: str = "1.2.3",
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as zip_file:
        zip_file.writestr(
            "example-ranking-algorithm/algorithm-parameters.json",
            json.dumps(
                {
                    "algorithm_name": "example-ranking-algorithm",
                    "algorithm_version": root_version,
                    "parameter_id": "last_test_date_2000-01-18",
                }
            ),
        )
        zip_file.writestr(
            "example-ranking-model/algorithm-parameters.json",
            json.dumps(
                {
                    "algorithm_name": "example-ranking-model",
                    "algorithm_version": child_version,
                    "parameter_id": "last_test_date_2000-01-18",
                }
            ),
        )
    return path


def _patch_hv_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    def fake_run_hv(*, args: list[str], log_path: Path, cwd: Path | None = None):
        if args[0] == "encode":
            assert "--unordered" in args
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("ok\n", encoding="utf-8")
        command = args[0]

        if command == "encode":
            dest_path = Path(args[args.index("--dest-path") + 1])
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_text("1\tfeature_a\tfeature_b\n", encoding="utf-8")
            schema_path = Path(args[args.index("--dest-schema-path") + 1])
            schema_path.parent.mkdir(parents=True, exist_ok=True)
            schema_path.write_text(
                json.dumps({"columns": ["label", "feature_a", "feature_b"]}) + "\n", encoding="utf-8"
            )
            metadata_dir = Path(args[args.index("--metadata-path") + 1])
            metadata_dir.mkdir(parents=True, exist_ok=True)
            (metadata_dir / "metadata.json").write_text(json.dumps({"ok": True}) + "\n", encoding="utf-8")
            return {"command": args, "log_path": str(log_path), "tail": []}

        if command == "audit":
            dest_path = Path(args[args.index("--dest-path") + 1])
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_text(
                json.dumps(
                    {
                        "example_id": "ex-1",
                        "features": {"feature_a": 1.0, "feature_b": 2.0},
                    },
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
            metadata_dir = Path(args[args.index("--metadata-path") + 1])
            metadata_dir.mkdir(parents=True, exist_ok=True)
            (metadata_dir / "metadata.json").write_text(json.dumps({"ok": True}) + "\n", encoding="utf-8")
            return {"command": args, "log_path": str(log_path), "tail": []}

        if command == "predict":
            dest_dir = Path(args[args.index("--dest-path") + 1])
            dest_dir.mkdir(parents=True, exist_ok=True)
            (dest_dir / "shard_0.jsonl").write_text(
                json.dumps(
                    {
                        "example_id": "ex-1",
                        "result": [
                            {"action_id": "a1", "rank": 1, "score": 0.25},
                            {"action_id": "a2", "rank": 2, "score": 0.11},
                        ],
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            metadata_dir = Path(args[args.index("--metadata-path") + 1])
            metadata_dir.mkdir(parents=True, exist_ok=True)
            (metadata_dir / "metadata.json").write_text(json.dumps({"ok": True}) + "\n", encoding="utf-8")
            return {"command": args, "log_path": str(log_path), "tail": []}

        if command == "performance-test":
            metadata_dir = Path(args[args.index("--metadata-path") + 1])
            metadata_dir.mkdir(parents=True, exist_ok=True)
            is_control = "v1.2.3" in str(metadata_dir)
            payload = {
                "max_memory_usage": 1000.0 if is_control else 980.0,
                "mean_throughput": 500.0 if is_control else 510.0,
                "response_time_metrics": {
                    "mean_throughput": {"mean": 480.0 if is_control else 490.0},
                    "mean": {"mean": 10.0 if is_control else 9.8},
                    "p50": {"mean": 8.0 if is_control else 7.9},
                    "p75": {"mean": 9.0 if is_control else 8.8},
                    "p95": {"mean": 11.0 if is_control else 10.7},
                    "p99": {"mean": 12.0 if is_control else 11.5},
                    "p999": {"mean": 15.0 if is_control else 14.2},
                },
            }
            (metadata_dir / "metadata.json").write_text(json.dumps(payload) + "\n", encoding="utf-8")
            return {"command": args, "log_path": str(log_path), "tail": []}

        raise AssertionError(f"Unexpected hv command in test: {args}")

    monkeypatch.setattr(run_module, "_run_hv", fake_run_hv)


def test_qa_run_executes_encode_parity_with_execution_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    _patch_hv_runner(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")

    args = _run_args(
        tmp_path / "meta",
        parameter_source=str(parameter_path),
        until="encode_parity",
    )
    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "created"
    assert payload["state"] == "completed"
    assert payload["stage_status"]["encode_parity"] == "passed"
    assert payload["stage_results"]["encode_parity"]["stage_judgment"] == "pass"
    assert payload["execution_context"]["algorithm_name"] == "example-ranking-algorithm"
    assert payload["execution_context"]["encode_algorithm_name"] == "example-ranking-model"
    expected_source = "s3://example-dataset-bucket/example_datasets/" "example_training_data/dt=2000-01-18/"
    assert payload["execution_context"]["predict_source_path"] is None
    assert payload["execution_context"]["performance_source_path"] is None
    assert payload["execution_context"]["encode_source_path"] == expected_source
    assert payload["execution_context"]["source_path"] is None
    assert payload["refs"]["control"]["resolved_algorithm_version"] == "1.2.3"
    assert payload["refs"]["treatments"][0]["resolved_algorithm_version"] == "1.2.4"


@pytest.mark.parametrize("parameter_input", ["cli", "config"])
@pytest.mark.parametrize("stage", ["audit_parity", "encode_parity", "predict_parity", "system_performance"])
def test_focused_qa_uses_explicit_inputs_without_unrelated_discovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    stage: str,
    parameter_input: str,
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    _patch_hv_runner(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "parameters.zip")
    source_path = tmp_path / "sample.jsonl"
    source_path.write_text('{"example_id":"ex-1"}\n', encoding="utf-8")
    original_read_definition = run_module.read_algorithm_definition_from_jar

    def read_definition(**kwargs):
        definition = original_read_definition(**kwargs)
        definition.pop("test_data_spec")
        if definition["algorithm_name"] == "example-ranking-algorithm":
            definition["dependencies"].append("another-trainable-child")
        return definition

    def unexpected_discovery(*args, **kwargs):
        raise AssertionError("Explicit inputs must not trigger EMS, date, or encode-target discovery")

    monkeypatch.setattr(run_module, "read_algorithm_definition_from_jar", read_definition)
    monkeypatch.setattr(run_module, "_resolve_automatic_offline_context", unexpected_discovery)
    monkeypatch.setattr(run_module, "_infer_encode_algorithm_name", unexpected_discovery)
    monkeypatch.setattr(run_module, "create_client_from_hotvect_config", unexpected_discovery)
    argv = [
        "candidate",
        "start",
        "--control",
        "v1.2.3",
        "--treatment",
        "feature/v1.2.4-cleanup",
        "--repo",
        "/tmp/fake-repo",
        "--criteria",
        "exact",
        "--stage",
        stage,
        "--source-path",
        str(source_path),
        "--work-dir",
        str(tmp_path / "meta"),
    ]
    if stage in {"audit_parity", "encode_parity"}:
        argv.extend(["--encode-algorithm-name", "example-ranking-model"])
    if parameter_input == "cli":
        argv.extend(["--parameter-source", str(parameter_path)])
    else:
        monkeypatch.setattr(
            run_module.hv_config, "load_qa_run_execution_context", lambda: {"parameter_source": str(parameter_path)}
        )
    parser = argparse.ArgumentParser(prog="hv qa")
    qa_cli.register_canonical_arguments(parser)
    assert qa_cli.execute_canonical(parser.parse_args(argv)) == 0

    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "completed"
    assert payload["stage_status"][stage] == "passed"
    assert payload["requested_stages"] == [stage]
    assert payload["offline_context"]["last_test_date"] is None
    assert payload["parameter_source"] == str(parameter_path)
    if stage in {"predict_parity", "system_performance"}:
        assert payload["execution_context"]["encode_algorithm_name"] is None


def test_qa_run_discovers_the_latest_complete_test_data_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    _patch_hv_runner(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")
    discovery_calls: list[tuple[str, int]] = []

    def fake_discovery(*, data_base_uri: str, days: int, partition: str) -> str:
        assert partition == "dt=%Y-%m-%d"
        discovery_calls.append((data_base_uri, days))
        return "2000-01-24"

    monkeypatch.setattr(run_module, "_discover_latest_contiguous_test_data_date", fake_discovery)

    args = _run_args(
        tmp_path / "meta",
        last_test_date="",
        backtest_days="",
        parameter_source=str(parameter_path),
        until="encode_parity",
    )
    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert discovery_calls == [
        (
            "s3://example-dataset-bucket/example_datasets/" "example_training_data/",
            7,
        )
    ]
    assert payload["offline_context"] == {
        "last_test_date": "2000-01-24",
        "backtest_days": 7,
        "backtest_date_window": {
            "start_date": "2000-01-18",
            "end_date": "2000-01-24",
        },
    }
    assert payload["execution_context"]["encode_source_path"].endswith("/dt=2000-01-24/")
    assert payload["execution_context"]["source_path"] is None


def test_exact_qa_run_starts_with_audit_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    hv_commands: list[str] = []

    def fake_run_hv(*, args: list[str], log_path: Path, cwd: Path | None = None):
        del cwd
        hv_commands.append(args[0])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("ok\n", encoding="utf-8")
        metadata_dir = Path(args[args.index("--metadata-path") + 1])
        metadata_dir.mkdir(parents=True, exist_ok=True)
        (metadata_dir / "metadata.json").write_text(json.dumps({"ok": True}) + "\n", encoding="utf-8")

        if args[0] == "audit":
            dest_path = Path(args[args.index("--dest-path") + 1])
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_text(
                json.dumps({"example_id": "ex-1", "features": {"feature_a": 1.0}}, sort_keys=True) + "\n",
                encoding="utf-8",
            )
            return {"command": args, "log_path": str(log_path), "tail": []}

        if args[0] == "encode":
            dest_path = Path(args[args.index("--dest-path") + 1])
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_text("1\tfeature_a\n", encoding="utf-8")
            schema_path = Path(args[args.index("--dest-schema-path") + 1])
            schema_path.parent.mkdir(parents=True, exist_ok=True)
            schema_path.write_text(json.dumps({"columns": ["label", "feature_a"]}) + "\n", encoding="utf-8")
            return {"command": args, "log_path": str(log_path), "tail": []}

        if args[0] == "predict":
            dest_dir = Path(args[args.index("--dest-path") + 1])
            dest_dir.mkdir(parents=True, exist_ok=True)
            (dest_dir / "part-00000.jsonl").write_text(
                json.dumps(
                    {"example_id": "ex-1", "result": [{"action_id": "a1", "rank": 1, "score": 0.5}]},
                    sort_keys=True,
                )
                + "\n",
                encoding="utf-8",
            )
            return {"command": args, "log_path": str(log_path), "tail": []}

        raise AssertionError(f"Unexpected hv command in test: {args}")

    monkeypatch.setattr(run_module, "_run_hv", fake_run_hv)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")

    class FakeExperimentManagementClient:
        def get_latest_algorithm_parameter(self, algorithm_name: str, algorithm_version: str):
            assert algorithm_name == "example-ranking-algorithm"
            assert algorithm_version == "1.2.3"
            return SimpleNamespace(
                algorithm_parameter_id="latest-prod-parameter",
                absolute_s3_path=str(parameter_path),
            )

    monkeypatch.setattr(
        run_module,
        "create_client_from_hotvect_config",
        lambda: FakeExperimentManagementClient(),
    )
    args = _run_args(
        tmp_path / "meta",
        evaluation_criteria="exact",
        until="predict_parity",
    )
    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["stage_sequence"][:4] == [
        "audit_parity",
        "encode_parity",
        "predict_parity",
        "system_performance",
    ]
    assert payload["stage_status"]["audit_parity"] == "passed"
    assert payload["stage_status"]["encode_parity"] == "passed"
    assert payload["stage_status"]["predict_parity"] == "passed"
    assert payload["stage_results"]["audit_parity"]["stage_judgment"] == "pass"
    assert payload["parameter_source"] == str(parameter_path)
    assert payload["parameter_source_resolution"]["source"] == "experiment_management"
    assert hv_commands == ["audit", "audit", "encode", "encode", "predict", "predict"]


def test_qa_run_can_resolve_control_from_prod_default_slot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    monkeypatch.setattr(run_module, "_prepare_qa_run_execution", lambda **kwargs: {})
    monkeypatch.setattr(run_module, "_should_execute_requested_stages", lambda status: False)

    class FakeExperimentManagementClient:
        def get_default_variant_and_active_experiments(self, slot_name: str):
            assert slot_name == "example-control"
            return {
                "default_variant": {
                    "variant_id": 2115,
                    "created_at": "2000-02-21T08:16:16Z",
                    "algorithm": {
                        "algorithm_name": "example-control-algorithm",
                        "algorithm_version": "2.1.1",
                    },
                }
            }

        def get_algorithm_parameters_by_algorithm(self, algorithm_name, algorithm_version):
            return [
                SimpleNamespace(
                    algorithm_parameter_id="prod-parameter-1",
                    algorithm=SimpleNamespace(
                        algorithm_name="example-control-algorithm",
                        algorithm_version="2.1.1",
                    ),
                    created_at=datetime(2000, 2, 20, 23, tzinfo=timezone.utc),
                    training_cutoff_time=datetime(2000, 2, 20, 23, tzinfo=timezone.utc),
                    absolute_s3_path="s3://parameters/prod-parameter-1.zip",
                )
            ]

    monkeypatch.setattr(
        run_module,
        "create_client_from_hotvect_config",
        lambda: FakeExperimentManagementClient(),
    )
    args = _run_args(
        tmp_path / "meta",
        control="",
        prod_default_of_slot_as_control="example-control",
        treatments=["feature/v2.1.2-cleanup"],
        last_test_date="2000-02-23",
        backtest_days="3",
        until="",
    )

    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "prepared"
    assert payload["slot_name"] == "example-control"
    assert payload["refs"]["control"]["git_ref"] == "2.1.1"
    assert payload["control_resolution"] == {
        "mode": "prod_default_of_slot",
        "source": "experiment_management",
        "slot_name": "example-control",
        "algorithm": "example-control-algorithm",
        "algorithm_version": "2.1.1",
        "variant": "2115",
        "default_created_at": "2000-02-21T08:16:16Z",
        "control_git_ref": "2.1.1",
    }
    assert payload["execution_context"]["algorithm_name"] == "example-control-algorithm"
    assert payload["offline_context"]["backtest_days"] == 3
    assert payload["offline_context"]["backtest_date_window"] == {
        "start_date": "2000-02-21",
        "end_date": "2000-02-23",
    }
    resolution = payload["offline_context"]["prod_default_parameter_resolution"]
    assert resolution["parameter_policy"] == "logical_latest_registered_by_end_of_date"
    assert list(resolution["dates"]) == ["2000-02-21", "2000-02-22", "2000-02-23"]
    assert {dt: record["algorithm_parameter_id"] for dt, record in resolution["dates"].items()} == {
        "2000-02-21": "prod-parameter-1",
        "2000-02-22": "prod-parameter-1",
        "2000-02-23": "prod-parameter-1",
    }
    assert payload["prod_default_parameters_by_date"] == {
        "2000-02-21": {
            "algorithm_name": "example-control-algorithm",
            "algorithm_version": "2.1.1",
            "algorithm_parameter_id": "prod-parameter-1",
            "source": "s3://parameters/prod-parameter-1.zip",
            "created_at": "2000-02-20T23:00:00Z",
        },
        "2000-02-22": {
            "algorithm_name": "example-control-algorithm",
            "algorithm_version": "2.1.1",
            "algorithm_parameter_id": "prod-parameter-1",
            "source": "s3://parameters/prod-parameter-1.zip",
            "created_at": "2000-02-20T23:00:00Z",
        },
        "2000-02-23": {
            "algorithm_name": "example-control-algorithm",
            "algorithm_version": "2.1.1",
            "algorithm_parameter_id": "prod-parameter-1",
            "source": "s3://parameters/prod-parameter-1.zip",
            "created_at": "2000-02-20T23:00:00Z",
        },
    }


def test_prod_default_parameter_resolution_preserves_window_across_mid_day_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeExperimentManagementClient:
        def get_algorithm_parameters_by_algorithm(self, algorithm_name, algorithm_version):
            return [
                _catalog_parameter("prod-before-window", datetime(2000, 4, 23, 23, tzinfo=timezone.utc)),
                _catalog_parameter("prod-rotated-mid-window", datetime(2000, 4, 26, 3, tzinfo=timezone.utc)),
            ]

    monkeypatch.setattr(
        run_module,
        "create_client_from_hotvect_config",
        lambda: FakeExperimentManagementClient(),
    )
    offline_context = {
        "last_test_date": "2000-04-30",
        "backtest_days": 7,
        "backtest_date_window": {"start_date": "2000-04-24", "end_date": "2000-04-30"},
    }

    resolved_context, parameters_by_date = run_module._resolve_prod_default_date_matched_parameters(
        offline_context=offline_context,
        control_resolution={
            "slot_name": "catalog-slot",
            "algorithm": "catalog",
            "algorithm_version": "1.0.0",
        },
    )

    assert resolved_context["last_test_date"] == "2000-04-30"
    assert resolved_context["backtest_days"] == 7
    assert resolved_context["backtest_date_window"] == {
        "start_date": "2000-04-24",
        "end_date": "2000-04-30",
    }
    assert list(parameters_by_date) == [
        "2000-04-24",
        "2000-04-25",
        "2000-04-26",
        "2000-04-27",
        "2000-04-28",
        "2000-04-29",
        "2000-04-30",
    ]
    assert [parameter["algorithm_parameter_id"] for parameter in parameters_by_date.values()] == [
        "prod-before-window",
        "prod-before-window",
        "prod-rotated-mid-window",
        "prod-rotated-mid-window",
        "prod-rotated-mid-window",
        "prod-rotated-mid-window",
        "prod-rotated-mid-window",
    ]
    july_22_resolution = resolved_context["prod_default_parameter_resolution"]["dates"]["2000-04-26"]
    assert july_22_resolution["algorithm_parameter_id"] == "prod-rotated-mid-window"


def test_prod_default_parameter_resolution_uses_each_daily_mid_day_rotation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeExperimentManagementClient:
        def get_algorithm_parameters_by_algorithm(self, algorithm_name, algorithm_version):
            return [
                _catalog_parameter(
                    f"prod-{dt.isoformat()}",
                    datetime.combine(dt, datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=5),
                )
                for dt in (date(2000, 4, 24), date(2000, 4, 25), date(2000, 4, 26))
            ]

    monkeypatch.setattr(
        run_module,
        "create_client_from_hotvect_config",
        lambda: FakeExperimentManagementClient(),
    )

    resolved_context, parameters_by_date = run_module._resolve_prod_default_date_matched_parameters(
        offline_context={
            "last_test_date": "2000-04-26",
            "backtest_days": 3,
            "backtest_date_window": {"start_date": "2000-04-24", "end_date": "2000-04-26"},
        },
        control_resolution={
            "slot_name": "catalog-slot",
            "algorithm": "catalog",
            "algorithm_version": "1.0.0",
        },
    )

    assert [parameter["algorithm_parameter_id"] for parameter in parameters_by_date.values()] == [
        "prod-2000-04-24",
        "prod-2000-04-25",
        "prod-2000-04-26",
    ]
    assert list(resolved_context["prod_default_parameter_resolution"]["dates"]) == [
        "2000-04-24",
        "2000-04-25",
        "2000-04-26",
    ]


def test_prod_default_parameter_resolution_fails_whole_window_on_unresolved_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeExperimentManagementClient:
        def get_algorithm_parameters_by_algorithm(self, algorithm_name, algorithm_version):
            return [_catalog_parameter("prod-2000-04-25", datetime(2000, 4, 25, 5, tzinfo=timezone.utc))]

    monkeypatch.setattr(
        run_module,
        "create_client_from_hotvect_config",
        lambda: FakeExperimentManagementClient(),
    )

    with pytest.raises(ValueError, match="catalog-slot.*2000-04-24"):
        run_module._resolve_prod_default_date_matched_parameters(
            offline_context={
                "last_test_date": "2000-04-26",
                "backtest_days": 3,
                "backtest_date_window": {"start_date": "2000-04-24", "end_date": "2000-04-26"},
            },
            control_resolution={
                "slot_name": "catalog-slot",
                "algorithm": "catalog",
                "algorithm_version": "1.0.0",
            },
        )


def test_prod_default_parameter_resolution_uses_the_last_sub_daily_registration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeExperimentManagementClient:
        def get_algorithm_parameters_by_algorithm(self, algorithm_name, algorithm_version):
            return [
                _catalog_parameter("prod-morning", datetime(2000, 4, 24, 5, tzinfo=timezone.utc)),
                _catalog_parameter("prod-evening", datetime(2000, 4, 24, 17, tzinfo=timezone.utc)),
            ]

    monkeypatch.setattr(
        run_module,
        "create_client_from_hotvect_config",
        lambda: FakeExperimentManagementClient(),
    )

    resolved_context, parameters_by_date = run_module._resolve_prod_default_date_matched_parameters(
        offline_context={
            "last_test_date": "2000-04-24",
            "backtest_days": 1,
            "backtest_date_window": {"start_date": "2000-04-24", "end_date": "2000-04-24"},
        },
        control_resolution={
            "slot_name": "catalog-slot",
            "algorithm": "catalog",
            "algorithm_version": "1.0.0",
        },
    )

    assert parameters_by_date["2000-04-24"]["algorithm_parameter_id"] == "prod-evening"
    resolution = resolved_context["prod_default_parameter_resolution"]["dates"]["2000-04-24"]
    assert resolution["algorithm_parameter_id"] == "prod-evening"


@pytest.mark.parametrize("cutoff_hour", [0, 12])
@pytest.mark.parametrize("evaluation_criteria", ["noninferiority", "superiority", "exact"])
def test_prod_default_control_backtest_uses_the_matching_production_parameter_for_each_date(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    evaluation_criteria: str,
    cutoff_hour: int,
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    commands: list[list[str]] = []

    cli_cutoffs = []

    def capture_training(**kwargs):
        cli_cutoffs.append(kwargs["training_cutoff_time"])
        return []

    monkeypatch.setattr("hotvect.backtest.run_backtest_on_git_references", capture_training)

    def fake_run_hv(*, args: list[str], log_path: Path, cwd: Path | None = None):
        del cwd
        assert args[0] == "backtest"
        with monkeypatch.context() as cli_patch:
            cli_patch.setattr("sys.argv", ["hv", *args])
            cli_main.main()
        assert cli_cutoffs[-1] == datetime.fromisoformat(args[args.index("--training-cutoff-time") + 1])
        assert cli_cutoffs[-1].utcoffset() == timedelta(0)
        commands.append(list(args))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("ok\n", encoding="utf-8")
        git_ref = args[args.index("--git-reference") + 1]
        output_base_dir = Path(args[args.index("--output-base-dir") + 1])
        last_test_date = datetime.fromisoformat(args[args.index("--training-cutoff-time") + 1])
        number_of_runs = int(args[args.index("--number-of-runs") + 1])
        version = "1.2.3" if git_ref == "1.2.3" else "1.2.4"
        for offset in range(number_of_runs):
            dt = (last_test_date - timedelta(days=offset)).isoformat()
            result_path = (
                output_base_dir
                / "meta"
                / f"example-ranking-algorithm@{version}"
                / run_module.result_run_directory(dt)
                / "result.json"
            )
            result_path.parent.mkdir(parents=True, exist_ok=True)
            result_path.write_text(
                json.dumps(
                    {
                        "algorithm_id": f"example-ranking-algorithm@{version}",
                        "test_data_time": dt,
                        "evaluate": {
                            "ndcg_at_50": 0.50 if version == "1.2.3" else 0.51,
                            "map_at_50": 0.40,
                            "roc_auc": {"mean": 0.70},
                        },
                        "performance_test": {
                            "max_memory_usage": 1.0,
                            "mean_throughput": 100.0,
                            "response_time_metrics": {"p99": {"mean": 10.0 if version == "1.2.3" else 9.0}},
                        },
                    }
                ),
                encoding="utf-8",
            )
        return {"command": args, "log_path": str(log_path), "tail": []}

    class FakeExperimentManagementClient:
        def get_default_variant_and_active_experiments(self, slot_name: str):
            assert slot_name == "catalog"
            return {
                "default_variant": {
                    "variant_id": 2115,
                    "created_at": "2000-01-16T00:00:00Z",
                    "algorithm": {
                        "algorithm_name": "example-ranking-algorithm",
                        "algorithm_version": "1.2.3",
                    },
                }
            }

        def get_algorithm_parameters_by_algorithm(self, algorithm_name, algorithm_version):
            return [
                SimpleNamespace(
                    algorithm_parameter_id="prod-2000-01-17",
                    algorithm=SimpleNamespace(
                        algorithm_name="example-ranking-algorithm",
                        algorithm_version="1.2.3",
                    ),
                    created_at=datetime(2000, 1, 17, tzinfo=timezone.utc),
                    training_cutoff_time=datetime(2000, 1, 17, tzinfo=timezone.utc),
                    absolute_s3_path="s3://parameters/prod-2000-01-17.zip",
                ),
                SimpleNamespace(
                    algorithm_parameter_id="prod-2000-01-18",
                    algorithm=SimpleNamespace(
                        algorithm_name="example-ranking-algorithm",
                        algorithm_version="1.2.3",
                    ),
                    created_at=datetime(2000, 1, 18, tzinfo=timezone.utc),
                    training_cutoff_time=datetime(2000, 1, 18, tzinfo=timezone.utc),
                    absolute_s3_path="s3://parameters/prod-2000-01-18.zip",
                ),
            ]

    monkeypatch.setattr(run_module, "_run_hv", fake_run_hv)
    monkeypatch.setattr(
        run_module,
        "create_client_from_hotvect_config",
        lambda: FakeExperimentManagementClient(),
    )
    args = _run_args(
        tmp_path / "meta",
        control="",
        prod_default_of_slot_as_control="catalog",
        treatments=["feature/v1.2.4-cleanup"],
        last_test_date="2000-01-18" if cutoff_hour == 0 else "",
        training_cutoff_time=f"2000-01-18T{cutoff_hour:02d}:00:00Z" if cutoff_hour else "",
        backtest_days="2",
        data_base_dir=str(tmp_path / "data"),
        evaluation_criteria=evaluation_criteria,
        until="",
        only="multi_day_backtest",
    )

    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "completed"
    assert payload["stage_status"]["multi_day_backtest"] == "passed"
    assert [
        command[command.index("--training-cutoff-time") + 1]
        for command in commands
        if command[command.index("--git-reference") + 1] == "1.2.3"
    ] == [f"2000-01-17T{cutoff_hour:02d}:00:00+00:00", f"2000-01-18T{cutoff_hour:02d}:00:00+00:00"]
    control_commands = [command for command in commands if command[command.index("--git-reference") + 1] == "1.2.3"]
    assert [
        json.loads(Path(command[command.index("--algorithm-override") + 1]).read_text(encoding="utf-8"))[
            "hotvect_execution_parameters"
        ]["with_parameter"]
        for command in control_commands
    ] == [
        "s3://parameters/prod-2000-01-17.zip",
        "s3://parameters/prod-2000-01-18.zip",
    ]
    assert len([command for command in commands if "feature/v1.2.4-cleanup" in command]) == 1
    stage_payload = json.loads(
        Path(payload["stage_results"]["multi_day_backtest"]["payload_path"]).read_text(encoding="utf-8")
    )
    assert stage_payload["context"]["control_parameter_policy"] == "prod_parameters_by_date"
    assert stage_payload["control"]["prod_parameters_by_date"]["2000-01-17"]["algorithm_parameter_id"] == (
        "prod-2000-01-17"
    )
    assert stage_payload["treatments"][0]["status"]["performance_spec_compatible"] is True


def test_qa_rejects_v11_input_key_even_with_a_test_data_prefix():
    definition = {"test_data_spec": {"s3_uri": "s3://old/input"}, "test_data_prefix": "s3://other/input"}
    with pytest.raises(ValueError, match="test_data_spec.*s3_uri is unsupported"):
        run_module._test_data_s3_base_uri_from_algorithm_definition(definition)


def test_dated_test_data_s3_uri_supports_test_data_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        run_module.hv_config,
        "load_sagemaker_defaults",
        lambda: {"default_s3_data_base_dir": "s3://example-parameter-bucket/tables"},
    )

    uri = run_module._dated_test_data_s3_uri_from_algorithm_definition(
        {"test_data_prefix": "example_test_data"},
        last_test_date="2000-01-31",
    )

    assert uri == "s3://example-parameter-bucket/tables/example_test_data/dt=2000-01-31/"


@pytest.mark.parametrize("partition", ["year=%Y/month=%m/day=%d", "batches/%Y%m%d"])
def test_qa_uses_the_declared_partition_for_discovery_and_input_paths(monkeypatch, partition):
    base_uri = "s3://test/events/"
    directories = ["events/" + date(2000, 7, day).strftime(partition) + "/" for day in (29, 30, 31)]

    class FakePaginator:
        def paginate(self, *, Bucket, Prefix, Delimiter):
            assert Bucket == "test" and Delimiter == "/"
            yield {
                "CommonPrefixes": [
                    {"Prefix": prefix}
                    for prefix in sorted(
                        {
                            Prefix + directory[len(Prefix) :].split("/", 1)[0] + "/"
                            for directory in directories
                            if directory.startswith(Prefix)
                        }
                    )
                ]
            }

    monkeypatch.setattr(run_module.boto3, "client", lambda _: SimpleNamespace(get_paginator=lambda _: FakePaginator()))
    definition = {"test_data_spec": {"uri": base_uri, "partition": partition, "partition_duration": "P1D"}}
    context = run_module._resolve_automatic_offline_context(
        root_definition={}, encode_definition=definition, backtest_days=3
    )
    assert context["last_test_date"] == "2000-07-31"
    expected = base_uri + date(2000, 7, 31).strftime(partition) + "/"
    assert (
        run_module._dated_test_data_s3_uri_from_algorithm_definition(definition, last_test_date="2000-07-31")
        == expected
    )
    definition["test_data_spec"]["uri"] = expected
    assert (
        run_module._dated_test_data_s3_uri_from_algorithm_definition(definition, last_test_date="2000-07-31")
        == expected
    )
    assert (
        run_module._discover_latest_contiguous_test_data_date(data_base_uri=expected, days=1, partition=partition)
        == "2000-07-31"
    )


def test_daily_qa_does_not_collapse_hourly_partitions_into_one_date():
    definition = {
        "test_data_spec": {
            "uri": "s3://test/events/",
            "partition_duration": "PT1H",
            "partition": "dt=%Y-%m-%d/hour=%H",
        }
    }
    with pytest.raises(ValueError, match="Daily QA input inference requires partition_duration P1D"):
        run_module._dated_test_data_s3_uri_from_algorithm_definition(definition, last_test_date="2000-07-31")
    with pytest.raises(ValueError, match="Daily QA input inference requires partition_duration P1D"):
        run_module._resolve_automatic_offline_context(root_definition=definition, encode_definition={}, backtest_days=1)


def test_discover_latest_contiguous_test_data_date_requires_complete_window(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakePaginator:
        def paginate(self, **kwargs):
            assert kwargs == {
                "Bucket": "example-dataset-bucket",
                "Prefix": "datasets/testing/",
                "Delimiter": "/",
            }
            return [
                {
                    "CommonPrefixes": [
                        {"Prefix": "datasets/testing/dt=2000-01-15/"},
                        {"Prefix": "datasets/testing/dt=2000-01-16/"},
                        {"Prefix": "datasets/testing/dt=2000-01-17/"},
                        {"Prefix": "datasets/testing/dt=2000-01-18/"},
                        {"Prefix": "datasets/testing/dt=2000-01-19/"},
                        {"Prefix": "datasets/testing/dt=2000-01-20/"},
                        {"Prefix": "datasets/testing/dt=2000-01-21/"},
                        {"Prefix": "datasets/testing/dt=2000-01-22/"},
                        {"Prefix": "datasets/testing/dt=2000-01-24/"},
                    ]
                }
            ]

    class FakeS3Client:
        def get_paginator(self, name: str):
            assert name == "list_objects_v2"
            return FakePaginator()

    monkeypatch.setattr(run_module.boto3, "client", lambda service_name: FakeS3Client())

    with pytest.raises(ValueError, match="newer test data exists .2000-01-24.*Missing dates: 2000-01-23"):
        run_module._discover_latest_contiguous_test_data_date(
            data_base_uri="s3://example-dataset-bucket/datasets/testing/", days=7
        )
    with pytest.raises(ValueError, match="no contiguous 9-day"):
        run_module._discover_latest_contiguous_test_data_date(
            data_base_uri="s3://example-dataset-bucket/datasets/testing/", days=9
        )


def test_discover_latest_contiguous_test_data_date_returns_newest_window_without_gaps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakePaginator:
        def paginate(self, **kwargs):
            return [
                {
                    "CommonPrefixes": [
                        {"Prefix": f"datasets/testing/dt=2000-01-{day:02d}/"}
                        for day in range(15, 23)  # 2000-01-15 .. 2000-01-22, no gaps
                    ]
                }
            ]

    class FakeS3Client:
        def get_paginator(self, name: str):
            return FakePaginator()

    monkeypatch.setattr(run_module.boto3, "client", lambda service_name: FakeS3Client())

    assert (
        run_module._discover_latest_contiguous_test_data_date(
            data_base_uri="s3://example-dataset-bucket/datasets/testing/", days=7
        )
        == "2000-01-22"
    )


def test_resolve_checkout_git_ref_allows_unique_remote_tracking_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        run_module,
        "_git_ref_exists",
        lambda repo_path, git_ref: git_ref == "origin/feature/v1.2.3-cache-example",
    )
    monkeypatch.setattr(
        run_module,
        "_list_known_git_refs",
        lambda repo_path: [
            "origin/main",
            "origin/feature/v1.2.3-cache-example",
        ],
    )

    resolved = run_module._resolve_checkout_git_ref(Path("/tmp/fake-repo"), "feature/v1.2.3-cache-example")

    assert resolved == "origin/feature/v1.2.3-cache-example"


def test_resolve_checkout_git_ref_allows_semver_alternate_tag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        run_module,
        "_git_ref_exists",
        lambda repo_path, git_ref: git_ref == "v1.2.3",
    )

    resolved = run_module._resolve_checkout_git_ref(Path("/tmp/fake-repo"), "1.2.3")

    assert resolved == "v1.2.3"


def test_resolve_checkout_git_ref_requires_explicit_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_module, "_git_ref_exists", lambda repo_path, git_ref: False)
    monkeypatch.setattr(
        run_module,
        "_list_known_git_refs",
        lambda repo_path: [
            "origin/main",
            "origin/feature/v1.2.3-cache-example",
        ],
    )

    with pytest.raises(ValueError, match="Git ref 'v1.2.3' was not found"):
        run_module._resolve_checkout_git_ref(Path("/tmp/fake-repo"), "v1.2.3")


def test_qa_run_derives_parameter_source_for_encode_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    _patch_hv_runner(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")
    source_path = tmp_path / "source.jsonl"
    source_path.write_text('{"example_id":"ex-1"}\n', encoding="utf-8")

    class FakeExperimentManagementClient:
        def get_latest_algorithm_parameter(self, algorithm_name: str, algorithm_version: str):
            assert algorithm_name == "example-ranking-algorithm"
            assert algorithm_version == "1.2.3"
            return SimpleNamespace(
                algorithm_parameter_id="latest-prod-parameter",
                absolute_s3_path=str(parameter_path),
            )

    monkeypatch.setattr(
        run_module,
        "create_client_from_hotvect_config",
        lambda: FakeExperimentManagementClient(),
    )
    args = _run_args(
        tmp_path / "meta",
        until="encode_parity",
        source_path=str(source_path),
    )

    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["parameter_source"] == str(parameter_path)
    assert payload["stage_status"]["encode_parity"] == "passed"
    assert payload["stage_results"]["encode_parity"]["stage_judgment"] == "pass"


def test_qa_run_allows_encode_specific_execution_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    _patch_hv_runner(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")

    source_path = tmp_path / "source.jsonl"
    source_path.write_text('{"example_id":"ex-1"}\n', encoding="utf-8")

    args = _run_args(
        tmp_path / "meta",
        parameter_source=str(parameter_path),
        algorithm_name="example-ranking-algorithm",
        encode_algorithm_name="example-ranking-model",
        source_path=str(source_path),
        until="encode_parity",
    )
    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["execution_context"]["algorithm_name"] == "example-ranking-algorithm"
    assert payload["execution_context"]["encode_algorithm_name"] == "example-ranking-model"
    assert payload["stage_status"]["encode_parity"] == "passed"


def test_qa_run_allows_per_ref_encode_algorithm_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")
    source_path = tmp_path / "source.jsonl"
    source_path.write_text('{"example_id":"ex-1"}\n', encoding="utf-8")
    commands: list[list[str]] = []

    def fake_run_hv(*, args: list[str], log_path: Path, cwd: Path | None = None):
        del cwd
        commands.append(list(args))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("ok\n", encoding="utf-8")
        assert args[0] == "encode"
        dest_path = Path(args[args.index("--dest-path") + 1])
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_text("1\tfeature_a\tfeature_b\n", encoding="utf-8")
        schema_path = Path(args[args.index("--dest-schema-path") + 1])
        schema_path.parent.mkdir(parents=True, exist_ok=True)
        schema_path.write_text(json.dumps({"columns": ["label", "feature_a", "feature_b"]}) + "\n", encoding="utf-8")
        metadata_dir = Path(args[args.index("--metadata-path") + 1])
        metadata_dir.mkdir(parents=True, exist_ok=True)
        (metadata_dir / "metadata.json").write_text(json.dumps({"ok": True}) + "\n", encoding="utf-8")
        return {"command": args, "log_path": str(log_path), "tail": []}

    monkeypatch.setattr(run_module, "_run_hv", fake_run_hv)

    args = _run_args(
        tmp_path / "meta",
        parameter_source=str(parameter_path),
        source_path=str(source_path),
        control_encode_algorithm_name="example-ranking-model",
        treatment_encode_algorithm_names=["example-treatment-model"],
        until="encode_parity",
    )
    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["stage_status"]["encode_parity"] == "passed"
    assert payload["encode_algorithm_names"] == {
        "mode": "per_ref",
        "control": {
            "git_ref": "v1.2.3",
            "algorithm_name": "example-ranking-model",
        },
        "treatments": [
            {
                "git_ref": "feature/v1.2.4-cleanup",
                "algorithm_name": "example-treatment-model",
            }
        ],
    }
    assert [command[command.index("--algorithm-name") + 1] for command in commands] == [
        "example-ranking-model",
        "example-treatment-model",
    ]
    assert all("--unordered" in command for command in commands)
    treatment = payload["stage_results"]["encode_parity"]["treatments"][0]
    assert treatment["encode_algorithm_name"] == "example-treatment-model"


@pytest.mark.parametrize(
    ("definition", "expected"),
    [
        ({}, "unordered"),
        ({"train_decoder_parameters": {"ordering": "unordered"}}, "unordered"),
        ({"train_decoder_parameters": {"ordering": "ordered"}}, "ordered"),
    ],
)
def test_encode_default_output_ordering_matches_algorithm_definition(definition: dict, expected: str) -> None:
    assert run_module._encode_default_output_ordering(definition) == expected


def test_unordered_text_artifact_comparison_accepts_reordered_shards(tmp_path: Path) -> None:
    control_dir = tmp_path / "control"
    treatment_dir = tmp_path / "treatment"
    control_dir.mkdir()
    treatment_dir.mkdir()
    (control_dir / "part-00000").write_text("a\t1\nb\t2\n", encoding="utf-8")
    (control_dir / "part-00001").write_text("c\t3\n", encoding="utf-8")
    (treatment_dir / "part-00000").write_text("c\t3\na\t1\n", encoding="utf-8")
    (treatment_dir / "part-00001").write_text("b\t2\n", encoding="utf-8")

    comparison = run_module._compare_text_artifact_lines_unordered(control_dir, treatment_dir)

    assert comparison["identical"] is True
    assert comparison["control_line_count"] == 3
    assert comparison["treatment_line_count"] == 3
    assert comparison["mode"] == "line_multiset"


def test_compare_audit_jsonl_artifacts_accepts_sharded_directories(tmp_path: Path) -> None:
    control_dir = tmp_path / "control"
    treatment_dir = tmp_path / "treatment"
    control_dir.mkdir()
    treatment_dir.mkdir()
    (control_dir / "part-00000.jsonl").write_text(
        json.dumps({"example_id": "ex-1", "features": {"a": 1, "b": 2}}, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (control_dir / "part-00001.jsonl").write_text(
        json.dumps({"example_id": "ex-2", "features": {"a": 3, "b": 4}}, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (treatment_dir / "part-00000.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"features": {"b": 4, "a": 3}, "example_id": "ex-2"}),
                json.dumps({"features": {"b": 2, "a": 1}, "example_id": "ex-1"}),
                "",
            ]
        ),
        encoding="utf-8",
    )

    comparison = run_module._compare_audit_jsonl_artifacts(control_dir, treatment_dir, tmp_path / "out")

    assert comparison["identical"] is True
    assert comparison["mode"] == "jsonl_record_multiset"
    assert comparison["control_record_count"] == 2
    assert comparison["treatment_record_count"] == 2


def test_encoded_tsv_comparison_recovers_legacy_joined_record_boundaries(tmp_path: Path) -> None:
    schema_path = tmp_path / "schema.txt"
    schema_path.write_text("0\tLabel\n1\tText\tname\n2\tNum\tvalue\n", encoding="utf-8")
    control_dir = tmp_path / "control"
    treatment_dir = tmp_path / "treatment"
    control_dir.mkdir()
    treatment_dir.mkdir()
    (control_dir / "part-00000").write_bytes(b"0\ta\t1001\tb\t20\n")
    (treatment_dir / "part-00000").write_bytes(b"1\tb\t20\n0\ta\t100\n")

    comparison = run_module._compare_encoded_tsv_artifacts_unordered(
        control_dir,
        treatment_dir,
        schema_path,
    )

    assert comparison["identical"] is True
    assert comparison["mode"] == "encoded_tsv_record_multiset"
    assert comparison["control_record_count"] == 2
    assert comparison["treatment_record_count"] == 2
    assert comparison["control_repaired_joined_record_boundaries"] == 1


def test_qa_run_backtest_stage_waits_for_remote_sagemaker_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)

    hv_commands: list[list[str]] = []

    def fake_run_hv(*, args: list[str], log_path: Path, cwd: Path | None = None):
        del cwd
        hv_commands.append(list(args))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("submitted\n", encoding="utf-8")
        assert args[0] == "backtest"
        output_dir = Path(args[args.index("--output-base-dir") + 1])
        git_refs = [args[index + 1] for index, value in enumerate(args) if value == "--git-reference"]
        run_dir = output_dir / "meta" / "_backtest_submissions" / "20000214T000000.000000Z"
        run_dir.mkdir(parents=True, exist_ok=True)
        jobs = []
        for git_ref in git_refs:
            job_name = "bt-control" if git_ref == "v1.2.3" else "bt-treatment"
            jobs.append(
                {
                    "algo_git_reference": git_ref,
                    "parameter_version": "last_test_date_2000-01-18",
                    "test_data_time": "2000-01-18",
                    "training_job_name": job_name,
                    "submission_status": "submitted",
                    "s3_uri_result_file": f"s3://fake-bucket/results/{job_name}/result.json",
                    "s3_uri_metadata": f"s3://fake-bucket/results/{job_name}/metadata",
                }
            )
        (run_dir / "backtest_submission_manifest.json").write_text(
            json.dumps({"generated_at": "2000-02-14T00:00:00+00:00", "job_count": len(jobs), "jobs": jobs}),
            encoding="utf-8",
        )
        return {"command": args, "log_path": str(log_path), "tail": ["SageMaker jobs submitted successfully!"]}

    class FakeS3Client:
        def download_file(self, Bucket: str, Key: str, Filename: str):
            del Bucket
            target = Path(Filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            is_control = "bt-control" in Key
            version = "1.2.3" if is_control else "1.2.4"
            payload = {
                "algorithm_id": f"example-ranking-algorithm@{version}",
                "test_data_time": "2000-01-18",
                "evaluate": {
                    "ndcg_at_50": 0.50 if is_control else 0.51,
                    "map_at_50": 0.40,
                    "roc_auc": {"mean": 0.70},
                },
                "performance_test": {
                    "max_memory_usage": 1.0,
                    "mean_throughput": 100.0,
                    "response_time_metrics": {"p99": {"mean": 10.0 if is_control else 10.5}},
                },
            }
            target.write_text(json.dumps(payload), encoding="utf-8")

    class FakeSageMakerClient:
        def describe_training_job(self, TrainingJobName: str):
            return {
                "TrainingJobStatus": "Completed",
                "SecondaryStatus": "Completed",
                "HyperParameters": {
                    "s3_uri_result_file": f"s3://fake-bucket/results/{TrainingJobName}/result.json",
                    "s3_uri_metadata": f"s3://fake-bucket/results/{TrainingJobName}/metadata",
                },
            }

    class FakeSession:
        def client(self, service_name: str):
            if service_name == "s3":
                return FakeS3Client()
            if service_name == "sagemaker":
                return FakeSageMakerClient()
            raise AssertionError(f"Unexpected boto client request: {service_name}")

    monkeypatch.setattr(run_module, "_run_hv", fake_run_hv)
    monkeypatch.setattr(run_module, "_qa_run_boto_session", lambda assume_role_arn: FakeSession())

    sagemaker_config = tmp_path / "sagemaker.json"
    sagemaker_config.write_text(
        json.dumps({"OutputDataConfig": {"S3OutputPath": "s3://ml-exp-example/temp/test-output"}}),
        encoding="utf-8",
    )

    args = _run_args(
        tmp_path / "meta",
        data_base_dir="",
        only="realistic_single_day",
        until="",
        backtest_runner="sagemaker",
        backtest_sagemaker_job_prefix="ml-exp",
        backtest_sagemaker_config=str(sagemaker_config),
        backtest_auto_attach_data_default_s3_base="s3://example-parameter-bucket/tables",
        backtest_poll_seconds=1,
    )
    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "completed"
    assert payload["stage_status"]["realistic_single_day"] == "passed"
    stage_payload = json.loads(
        Path(payload["stage_results"]["realistic_single_day"]["payload_path"]).read_text(encoding="utf-8")
    )
    assert stage_payload["context"]["backtest_runner"] == "sagemaker"
    assert stage_payload["control"]["remote_backtest_jobs"][0]["training_job_name"] == "bt-control"
    assert stage_payload["treatments"][0]["artifacts"]["remote_backtest_jobs"][0]["training_job_name"] == "bt-treatment"
    assert len(hv_commands) == 1
    command = hv_commands[0]
    assert "--sagemaker" in command
    assert command[command.index("--sagemaker-job-prefix") + 1] == "ml-exp"
    assert command[command.index("--sagemaker-config") + 1] == str(sagemaker_config)
    assert command[command.index("--auto-attach-data-default-s3-base") + 1] == "s3://example-parameter-bucket/tables"
    assert "--data-base-dir" not in command


def test_qa_run_uses_each_ref_repository_for_same_named_cross_repository_backtests(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    build_calls: list[tuple[str, str]] = []
    backtest_commands: list[list[str]] = []
    control_repo = str((tmp_path / "example-control-algorithm").resolve())
    treatment_repo = str((tmp_path / "example-treatment-ranker").resolve())

    def fake_build_ref_artifact(*, run_dir: Path, algo_repo_url: str, git_ref: str):
        build_calls.append((algo_repo_url, git_ref))
        is_control = algo_repo_url == control_repo
        artifact_name = "example-control-algorithm" if is_control else "example-treatment-ranker"
        artifact_version = "2.2.10" if is_control else "2.1.0"
        jar_path = run_dir / "fake-artifacts" / f"{artifact_name}-{artifact_version}.jar"
        jar_path.parent.mkdir(parents=True, exist_ok=True)
        jar_path.write_text(f"{artifact_name}:{artifact_version}", encoding="utf-8")
        return run_module._BuiltRefArtifact(
            git_ref=git_ref,
            resolved_git_ref=git_ref,
            artifact_name=artifact_name,
            artifact_version=artifact_version,
            git_commit=f"{artifact_name}-commit",
            jar_path=jar_path,
            build_dir=jar_path.parent,
            algo_repo_url=algo_repo_url,
        )

    def fake_read_algorithm_definition_from_jar(*, algorithm_name: str, algorithm_jar_path: Path, additional_jars=None):
        del algorithm_jar_path, additional_jars
        return {
            "algorithm_name": algorithm_name,
            "hotvect_execution_parameters": {
                "performance-test": {
                    "samples": 722,
                    "sample_pool_size": 64,
                    "target_rps": 10.0,
                    "workload_mode": "realtime",
                }
            },
        }

    def fake_run_backtest_hv_command(*, args: list[str], **_kwargs):
        backtest_commands.append(args)
        return {"runner": "local"}

    monkeypatch.setattr(run_module, "_build_ref_artifact", fake_build_ref_artifact)
    monkeypatch.setattr(run_module, "read_algorithm_definition_from_jar", fake_read_algorithm_definition_from_jar)
    monkeypatch.setattr(run_module, "_run_backtest_hv_command", fake_run_backtest_hv_command)
    monkeypatch.setattr(
        run_module,
        "_compare_backtest_outputs",
        lambda **_kwargs: {
            "dates_used": ["2000-01-18"],
            "quality_metrics": {},
            "quality_statistical_basis": {
                "pairing_unit": "test_date",
                "metric_estimate_field": "value",
                "source_confidence_intervals": "not_used_without_paired_covariance",
            },
            "system_metrics": {},
            "offline_quality": None,
            "performance": None,
        },
    )

    args = _run_args(
        tmp_path / "meta",
        control="main",
        treatments=["main"],
        algo_repo_url="",
        control_algo_repo_url=control_repo,
        treatment_algo_repo_urls=[treatment_repo],
        data_base_dir="/tmp/data",
        until="",
        only="realistic_single_day",
    )
    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "completed"
    assert payload["refs"]["control"]["algo_repo_url"] == control_repo
    assert payload["refs"]["treatments"][0]["algo_repo_url"] == treatment_repo
    assert build_calls == [
        (control_repo, "main"),
        (treatment_repo, "main"),
    ]
    assert len(backtest_commands) == 2
    assert {
        (
            command[command.index("--algo-repo-url") + 1],
            command[command.index("--git-reference") + 1],
        )
        for command in backtest_commands
    } == {
        (control_repo, "main"),
        (treatment_repo, "main"),
    }
    output_dirs = {command[command.index("--output-base-dir") + 1] for command in backtest_commands}
    assert len(output_dirs) == 2
    assert any("control-main" in output_dir for output_dir in output_dirs)
    assert any("treatment-main" in output_dir for output_dir in output_dirs)


def test_remote_backtest_resume_reuses_existing_submission_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_run_hv(*, args: list[str], log_path: Path, cwd: Path | None = None):
        raise AssertionError("resume must not submit a new hv backtest command")

    class FakeS3Client:
        def download_file(self, Bucket: str, Key: str, Filename: str):
            del Bucket
            target = Path(Filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(
                json.dumps(
                    {
                        "algorithm_id": "example-ranking-algorithm@1.2.4",
                        "test_data_time": "2000-01-18",
                        "evaluate": {"ndcg_at_50": 0.51},
                    }
                ),
                encoding="utf-8",
            )

    class FakeSageMakerClient:
        def describe_training_job(self, TrainingJobName: str):
            return {
                "TrainingJobStatus": "Completed",
                "SecondaryStatus": "Completed",
                "HyperParameters": {
                    "s3_uri_result_file": f"s3://fake-bucket/results/{TrainingJobName}/result.json",
                    "s3_uri_metadata": f"s3://fake-bucket/results/{TrainingJobName}/metadata",
                },
            }

    class FakeSession:
        def client(self, service_name: str):
            if service_name == "s3":
                return FakeS3Client()
            if service_name == "sagemaker":
                return FakeSageMakerClient()
            raise AssertionError(f"Unexpected boto client request: {service_name}")

    monkeypatch.setattr(run_module, "_run_hv", fail_run_hv)
    monkeypatch.setattr(run_module, "_qa_run_boto_session", lambda assume_role_arn: FakeSession())

    output_dir = tmp_path / "output"
    submission_dir = output_dir / "meta" / "_backtest_submissions" / "20000214T000000.000000Z"
    submission_dir.mkdir(parents=True)
    (submission_dir / "backtest_submission_manifest.json").write_text(
        json.dumps(
            {
                "generated_at": "2000-02-14T00:00:00+00:00",
                "job_count": 1,
                "jobs": [
                    {
                        "algo_git_reference": "feature/v1.2.4-cleanup",
                        "parameter_version": "last_test_date_2000-01-18",
                        "test_data_time": "2000-01-18",
                        "training_job_name": "bt-treatment",
                        "submission_status": "submitted",
                        "s3_uri_result_file": "s3://fake-bucket/results/bt-treatment/result.json",
                        "s3_uri_metadata": "s3://fake-bucket/results/bt-treatment/metadata",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    result = run_module._run_backtest_hv_command(
        args=["backtest"],
        log_path=tmp_path / "command.log",
        output_base_dir=output_dir,
        options=run_module._BacktestOptions(runner="sagemaker", sagemaker_job_prefix="ml-exp", poll_seconds=1),
        remote=True,
    )

    assert result["reused_existing_submission"] is True
    assert result["jobs"][0]["training_job_name"] == "bt-treatment"
    assert "Reusing existing SageMaker backtest submission manifest" in (tmp_path / "command.log").read_text(
        encoding="utf-8"
    )


@pytest.mark.parametrize("cutoff", ["2000-02-13", "2000-02-13T12:00:00Z"])
def test_backtest_comparison_supports_renamed_algorithm_repo(tmp_path: Path, cutoff: str) -> None:
    control_id = "example-control-algorithm@9.8.1-example-control-reference"
    treatment_id = "example-treatment-ranker@1.0.0-example-treatment-ranker-v1-scf"
    for base_dir, algorithm_id, ndcg in [
        (tmp_path / "control", control_id, 0.50),
        (tmp_path / "treatment", treatment_id, 0.51),
    ]:
        result_path = base_dir / "meta" / algorithm_id / run_module.result_run_directory(cutoff) / "result.json"
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(
            json.dumps(
                {
                    "algorithm_id": algorithm_id,
                    "test_data_time": cutoff,
                    "evaluate": {
                        "ndcg_at_50": ndcg,
                        "map_at_50": 0.40,
                        "roc_auc": {"mean": 0.70},
                    },
                }
            ),
            encoding="utf-8",
        )

    if "T" in cutoff:
        # An unrelated midnight run in the same directory must not affect noon's comparison.
        other = tmp_path / "control" / "meta" / control_id / "last_test_date_2000-02-13" / "result.json"
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text(
            json.dumps(
                {
                    "algorithm_id": control_id,
                    "test_data_time": "2000-02-13",
                    "evaluate": {"ndcg_at_50": 0.01, "map_at_50": 0.01, "roc_auc": {"mean": 0.01}},
                }
            )
        )

    control_artifact = run_module._BuiltRefArtifact(
        git_ref="v9.8.1",
        resolved_git_ref="control",
        artifact_name="example-control-algorithm",
        artifact_version="9.8.1",
        git_commit="control",
        jar_path=tmp_path / "control.jar",
        build_dir=tmp_path,
    )
    treatment_artifact = run_module._BuiltRefArtifact(
        git_ref="v1",
        resolved_git_ref="treatment",
        artifact_name="example-treatment-ranker",
        artifact_version="1.0.0",
        git_commit="treatment",
        jar_path=tmp_path / "treatment.jar",
        build_dir=tmp_path,
    )

    comparison = run_module._compare_backtest_outputs(
        control_output_base_dir=tmp_path / "control",
        treatment_output_base_dir=tmp_path / "treatment",
        algorithm_name="example-control-algorithm",
        control_artifact=control_artifact,
        treatment_artifact=treatment_artifact,
        offline_context={
            "training_cutoff_time": run_module.result_test_time(cutoff).isoformat(),
            "backtest_date_window": {
                "start_date": "2000-02-13",
                "end_date": "2000-02-13",
            },
        },
    )

    assert comparison["control_id"] == control_id
    assert comparison["treatment_id"] == treatment_id
    assert comparison["dates_used"] == ["2000-02-13"]
    assert comparison["system_metrics"] == {}
    assert comparison["quality_metrics"]["ndcg_at_50"]["control_mean"] == 0.50
    assert comparison["training_cutoff_times"] == [run_module.result_test_time(cutoff).isoformat()]


def test_qa_run_rejects_same_resolved_commit(tmp_path: Path) -> None:
    control_jar = tmp_path / "control.jar"
    treatment_jar = tmp_path / "treatment.jar"
    control_jar.write_text("control", encoding="utf-8")
    treatment_jar.write_text("treatment", encoding="utf-8")
    artifacts = [
        run_module._BuiltRefArtifact(
            git_ref="main",
            resolved_git_ref="main",
            artifact_name="ranker",
            artifact_version="1.0.0",
            git_commit="same-commit",
            jar_path=control_jar,
            build_dir=tmp_path,
        ),
        run_module._BuiltRefArtifact(
            git_ref="candidate",
            resolved_git_ref="candidate",
            artifact_name="ranker",
            artifact_version="1.0.1",
            git_commit="same-commit",
            jar_path=treatment_jar,
            build_dir=tmp_path,
        ),
    ]

    with pytest.raises(ValueError, match="both resolve to same-commit"):
        run_module._validate_distinct_built_artifacts(artifacts)


def test_qa_run_resume_reuses_parameter_source_for_later_parameter_backed_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    _patch_hv_runner(monkeypatch)
    local_source = tmp_path / "predict-source.jsonl"
    local_source.write_text('{"example_id":"ex-1"}\n', encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")

    create_args = _run_args(
        tmp_path / "meta",
        parameter_source=str(parameter_path),
        source_path=str(local_source),
        until="encode_parity",
    )
    run_module.StartCommand().execute(create_args)
    created_payload = json.loads(capsys.readouterr().out)
    run_id = created_payload["run_id"]

    resume_args = _run_args(
        tmp_path / "meta",
        resume=run_id,
        control="",
        treatments=[],
        last_test_date="",
        backtest_days="",
        evaluation_criteria="",
        until="predict_parity",
    )
    run_module.StartCommand().execute(resume_args)

    resumed_payload = json.loads(capsys.readouterr().out)
    assert resumed_payload["action"] == "resumed"
    assert resumed_payload["state"] == "completed"
    assert resumed_payload["parameter_source"] == str(parameter_path)
    assert resumed_payload["stage_status"]["encode_parity"] == "passed"
    assert resumed_payload["stage_status"]["system_performance"] == "passed"
    assert resumed_payload["stage_status"]["predict_parity"] == "passed"
    assert resumed_payload["stage_results"]["predict_parity"]["stage_judgment"] == "pass"


def test_qa_run_resolves_later_stage_inputs_once_and_can_resume_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    _patch_hv_runner(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "parameters.zip")
    performance_source = tmp_path / "performance.jsonl"
    performance_source.write_text('{"example_id":"perf-1"}\n', encoding="utf-8")
    discovery_calls = []

    def discover_date(**kwargs):
        discovery_calls.append(kwargs)
        return "2000-01-18"

    monkeypatch.setattr(run_module, "_discover_latest_contiguous_test_data_date", discover_date)
    run_module.StartCommand().execute(
        _run_args(
            tmp_path / "meta",
            parameter_source=str(parameter_path),
            performance_source_path=str(performance_source),
            last_test_date="",
            until="",
            only="system_performance",
        )
    )
    created = json.loads(capsys.readouterr().out)
    assert created["offline_context"]["last_test_date"] is None
    assert created["execution_context"]["predict_source_path"] is None
    assert created["execution_context"]["encode_algorithm_name"] is None
    assert discovery_calls == []

    resume_args = _run_args(
        tmp_path / "meta",
        resume=created["run_id"],
        control="",
        treatments=[],
        last_test_date="",
        backtest_days="",
        evaluation_criteria="",
        until="",
        only="predict_parity",
    )
    run_module.StartCommand().execute(resume_args)
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["state"] == "completed"
    assert resumed["offline_context"]["last_test_date"] == "2000-01-18"
    assert resumed["execution_context"]["performance_source_path"] == str(performance_source)
    assert resumed["execution_context"]["predict_source_path"].endswith("dt=2000-01-18/")
    assert len(discovery_calls) == 1
    resolved_plan = json.loads(Path(resumed["files"]["plan"]).read_text())

    run_module.StartCommand().execute(resume_args)
    retried = json.loads(capsys.readouterr().out)
    assert retried["state"] == "completed"
    assert len(discovery_calls) == 1
    assert json.loads(Path(retried["files"]["plan"]).read_text()) == resolved_plan

    original_build = run_module._build_ref_artifact

    def rebuilt_artifact(**kwargs):
        artifact = original_build(**kwargs)
        artifact.jar_path.write_text("rebuilt-" + artifact.git_ref, encoding="utf-8")
        return artifact

    monkeypatch.setattr(run_module, "_build_ref_artifact", rebuilt_artifact)
    run_module.StartCommand().execute(resume_args)
    rebuilt = json.loads(capsys.readouterr().out)
    assert rebuilt["state"] == "completed"
    assert rebuilt["refs"] == resolved_plan["refs"]

    def changed_commit(**kwargs):
        return dataclasses.replace(original_build(**kwargs), git_commit="other-" + kwargs["git_ref"])

    monkeypatch.setattr(run_module, "_build_ref_artifact", changed_commit)
    with pytest.raises(ValueError, match="changed resolved_git_commit"):
        run_module.StartCommand().execute(resume_args)
    rejected = json.loads(capsys.readouterr().out)
    assert rejected["refs"] == resolved_plan["refs"]
    assert rejected["state"] == "failed"


def test_single_day_check_does_not_resolve_parameters_for_unrequested_exact_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)

    def unexpected_discovery(*args, **kwargs):
        raise AssertionError("The single-day stage does not need a shared parameter or encoding target")

    monkeypatch.setattr(run_module, "create_client_from_hotvect_config", unexpected_discovery)
    monkeypatch.setattr(run_module, "_infer_encode_algorithm_name", unexpected_discovery)
    monkeypatch.setattr(
        run_module, "_execute_backtest_stage", lambda **kwargs: {"stage_judgment": "pass", "summary": "smoke check"}
    )
    run_module.StartCommand().execute(
        _run_args(
            tmp_path / "meta",
            evaluation_criteria="exact",
            data_base_dir=str(tmp_path),
            until="",
            only="realistic_single_day",
        )
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "completed"
    assert payload["parameter_source"] is None
    assert payload["execution_context"]["encode_algorithm_name"] is None


def test_qa_run_resume_does_not_reload_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    _patch_hv_runner(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")

    run_module.StartCommand().execute(
        _run_args(
            tmp_path / "meta",
            parameter_source=str(parameter_path),
            until="encode_parity",
        )
    )
    created_payload = json.loads(capsys.readouterr().out)
    plan_path = Path(created_payload["files"]["plan"])
    created_plan = json.loads(plan_path.read_text(encoding="utf-8"))

    def configuration_must_not_be_read():
        raise AssertionError("resume reloaded mutable configuration")

    monkeypatch.setattr(run_module.hv_config, "load_qa_run_execution_context", configuration_must_not_be_read)
    monkeypatch.setattr(run_module.hv_config, "load_qa_run_system_performance", configuration_must_not_be_read)
    monkeypatch.setattr(run_module.hv_config, "load_qa_run_backtest", configuration_must_not_be_read)
    monkeypatch.setattr(run_module.hv_config, "load_directory_defaults", configuration_must_not_be_read)
    monkeypatch.setattr(run_module.hv_config, "load_sagemaker_defaults", configuration_must_not_be_read)

    run_module.StartCommand().execute(
        _run_args(
            tmp_path / "meta",
            resume=created_payload["run_id"],
            control="",
            treatments=[],
            last_test_date="",
            backtest_days="",
            evaluation_criteria="",
            until="encode_parity",
        )
    )
    capsys.readouterr()
    resumed_plan = json.loads(plan_path.read_text(encoding="utf-8"))

    assert resumed_plan["execution_context"] == created_plan["execution_context"]
    assert resumed_plan["stage_options"] == created_plan["stage_options"]


def test_qa_run_resume_keeps_completed_state_when_no_stages_are_pending(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    _patch_hv_runner(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")

    create_args = _run_args(
        tmp_path / "meta",
        parameter_source=str(parameter_path),
        until="encode_parity",
    )
    run_module.StartCommand().execute(create_args)
    created_payload = json.loads(capsys.readouterr().out)

    resume_args = _run_args(
        tmp_path / "meta",
        resume=created_payload["run_id"],
        control="",
        treatments=[],
        last_test_date="",
        backtest_days="",
        evaluation_criteria="",
        until="encode_parity",
    )
    run_module.StartCommand().execute(resume_args)

    resumed_payload = json.loads(capsys.readouterr().out)
    persisted_status = json.loads(Path(resumed_payload["files"]["status"]).read_text(encoding="utf-8"))
    assert resumed_payload["state"] == "completed"
    assert resumed_payload["stage_status"]["encode_parity"] == "passed"
    assert persisted_status["state"] == "completed"


def test_qa_run_system_performance_runs_paired_trials(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    _patch_hv_runner(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")

    args = _run_args(
        tmp_path / "meta",
        parameter_source=str(parameter_path),
        performance_runner="local",
        performance_trials=3,
        until="",
        only="system_performance",
    )
    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    result = payload["stage_results"]["system_performance"]
    stage_payload = json.loads(Path(result["payload_path"]).read_text(encoding="utf-8"))
    treatment = stage_payload["treatments"][0]
    comparison = json.loads(Path(treatment["artifacts"]["comparison_path"]).read_text(encoding="utf-8"))

    assert stage_payload["context"]["trial_count"] == 3
    assert len(stage_payload["control"]["artifacts"]["metadata_paths"]) == 3
    assert len(treatment["artifacts"]["metadata_paths"]) == 3
    assert comparison["p99"]["trial_count"] == 3
    assert comparison["p99"]["paired_permutation_p_value"] is not None


@pytest.mark.parametrize("explicit_threads", [None, 5])
def test_qa_performance_pins_control_execution_tuning(tmp_path, monkeypatch, capsys, explicit_threads):
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    read_definition = run_module.read_algorithm_definition_from_jar

    def definition_with_tuning(*, algorithm_name, algorithm_jar_path):
        definition = json.loads(
            json.dumps(read_definition(algorithm_name=algorithm_name, algorithm_jar_path=algorithm_jar_path))
        )
        if algorithm_name == "example-ranking-algorithm":
            execution = definition["hotvect_execution_parameters"]
            if "v1.2.3" in algorithm_jar_path.name:
                execution.update(max_threads=3, batch_size=7)
            else:
                execution.update(max_threads=9, queue_length=99)
                execution["performance-test"].update(batch_size=100)
        return definition

    monkeypatch.setattr(run_module, "read_algorithm_definition_from_jar", definition_with_tuning)
    _patch_hv_runner(monkeypatch)
    run_hv = run_module._run_hv
    calls = []

    def record_run(**kwargs):
        calls.append(kwargs["args"])
        return run_hv(**kwargs)

    monkeypatch.setattr(run_module, "_run_hv", record_run)
    parameters = _write_fake_parameter_zip(tmp_path / "parameters.zip")
    run_module.StartCommand().execute(
        _run_args(
            tmp_path / "meta",
            parameter_source=str(parameters),
            performance_runner="local",
            performance_max_threads=explicit_threads,
            until="",
            only="system_performance",
        )
    )
    capsys.readouterr()
    for call in calls:
        override = json.loads(Path(call[call.index("--algorithm-override") + 1]).read_text())
        treatment = definition_with_tuning(
            algorithm_name="example-ranking-algorithm", algorithm_jar_path=Path("treatment.jar")
        )
        effective = run_module.apply_algorithm_definition_override(treatment, override)
        settings = effective["hotvect_execution_parameters"]["performance-test"]
        assert settings["batch_size"] == 7
        assert settings["queue_length"] == -1
        assert call[call.index("--max-threads") + 1] == str(explicit_threads or 3)


def test_qa_run_system_performance_requires_committed_spec_for_both_refs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch, missing_control_performance_spec=True)
    _patch_hv_runner(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")

    with pytest.raises(ValueError, match="Missing committed performance-test spec for v1.2.3"):
        run_module.StartCommand().execute(
            _run_args(
                tmp_path / "meta",
                parameter_source=str(parameter_path),
                performance_runner="local",
                until="",
                only="system_performance",
            )
        )


def test_qa_run_system_performance_refuses_mismatched_committed_specs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(
        monkeypatch,
        treatment_performance_spec={
            "samples": 722,
            "sample_pool_size": 64,
            "target_rps": 11.0,
            "workload_mode": "realtime",
        },
    )
    _patch_hv_runner(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")

    with pytest.raises(ValueError, match="requires equal committed performance-test specs"):
        run_module.StartCommand().execute(
            _run_args(
                tmp_path / "meta",
                parameter_source=str(parameter_path),
                performance_runner="local",
                until="",
                only="system_performance",
            )
        )


def test_qa_run_system_performance_refuses_conflicting_cli_spec_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    _patch_hv_runner(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")

    with pytest.raises(ValueError, match="conflicts with the committed performance-test spec"):
        run_module.StartCommand().execute(
            _run_args(
                tmp_path / "meta",
                parameter_source=str(parameter_path),
                performance_runner="local",
                performance_target_rps=11.0,
                until="",
                only="system_performance",
            )
        )


def test_qa_run_resume_retries_failed_only_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)

    performance_calls = 0

    def flaky_run_hv(*, args: list[str], log_path: Path, cwd: Path | None = None):
        del cwd
        nonlocal performance_calls
        log_path.parent.mkdir(parents=True, exist_ok=True)
        command = args[0]
        if command != "performance-test":
            raise AssertionError(f"Unexpected hv command in test: {args}")

        performance_calls += 1
        metadata_dir = Path(args[args.index("--metadata-path") + 1])
        if performance_calls == 1:
            log_path.write_text("synthetic performance failure\n", encoding="utf-8")
            raise run_module._HvCommandFailure(
                "hv performance-test failed: synthetic performance failure",
                command_name="performance-test",
                hv_args=list(args),
                wrapper_cmd=["python", "hv", *args],
                log_path=str(log_path),
                metadata_dir=str(metadata_dir),
                log_paths={"command": str(log_path)},
                log_tail={"command": ["synthetic performance failure"]},
                root_cause="java.lang.IllegalStateException: synthetic performance failure",
                throwable_stacktrace="java.lang.IllegalStateException: synthetic performance failure",
                return_code=1,
                cwd=None,
            )

        metadata_dir.mkdir(parents=True, exist_ok=True)
        is_control = "v1.2.3" in str(metadata_dir)
        payload = {
            "max_memory_usage": 1000.0 if is_control else 980.0,
            "mean_throughput": 500.0 if is_control else 510.0,
            "response_time_metrics": {
                "mean_throughput": {"mean": 480.0 if is_control else 490.0},
                "mean": {"mean": 10.0 if is_control else 9.8},
                "p50": {"mean": 8.0 if is_control else 7.9},
                "p75": {"mean": 9.0 if is_control else 8.8},
                "p95": {"mean": 11.0 if is_control else 10.7},
                "p99": {"mean": 12.0 if is_control else 11.5},
                "p999": {"mean": 15.0 if is_control else 14.2},
            },
        }
        (metadata_dir / "metadata.json").write_text(json.dumps(payload) + "\n", encoding="utf-8")
        log_path.write_text("ok\n", encoding="utf-8")
        return {"command": args, "log_path": str(log_path), "tail": []}

    monkeypatch.setattr(run_module, "_run_hv", flaky_run_hv)

    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")
    source_path = tmp_path / "predict-source.jsonl"
    source_path.write_text('{"example_id":"ex-1"}\n', encoding="utf-8")

    create_args = _run_args(
        tmp_path / "meta",
        parameter_source=str(parameter_path),
        source_path=str(source_path),
        performance_runner="local",
        until="",
        only="system_performance",
    )

    with pytest.raises(ValueError, match="Stage 'system_performance' failed"):
        run_module.StartCommand().execute(create_args)

    created_payload = json.loads(capsys.readouterr().out)
    run_id = created_payload["run_id"]
    assert created_payload["state"] == "failed"
    assert created_payload["stage_status"]["system_performance"] == "failed"
    assert performance_calls == 1

    resume_args = _run_args(
        tmp_path / "meta",
        resume=run_id,
        control="",
        treatments=[],
        last_test_date="",
        backtest_days="",
        evaluation_criteria="",
        until="",
        only="system_performance",
    )
    run_module.StartCommand().execute(resume_args)

    resumed_payload = json.loads(capsys.readouterr().out)
    assert resumed_payload["action"] == "resumed"
    assert resumed_payload["state"] == "completed"
    assert resumed_payload["stage_status"]["system_performance"] == "passed"
    assert resumed_payload["stage_results"]["system_performance"]["stage_judgment"] == "pass"
    assert performance_calls == 7


def test_qa_run_system_performance_passes_sample_pool_size_to_local_hv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)

    performance_calls: list[list[str]] = []

    def fake_run_hv(*, args: list[str], log_path: Path, cwd: Path | None = None):
        del cwd
        if args[0] != "performance-test":
            raise AssertionError(f"Unexpected hv command in test: {args}")
        performance_calls.append(list(args))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("ok\n", encoding="utf-8")
        metadata_dir = Path(args[args.index("--metadata-path") + 1])
        metadata_dir.mkdir(parents=True, exist_ok=True)
        is_control = metadata_dir.parent.parent.name == "v1.2.3"
        payload = {
            "max_memory_usage": 1000.0 if is_control else 980.0,
            "mean_throughput": 500.0 if is_control else 510.0,
            "response_time_metrics": {
                "mean_throughput": {"mean": 480.0 if is_control else 490.0},
                "mean": {"mean": 10.0 if is_control else 9.8},
                "p50": {"mean": 8.0 if is_control else 7.9},
                "p75": {"mean": 9.0 if is_control else 8.8},
                "p95": {"mean": 11.0 if is_control else 10.7},
                "p99": {"mean": 12.0 if is_control else 11.5},
                "p999": {"mean": 15.0 if is_control else 14.2},
            },
        }
        (metadata_dir / "metadata.json").write_text(json.dumps(payload) + "\n", encoding="utf-8")
        return {"command": args, "log_path": str(log_path), "tail": []}

    monkeypatch.setattr(run_module, "_run_hv", fake_run_hv)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")
    source_path = tmp_path / "example.jsonl"
    source_path.write_text('{"example_id":"ex-1"}\n', encoding="utf-8")

    args = _run_args(
        tmp_path / "meta",
        parameter_source=str(parameter_path),
        source_path=str(source_path),
        performance_runner="local",
        performance_samples=722,
        performance_sample_pool_size=64,
        performance_target_rps=10.0,
        performance_workload_mode="realtime",
        performance_max_threads=2,
        until="",
        only="system_performance",
    )
    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["stage_status"]["system_performance"] == "passed"
    assert payload["stage_options"]["system_performance"]["samples"] == 722
    assert payload["stage_options"]["system_performance"]["sample_pool_size"] == 64
    stage_payload = json.loads(Path(payload["stage_results"]["system_performance"]["payload_path"]).read_text())
    metrics = stage_payload["treatments"][0]["metrics"]
    assert metrics["p99_ms"] == pytest.approx(11.5 / 1_000_000)
    assert metrics["peak_heap_gib"] == pytest.approx(980 / (1024**3))
    assert metrics["system"]["p99"]["treatment_mean"] == 11.5
    assert metrics["system"]["max_memory_usage"]["treatment_mean"] == 980
    judgment = json.loads(Path(payload["stage_results"]["system_performance"]["judgment_path"]).read_text())
    assert judgment["arm_decisions"][0]["p99_ms"] == metrics["p99_ms"]
    assert judgment["arm_decisions"][0]["peak_heap_gib"] == metrics["peak_heap_gib"]
    assert len(performance_calls) == 6
    for call in performance_calls:
        assert call[call.index("--samples") + 1] == "722"
        assert call[call.index("--sample-pool-size") + 1] == "64"
        assert call[call.index("--target-rps") + 1] == "10.0"
        assert call[call.index("--workload-mode") + 1] == "realtime"
        assert call[call.index("--max-threads") + 1] == "2"


def test_qa_run_can_execute_remote_system_performance_with_staged_parameter_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)

    uploaded: list[tuple[str, str]] = []
    hv_calls: list[list[str]] = []

    def fake_run_hv(*, args: list[str], log_path: Path, cwd: Path | None = None):
        hv_calls.append(list(args))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        command = args[0]
        if command == "encode":
            dest_path = Path(args[args.index("--dest-path") + 1])
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_text("1\tfeature_a\tfeature_b\n", encoding="utf-8")
            schema_path = Path(args[args.index("--dest-schema-path") + 1])
            schema_path.parent.mkdir(parents=True, exist_ok=True)
            schema_path.write_text(
                json.dumps({"columns": ["label", "feature_a", "feature_b"]}) + "\n", encoding="utf-8"
            )
            metadata_dir = Path(args[args.index("--metadata-path") + 1])
            metadata_dir.mkdir(parents=True, exist_ok=True)
            (metadata_dir / "metadata.json").write_text(json.dumps({"ok": True}) + "\n", encoding="utf-8")
            return {"command": args, "log_path": str(log_path), "tail": []}

        if command == "performance-test":
            is_control = "v1.2.3" in str(log_path)
            job_name = "perf-control" if is_control else "perf-treatment"
            log_path.write_text(f"SageMaker job submitted: {job_name}\n", encoding="utf-8")
            return {
                "command": args,
                "log_path": str(log_path),
                "tail": [f"SageMaker job submitted: {job_name}"],
            }

        raise AssertionError(f"Unexpected hv command in test: {args}")

    class FakeS3Client:
        def upload_file(self, Filename: str, Bucket: str, Key: str):
            uploaded.append((Filename, f"s3://{Bucket}/{Key}"))

        def download_file(self, Bucket: str, Key: str, Filename: str):
            target = Path(Filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            is_control = "perf-control" in Key
            payload = {
                "max_memory_usage": 1000.0 if is_control else 980.0,
                "mean_throughput": 500.0 if is_control else 510.0,
                "response_time_metrics": {
                    "mean_throughput": {"mean": 480.0 if is_control else 490.0},
                    "mean": {"mean": 10.0 if is_control else 9.8},
                    "p50": {"mean": 8.0 if is_control else 7.9},
                    "p75": {"mean": 9.0 if is_control else 8.8},
                    "p95": {"mean": 11.0 if is_control else 10.7},
                    "p99": {"mean": 12.0 if is_control else 11.5},
                    "p999": {"mean": 15.0 if is_control else 14.2},
                },
            }
            target.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    class FakeSageMakerClient:
        def describe_training_job(self, TrainingJobName: str):
            return {
                "TrainingJobStatus": "Completed",
                "HyperParameters": {
                    "s3_uri_metadata": f"s3://fake-bucket/{TrainingJobName}/metadata",
                    "s3_uri_result_file": f"s3://fake-bucket/{TrainingJobName}/result.json",
                    "s3_uri_task_output": f"s3://fake-bucket/{TrainingJobName}/perf",
                },
            }

    class FakeSession:
        def client(self, service_name: str):
            if service_name == "s3":
                return FakeS3Client()
            if service_name == "sagemaker":
                return FakeSageMakerClient()
            raise AssertionError(f"Unexpected boto client request: {service_name}")

    monkeypatch.setattr(run_module, "_run_hv", fake_run_hv)
    monkeypatch.setattr(run_module, "_qa_run_boto_session", lambda assume_role_arn: FakeSession())

    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")
    sagemaker_config = tmp_path / "sagemaker.json"
    sagemaker_config.write_text(
        json.dumps({"OutputDataConfig": {"S3OutputPath": "s3://ml-exp-example/temp/test-output"}}),
        encoding="utf-8",
    )

    args = _run_args(
        tmp_path / "meta",
        parameter_source=str(parameter_path),
        performance_sagemaker_config=str(sagemaker_config),
        performance_sample_pool_size=64,
        until="system_performance",
    )
    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "created"
    assert payload["state"] == "completed"
    assert payload["stage_status"]["encode_parity"] == "passed"
    assert payload["stage_status"]["system_performance"] == "passed"
    assert payload["stage_results"]["system_performance"]["stage_judgment"] == "pass"
    expected_source = "s3://example-dataset-bucket/example_datasets/" "example_training_data/dt=2000-01-18/"
    assert payload["execution_context"]["predict_source_path"] is None
    assert payload["execution_context"]["performance_source_path"] == expected_source
    assert payload["stage_options"]["system_performance"]["runner"] == "auto"
    assert payload["stage_options"]["system_performance"]["sagemaker_job_prefix"] == "ml-exp"
    assert payload["stage_options"]["system_performance"]["sample_pool_size"] == 64
    performance_calls = [call for call in hv_calls if call[0] == "performance-test"]
    assert len(performance_calls) == 6
    for call in performance_calls:
        assert "--sample-pool-size" in call
        assert call[call.index("--sample-pool-size") + 1] == "64"
    override_paths = {call[call.index("--algorithm-override") + 1] for call in performance_calls}
    assert len(override_paths) == 1
    override = json.loads(Path(next(iter(override_paths))).read_text())
    assert override["hotvect_execution_parameters"]["performance-test"]["batch_size"] == -1
    assert len(uploaded) == 1
    assert uploaded[0][0] == str(parameter_path)
    assert "_hv_qa/qa/" in uploaded[0][1]


def test_qa_run_remote_system_performance_submits_all_treatments_before_collecting_results(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)

    submitted_refs: list[str] = []
    expected_submission_count = 9

    class FakeFuture:
        def __init__(self, kwargs: dict):
            self.kwargs = kwargs

        def result(self) -> dict[str, str]:
            assert len(submitted_refs) == expected_submission_count
            stage_dir = self.kwargs["stage_dir"]
            metadata_path = stage_dir / "metadata" / "metadata.json"
            metadata_path.parent.mkdir(parents=True, exist_ok=True)
            is_control = self.kwargs["git_ref"] == "v1.2.3"
            metadata_path.write_text(
                json.dumps(
                    {
                        "max_memory_usage": 1000.0 if is_control else 980.0,
                        "mean_throughput": 500.0 if is_control else 510.0,
                        "response_time_metrics": {
                            "mean_throughput": {"mean": 480.0 if is_control else 490.0},
                            "mean": {"mean": 10.0 if is_control else 9.8},
                            "p50": {"mean": 8.0 if is_control else 7.9},
                            "p75": {"mean": 9.0 if is_control else 8.8},
                            "p95": {"mean": 11.0 if is_control else 10.7},
                            "p99": {"mean": 12.0 if is_control else 11.5},
                            "p999": {"mean": 15.0 if is_control else 14.2},
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            return {
                "metadata_path": str(metadata_path),
                "submission_path": str(stage_dir / "submission.json"),
                "training_job_name": f"perf-{self.kwargs['git_ref']}",
            }

    class FakeExecutor:
        def __init__(self, *, max_workers: int):
            assert max_workers == expected_submission_count

        def submit(self, _fn, **kwargs):
            submitted_refs.append(kwargs["git_ref"])
            return FakeFuture(kwargs)

        def shutdown(self) -> None:
            return None

    monkeypatch.setattr(run_module, "ThreadPoolExecutor", FakeExecutor)
    monkeypatch.setattr(
        run_module,
        "_ensure_remote_parameter_source",
        lambda **_kwargs: "s3://fake-bucket/parameter.zip",
    )

    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")
    args = _run_args(
        tmp_path / "meta",
        parameter_source=str(parameter_path),
        treatments=["candidate-one", "candidate-two"],
        performance_sagemaker_job_prefix="qa",
        until="",
        only="system_performance",
    )
    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "completed"
    assert submitted_refs.count("v1.2.3") == 3
    assert submitted_refs.count("candidate-one") == 3
    assert submitted_refs.count("candidate-two") == 3


@pytest.mark.parametrize("composed", [False, True])
def test_remote_system_performance_resume_reuses_submitted_job(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, composed: bool
) -> None:
    import hotvect.offline.source_manifest as manifest_module
    from hotvect.offline.task import FixedCompositionSource

    jar_path = tmp_path / "algorithm.jar"
    jar_path.write_text("jar", encoding="utf-8")
    artifact = run_module._BuiltRefArtifact(
        git_ref="candidate",
        resolved_git_ref="candidate",
        artifact_name="ranker",
        artifact_version="1.0.0",
        git_commit="candidate-commit",
        jar_path=jar_path,
        build_dir=tmp_path,
    )
    submissions = 0
    shared_jar = tmp_path / "shared.jar"
    shared_jar.write_bytes(b"shared")
    domain_jar = tmp_path / "domain.jar"
    domain_jar.write_bytes(b"domain")
    scenario = (
        {
            "composition": {
                "root": "ranker@old",
                "algorithms": {
                    "ranker@old": {"jar_uri": "s3://bucket/old.jar"},
                    "shared@1": {"jar_uri": shared_jar.as_uri()},
                },
                "slot_bindings": {"features": "shared@1"},
            },
            "domain_model_jars": [str(domain_jar)],
        }
        if composed
        else {}
    )
    monkeypatch.setattr(
        run_module,
        "read_algorithm_definition_from_jar",
        lambda **kwargs: {"algorithm_name": "ranker", "algorithm_version": "1.0.0"},
    )
    (tmp_path / "execution-override.json").write_text("{}")
    uploaded_files = []
    uploaded_documents = {}
    monkeypatch.setattr(
        manifest_module,
        "upload_file_to_s3",
        lambda path, uri, client, **kwargs: uploaded_files.append(Path(path)),
    )
    monkeypatch.setattr(
        manifest_module,
        "upload_json_to_s3",
        lambda payload, uri, client, **kwargs: uploaded_documents.update({uri: payload}),
    )

    def fake_run_hv(*, args: list[str], log_path: Path, cwd: Path | None = None):
        del cwd
        nonlocal submissions
        submissions += 1
        if composed:
            assert "--parameter-s3-uri" not in args and "--algorithm-override" not in args
            manifest_module.stage_offline_algorithm_source(
                FixedCompositionSource(
                    Path(args[args.index("--composition") + 1]),
                    (Path(args[args.index("--domain-model-jar") + 1]),),
                ),
                destination_prefix="s3://bucket/staged",
                s3_client=object(),
                effective_algorithm_definition=None,
                parameter_s3_uri=None,
            )
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("SageMaker job submitted: perf-candidate\n", encoding="utf-8")
        return {"tail": ["SageMaker job submitted: perf-candidate"]}

    def fake_download(*, metadata_prefix: str, stage_dir: Path, s3_client):
        del metadata_prefix, s3_client
        metadata_path = stage_dir / "metadata" / "metadata.json"
        metadata_path.parent.mkdir(parents=True, exist_ok=True)
        metadata_path.write_text("{}\n", encoding="utf-8")
        return metadata_path

    class FakeSession:
        def client(self, service_name: str):
            return object()

    monkeypatch.setattr(run_module, "_run_hv", fake_run_hv)
    monkeypatch.setattr(run_module, "_qa_run_boto_session", lambda assume_role_arn: FakeSession())
    monkeypatch.setattr(
        run_module,
        "_wait_for_sagemaker_training_job",
        lambda **kwargs: {
            "TrainingJobStatus": "Completed",
            "HyperParameters": {"s3_uri_metadata": "s3://bucket/perf-candidate/metadata"},
        },
    )
    monkeypatch.setattr(run_module, "_download_system_performance_metadata", fake_download)

    arguments = {
        "scenario": scenario,
        "git_ref": "candidate",
        "artifact": artifact,
        "algorithm_name": "ranker",
        "source_s3_uri": "s3://bucket/source.jsonl",
        "parameter_s3_uri": "s3://bucket/parameter.zip",
        "stage_dir": tmp_path / "stage",
        "system_performance_options": {"sagemaker_job_prefix": "qa"},
        "execution_override_path": tmp_path / "execution-override.json",
    }
    first = run_module._run_remote_system_performance_job(**arguments)
    Path(first["metadata_path"]).unlink()
    second = run_module._run_remote_system_performance_job(**arguments)

    assert submissions == 1
    assert first["training_job_name"] == second["training_job_name"] == "perf-candidate"
    if composed:
        assert set(uploaded_files) == {jar_path, shared_jar, domain_jar}
        staged = uploaded_documents["s3://bucket/staged/composition.json"]
        assert staged["root"] == "ranker@1.0.0"
        assert "ranker@old" not in staged["algorithms"]
        assert staged["algorithms"]["ranker@1.0.0"]["parameter"]["uri"] == "s3://bucket/parameter.zip"
        assert staged["algorithms"]["shared@1"]["jar_uri"].startswith("s3://bucket/staged/")
        assert staged["slot_bindings"] == {"features": "shared@1"}


def test_qa_run_can_execute_remote_system_performance_with_per_ref_parameter_zips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)

    uploaded: list[tuple[str, str]] = []
    hv_calls: list[list[str]] = []

    def fake_run_hv(*, args: list[str], log_path: Path, cwd: Path | None = None):
        del cwd
        hv_calls.append(list(args))
        log_path.parent.mkdir(parents=True, exist_ok=True)
        if args[0] != "performance-test":
            raise AssertionError(f"Unexpected hv command in per-ref perf test: {args}")
        is_control = "v1.2.3" in str(log_path)
        job_name = "perf-control" if is_control else "perf-treatment"
        log_path.write_text(f"SageMaker job submitted: {job_name}\n", encoding="utf-8")
        return {
            "command": args,
            "log_path": str(log_path),
            "tail": [f"SageMaker job submitted: {job_name}"],
        }

    class FakeS3Client:
        def upload_file(self, Filename: str, Bucket: str, Key: str):
            uploaded.append((Filename, f"s3://{Bucket}/{Key}"))

        def download_file(self, Bucket: str, Key: str, Filename: str):
            target = Path(Filename)
            target.parent.mkdir(parents=True, exist_ok=True)
            is_control = "perf-control" in Key
            payload = {
                "max_memory_usage": 1000.0 if is_control else 900.0,
                "mean_throughput": 500.0 if is_control else 520.0,
                "response_time_metrics": {
                    "mean": {"mean": 10.0 if is_control else 9.0},
                    "p50": {"mean": 8.0 if is_control else 7.0},
                    "p75": {"mean": 9.0 if is_control else 8.0},
                    "p95": {"mean": 11.0 if is_control else 9.5},
                    "p99": {"mean": 12.0 if is_control else 10.0},
                    "p999": {"mean": 15.0 if is_control else 13.0},
                    "mean_throughput": {"mean": 480.0 if is_control else 500.0},
                },
            }
            target.write_text(json.dumps(payload) + "\n", encoding="utf-8")

    class FakeSageMakerClient:
        def describe_training_job(self, TrainingJobName: str):
            return {
                "TrainingJobStatus": "Completed",
                "HyperParameters": {
                    "s3_uri_metadata": f"s3://fake-bucket/{TrainingJobName}/metadata",
                },
            }

    class FakeSession:
        def client(self, service_name: str):
            if service_name == "s3":
                return FakeS3Client()
            if service_name == "sagemaker":
                return FakeSageMakerClient()
            raise AssertionError(f"Unexpected boto client request: {service_name}")

    monkeypatch.setattr(run_module, "_run_hv", fake_run_hv)
    monkeypatch.setattr(run_module, "_qa_run_boto_session", lambda assume_role_arn: FakeSession())

    control_parameter = _write_fake_parameter_zip(
        tmp_path / "control.parameters.zip",
        root_version="1.2.3",
        child_version="1.2.3",
    )
    treatment_parameter = _write_fake_parameter_zip(
        tmp_path / "treatment.parameters.zip",
        root_version="1.2.4",
        child_version="1.2.4",
    )
    sagemaker_config = tmp_path / "sagemaker.json"
    sagemaker_config.write_text(
        json.dumps({"OutputDataConfig": {"S3OutputPath": "s3://ml-exp-example/temp/test-output"}}),
        encoding="utf-8",
    )

    args = _run_args(
        tmp_path / "meta",
        parameter_source="",
        control_parameter_source=str(control_parameter),
        treatment_parameter_sources=[str(treatment_parameter)],
        performance_sagemaker_config=str(sagemaker_config),
        performance_sample_pool_size=64,
        only="system_performance",
        until="",
    )
    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "completed"
    assert payload["stage_sequence"] == ["system_performance"]
    assert payload["stage_status"]["system_performance"] == "passed"
    assert payload["parameter_source"] is None
    assert payload["parameter_sources"]["control"]["source"] == str(control_parameter)
    assert payload["parameter_sources"]["treatments"][0]["source"] == str(treatment_parameter)
    performance_calls = [call for call in hv_calls if call[0] == "performance-test"]
    assert len(performance_calls) == 6
    parameter_uris = [call[call.index("--parameter-s3-uri") + 1] for call in performance_calls]
    assert len(set(parameter_uris)) == 2
    assert any("v1.2.3" in uri for uri in parameter_uris)
    assert any("feature_v1.2.4-cleanup" in uri for uri in parameter_uris)
    assert len(uploaded) == 2


def test_ensure_remote_parameter_source_reuses_matching_staged_object(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")
    uploads: list[tuple[str, str, str]] = []
    head_requests: list[tuple[str, str]] = []

    class FakeS3Client:
        def head_object(self, Bucket: str, Key: str):
            head_requests.append((Bucket, Key))
            return {"ContentLength": parameter_path.stat().st_size}

        def upload_file(self, Filename: str, Bucket: str, Key: str):
            uploads.append((Filename, Bucket, Key))

    class FakeSession:
        def client(self, service_name: str):
            if service_name != "s3":
                raise AssertionError(f"Unexpected boto client request: {service_name}")
            return FakeS3Client()

    monkeypatch.setattr(run_module, "_qa_run_boto_session", lambda assume_role_arn: FakeSession())

    staged_s3_uri = run_module._ensure_remote_parameter_source(
        parameter_source=str(parameter_path),
        run_id="qa-run",
        stage_dir=tmp_path / "stage",
        system_performance_options={"s3_output_base": "s3://example-bucket/temp/test-output"},
    )

    assert staged_s3_uri.endswith("/_hv_qa/qa/qa-run/parameter_artifacts/predict.parameters.zip")
    assert len(head_requests) == 1
    assert uploads == []


def test_qa_run_fails_fast_on_parameter_source_version_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)

    parameter_path = _write_fake_parameter_zip(
        tmp_path / "predict.parameters.zip",
        root_version="1.1.13",
        child_version="1.1.13",
    )

    def fail_if_hv_runs(*, args: list[str], log_path: Path, cwd: Path | None = None):
        raise AssertionError(f"hv should not run when parameter validation fails: {args}")

    def fake_as_locally_available_content(cache_path: str | None, local_cache_path: str) -> str | None:
        del local_cache_path
        if cache_path is None:
            return None
        if cache_path == str(parameter_path):
            return str(parameter_path)
        if cache_path.startswith("s3://"):
            raise AssertionError("source localized before parameter validation")
        path = Path(cache_path)
        return str(path) if path.exists() else None

    monkeypatch.setattr(run_module, "_run_hv", fail_if_hv_runs)
    monkeypatch.setattr(run_module, "as_locally_available_content", fake_as_locally_available_content)

    args = _run_args(
        tmp_path / "meta",
        parameter_source=str(parameter_path),
        until="encode_parity",
    )
    with pytest.raises(ValueError):
        run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["state"] == "failed"
    assert payload["stage_status"]["encode_parity"] == "failed"
    assert "packages example-ranking-model version 1.1.13" in (payload["stage_results"]["encode_parity"]["error"])
    assert "source localized before parameter validation" not in payload["stage_results"]["encode_parity"]["error"]


def test_qa_run_predict_parity_compares_all_unordered_prediction_shards(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")
    local_source = tmp_path / "predict-source.jsonl"
    local_source.write_text('{"example_id":"ex-1"}\n', encoding="utf-8")

    def fake_run_hv(*, args: list[str], log_path: Path, cwd: Path | None = None):
        del cwd
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("ok\n", encoding="utf-8")
        side_slug = log_path.parent.name
        is_control = side_slug == "v1.2.3"
        command = args[0]
        metadata_dir = Path(args[args.index("--metadata-path") + 1])
        metadata_dir.mkdir(parents=True, exist_ok=True)

        if command == "encode":
            dest_path = Path(args[args.index("--dest-path") + 1])
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_text("1\tfeature_a\tfeature_b\n", encoding="utf-8")
            schema_path = Path(args[args.index("--dest-schema-path") + 1])
            schema_path.parent.mkdir(parents=True, exist_ok=True)
            schema_path.write_text(
                json.dumps({"columns": ["label", "feature_a", "feature_b"]}) + "\n",
                encoding="utf-8",
            )
            (metadata_dir / "metadata.json").write_text(json.dumps({"ok": True}) + "\n", encoding="utf-8")
            return {"command": args, "log_path": str(log_path), "tail": []}

        if command == "performance-test":
            payload = {
                "max_memory_usage": 1000.0 if is_control else 980.0,
                "mean_throughput": 500.0 if is_control else 510.0,
                "response_time_metrics": {
                    "mean_throughput": {"mean": 480.0 if is_control else 490.0},
                    "mean": {"mean": 10.0 if is_control else 9.8},
                    "p50": {"mean": 8.0 if is_control else 7.9},
                    "p75": {"mean": 9.0 if is_control else 8.8},
                    "p95": {"mean": 11.0 if is_control else 10.7},
                    "p99": {"mean": 12.0 if is_control else 11.5},
                    "p999": {"mean": 15.0 if is_control else 14.2},
                },
            }
            (metadata_dir / "metadata.json").write_text(json.dumps(payload) + "\n", encoding="utf-8")
            return {"command": args, "log_path": str(log_path), "tail": []}

        assert command == "predict"
        dest_dir = Path(args[args.index("--dest-path") + 1])
        dest_dir.mkdir(parents=True, exist_ok=True)
        (metadata_dir / "metadata.json").write_text(json.dumps({"ok": True}) + "\n", encoding="utf-8")

        shard_payloads = (
            {
                "shard_0.jsonl": [
                    {
                        "example_id": "ex-2",
                        "result": [
                            {"action_id": "a1", "rank": 1, "score": 0.6},
                            {"action_id": "a2", "rank": 2, "score": 0.2},
                        ],
                    }
                ],
                "shard_1.jsonl": [
                    {
                        "example_id": "ex-1",
                        "result": [
                            {"action_id": "a1", "rank": 1, "score": 0.8},
                            {"action_id": "a2", "rank": 2, "score": 0.1},
                        ],
                    }
                ],
            }
            if is_control
            else {
                "shard_0.jsonl": [
                    {
                        "example_id": "ex-1",
                        "result": [
                            {"action_id": "a1", "rank": 1, "score": 0.8},
                            {"action_id": "a2", "rank": 2, "score": 0.1},
                        ],
                    }
                ],
                "shard_1.jsonl": [
                    {
                        "example_id": "ex-2",
                        "result": [
                            {"action_id": "a1", "rank": 1, "score": 0.6},
                            {"action_id": "a2", "rank": 2, "score": 0.2},
                        ],
                    }
                ],
            }
        )
        for filename, records in shard_payloads.items():
            (dest_dir / filename).write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
        return {"command": args, "log_path": str(log_path), "tail": []}

    monkeypatch.setattr(run_module, "_run_hv", fake_run_hv)

    args = _run_args(
        tmp_path / "meta",
        parameter_source=str(parameter_path),
        source_path=str(local_source),
        until="predict_parity",
        only="",
    )
    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "created"
    assert payload["state"] == "completed"
    assert payload["stage_status"]["predict_parity"] == "passed"
    stage_result = payload["stage_results"]["predict_parity"]
    treatment = stage_result["treatments"][0]
    assert treatment["status"]["output_equivalent"] is True
    comparison = json.loads(Path(treatment["artifacts"]["comparison_path"]).read_text(encoding="utf-8"))
    assert comparison["status"] == "passed"
    assert comparison["processed_lines"] == 2
    assert len(comparison["normalization"]["control"]["input_files"]) == 2
    assert len(comparison["normalization"]["treatment"]["input_files"]) == 2


def test_qa_run_encode_parity_passes_when_treatment_matches_control_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")

    def failing_run_hv(*, args: list[str], log_path: Path, cwd: Path | None = None):
        del cwd
        log_path.parent.mkdir(parents=True, exist_ok=True)
        metadata_dir = Path(args[args.index("--metadata-path") + 1])
        metadata_dir.mkdir(parents=True, exist_ok=True)
        offline_log = metadata_dir / "hotvect-offline-utils.log"
        throwable = (
            "Caused by: java.lang.IllegalStateException: shared synthetic encode failure\n"
            "\tat org.example.Encode.run(Encode.java:42)\n"
            "\t... 4 common frames omitted"
        )
        offline_log.write_text(throwable + "\n", encoding="utf-8")
        raise run_module._HvCommandFailure(
            "hv encode failed: java.lang.IllegalStateException: shared synthetic encode failure",
            command_name=args[0],
            hv_args=args,
            wrapper_cmd=["python", "hv", *args],
            log_path=str(log_path),
            metadata_dir=str(metadata_dir),
            log_paths={"hotvect_offline_utils": str(offline_log), "command": str(log_path)},
            log_tail={"hotvect_offline_utils": throwable.splitlines()},
            root_cause="java.lang.IllegalStateException: shared synthetic encode failure",
            throwable_stacktrace=throwable,
            return_code=1,
            cwd=None,
        )

    monkeypatch.setattr(run_module, "_run_hv", failing_run_hv)

    args = _run_args(
        tmp_path / "meta",
        parameter_source=str(parameter_path),
        until="encode_parity",
        only="",
    )
    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "created"
    assert payload["state"] == "completed"
    assert payload["stage_status"]["encode_parity"] == "passed"
    stage_result = payload["stage_results"]["encode_parity"]
    assert stage_result["control"]["status"]["jobs_complete"] is False
    treatment = stage_result["treatments"][0]
    assert treatment["status"]["jobs_complete"] is False
    assert treatment["status"]["matched_control_failure"] is True
    failure_comparison = json.loads(Path(treatment["artifacts"]["failure_comparison_path"]).read_text(encoding="utf-8"))
    assert failure_comparison["equivalent"] is True
    assert failure_comparison["matched_on"] == "throwable_stacktrace"
    assert failure_comparison["notes"] == []


def test_qa_run_encode_parity_accepts_matching_root_cause_with_stacktrace_drift(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")

    def failing_run_hv(*, args: list[str], log_path: Path, cwd: Path | None = None):
        del cwd
        log_path.parent.mkdir(parents=True, exist_ok=True)
        metadata_dir = Path(args[args.index("--metadata-path") + 1])
        metadata_dir.mkdir(parents=True, exist_ok=True)
        offline_log = metadata_dir / "hotvect-offline-utils.log"
        shared_root_cause = "java.lang.IllegalStateException: shared synthetic encode failure"
        algorithm_jar = args[args.index("--algorithm-jar") + 1]
        if algorithm_jar.endswith("feature_v1.2.4-cleanup.jar"):
            throwable = (
                "Caused by: java.lang.IllegalStateException: shared synthetic encode failure\n"
                "\tat org.example.ExampleFeatureState.fetch(ExampleFeatureState.java:10)\n"
                "\t... 4 common frames omitted"
            )
        else:
            throwable = (
                "Caused by: java.lang.IllegalStateException: shared synthetic encode failure\n"
                "\tat org.example.InMemoryExampleFeatureState.fetch(InMemoryExampleFeatureState.java:20)\n"
                "\t... 4 common frames omitted"
            )
        offline_log.write_text(throwable + "\n", encoding="utf-8")
        raise run_module._HvCommandFailure(
            f"hv encode failed: {shared_root_cause}",
            command_name=args[0],
            hv_args=args,
            wrapper_cmd=["python", "hv", *args],
            log_path=str(log_path),
            metadata_dir=str(metadata_dir),
            log_paths={"hotvect_offline_utils": str(offline_log), "command": str(log_path)},
            log_tail={"hotvect_offline_utils": throwable.splitlines()},
            root_cause=shared_root_cause,
            throwable_stacktrace=throwable,
            return_code=1,
            cwd=None,
        )

    monkeypatch.setattr(run_module, "_run_hv", failing_run_hv)

    args = _run_args(
        tmp_path / "meta",
        parameter_source=str(parameter_path),
        until="encode_parity",
        only="",
    )
    run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["action"] == "created"
    assert payload["state"] == "completed"
    assert payload["stage_status"]["encode_parity"] == "passed"
    treatment = payload["stage_results"]["encode_parity"]["treatments"][0]
    assert treatment["status"]["matched_control_failure"] is True
    failure_comparison = json.loads(Path(treatment["artifacts"]["failure_comparison_path"]).read_text(encoding="utf-8"))
    assert failure_comparison["equivalent"] is True
    assert failure_comparison["matched_on"] == "root_cause"
    assert failure_comparison["mismatches"] == []
    assert any("throwable_stacktrace differed" in note for note in failure_comparison["notes"])


def test_missing_git_ref_message_includes_similar_refs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo_path = tmp_path / "repo"
    repo_path.mkdir()
    monkeypatch.setattr(
        run_module,
        "_list_known_git_refs",
        lambda path: ["feature/v1.2.3-cache-example", "feature/v1.2.4-runtime-compare"] if path == repo_path else [],
    )

    message = run_module._missing_git_ref_message(repo_path=repo_path, git_ref="feature/v1.2.4-cache-example")

    assert "Git ref 'feature/v1.2.4-cache-example' was not found" in message
    assert "feature/v1.2.3-cache-example" in message
    assert "feature/v1.2.4-runtime-compare" in message


def test_retry_transient_aws_errors_retries_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = {"count": 0}
    monkeypatch.setattr(run_module.time, "sleep", lambda _seconds: None)

    def operation() -> str:
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise run_module.ReadTimeoutError(
                endpoint_url="https://api.sagemaker.eu-central-1.amazonaws.com/",
                error=TimeoutError("handshake timed out"),
            )
        return "ok"

    assert run_module._retry_transient_aws_errors(operation) == "ok"
    assert attempts["count"] == 2


def test_localize_sampled_input_samples_s3_prefix_without_full_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    records = [json.dumps({"example_id": f"ex-{index}"}) + "\n" for index in range(5)]
    objects = {
        "prefix/part-00000.json.gz": gzip.compress("".join(records).encode("utf-8")),
        "prefix/part-00001.json.gz": gzip.compress(b'{"example_id":"unused"}\n'),
    }

    class FakePaginator:
        def paginate(self, *, Bucket: str, Prefix: str):
            assert Bucket == "bucket"
            assert Prefix == "prefix/"
            return [
                {
                    "Contents": [
                        {"Key": "prefix/_SUCCESS", "Size": 1},
                        {"Key": "prefix/part-00001.json.gz", "Size": len(objects["prefix/part-00001.json.gz"])},
                        {"Key": "prefix/part-00000.json.gz", "Size": len(objects["prefix/part-00000.json.gz"])},
                    ]
                }
            ]

    class FakeS3Client:
        def __init__(self):
            self.read_keys: list[str] = []

        def get_paginator(self, name: str):
            assert name == "list_objects_v2"
            return FakePaginator()

        def get_object(self, *, Bucket: str, Key: str):
            assert Bucket == "bucket"
            self.read_keys.append(Key)
            return {"Body": BytesIO(objects[Key])}

    fake_client = FakeS3Client()

    def fake_boto3_client(service_name: str):
        assert service_name == "s3"
        return fake_client

    monkeypatch.setattr(run_module.boto3, "client", fake_boto3_client)

    resolved = run_module._localize_sampled_input_content(
        "s3://bucket/prefix/",
        cache_dir=tmp_path / "cache",
        sample_count=3,
    )

    sample_path = Path(resolved) / "part-00000.json.gz"
    with gzip.open(sample_path, "rt", encoding="utf-8") as sample_file:
        sampled_records = [json.loads(line) for line in sample_file]
    metadata_path = Path(resolved).parent / f"{Path(resolved).name}.metadata.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))

    assert [record["example_id"] for record in sampled_records] == ["ex-0", "ex-1", "ex-2"]
    assert fake_client.read_keys == ["prefix/part-00000.json.gz"]
    assert metadata["listed_object_count"] == 2
    assert metadata["read_object_count"] == 1
    assert [path.name for path in Path(resolved).iterdir()] == ["part-00000.json.gz"]


def test_qa_run_failure_output_contains_debug_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    parameter_path = _write_fake_parameter_zip(tmp_path / "predict.parameters.zip")

    source_path = tmp_path / "source.jsonl"
    source_path.write_text('{"example_id":"ex-1"}\n', encoding="utf-8")

    def failing_run_hv(*, args: list[str], log_path: Path, cwd: Path | None = None):
        del cwd
        log_path.parent.mkdir(parents=True, exist_ok=True)
        metadata_dir = Path(args[args.index("--metadata-path") + 1])
        metadata_dir.mkdir(parents=True, exist_ok=True)
        if log_path.parent.name != "feature_v1.2.4-cleanup":
            dest_path = Path(args[args.index("--dest-path") + 1])
            dest_path.parent.mkdir(parents=True, exist_ok=True)
            dest_path.write_text("1\tfeature_a\tfeature_b\n", encoding="utf-8")
            schema_path = Path(args[args.index("--dest-schema-path") + 1])
            schema_path.parent.mkdir(parents=True, exist_ok=True)
            schema_path.write_text(
                json.dumps({"columns": ["label", "feature_a", "feature_b"]}) + "\n",
                encoding="utf-8",
            )
            (metadata_dir / "metadata.json").write_text(json.dumps({"ok": True}) + "\n", encoding="utf-8")
            return {"command": args, "log_path": str(log_path), "tail": []}

        offline_log = metadata_dir / "hotvect-offline-utils.log"
        offline_log.write_text(
            "\n".join(
                [
                    "Caused by: java.lang.IllegalStateException: synthetic encode failure",
                    "\tat org.example.Encode.run(Encode.java:42)",
                    "\t... 4 common frames omitted",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        raise run_module._HvCommandFailure(
            "hv encode failed: java.lang.IllegalStateException: synthetic encode failure",
            command_name=args[0],
            hv_args=args,
            wrapper_cmd=["python", "hv", *args],
            log_path=str(log_path),
            metadata_dir=str(metadata_dir),
            log_paths={"hotvect_offline_utils": str(offline_log), "command": str(log_path)},
            log_tail={
                "hotvect_offline_utils": [
                    "Caused by: java.lang.IllegalStateException: synthetic encode failure",
                    "\tat org.example.Encode.run(Encode.java:42)",
                ]
            },
            root_cause="java.lang.IllegalStateException: synthetic encode failure",
            throwable_stacktrace=(
                "Caused by: java.lang.IllegalStateException: synthetic encode failure\n"
                "\tat org.example.Encode.run(Encode.java:42)\n"
                "\t... 4 common frames omitted"
            ),
            return_code=1,
            cwd=None,
        )

    monkeypatch.setattr(run_module, "_run_hv", failing_run_hv)

    args = _run_args(
        tmp_path / "meta",
        parameter_source=str(parameter_path),
        source_path=str(source_path),
        until="encode_parity",
    )
    with pytest.raises(ValueError):
        run_module.StartCommand().execute(args)

    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["state"] == "failed"
    assert payload["stage_status"]["encode_parity"] == "failed"
    assert payload["debug_handoff"]["failed_stage"] == "encode_parity"
    assert "synthetic encode failure" in payload["debug_handoff"]["failure_summary"]
    assert payload["debug_handoff"]["criteria"]["id"] == "noninferiority"
    assert payload["debug_handoff"]["refs"]["control"]["git_ref"] == "v1.2.3"
    assert payload["debug_handoff"]["requested_stages"] == ["encode_parity"]
    assert payload["debug_handoff"]["stage_debug"]["kind"] == "hv_command_failure"
    assert payload["debug_handoff"]["run_files"]["status"].endswith("status.json")
    assert any(path.endswith("plan.json") for path in payload["debug_handoff"]["suggested_files"])
    stage_debug = payload["stage_results"]["encode_parity"]["debug"]
    assert stage_debug["kind"] == "hv_command_failure"
    assert stage_debug["command"]["command_name"] == "encode"
    assert stage_debug["command"]["hv_args"][0] == "encode"
    assert "synthetic encode failure" in stage_debug["root_cause"]
    assert "org.example.Encode.run" in stage_debug["throwable_stacktrace"]
    assert os.path.isabs(stage_debug["log_paths"]["command"])
    assert os.path.isabs(stage_debug["metadata_dir"])


def test_run_hv_works_without_checkout_bin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", str(run_module._python_dir()))
    monkeypatch.setattr(run_module, "_python_dir", lambda: tmp_path)
    log = tmp_path / "hv.log"
    run_module._run_hv(args=["algorithm", "encode", "--help"], log_path=log, cwd=tmp_path)
    assert "--algorithm-name" in log.read_text()


def test_run_hv_reports_logged_root_cause_from_metadata_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    metadata_dir = tmp_path / "metadata"
    metadata_dir.mkdir(parents=True, exist_ok=True)
    (metadata_dir / "hotvect-offline-utils.log").write_text(
        "\n".join(
            [
                "10 main INFO - Running ExamplePredictTask",
                "20 main ERROR - Error while running:org.example.ExamplePredictTask@00000001",
                "Caused by: java.lang.IllegalStateException: Example feature state is missing. "
                "Expected either key ending with example_feature_state.jsonl or ordered shards matching "
                "example_feature_state-00000.jsonl, available keys: [in_memory_example_feature_state-00000.jsonl]",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    def fake_run_logged_command(
        cmd: list[str],
        *,
        log_path: Path,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
    ) -> dict[str, object]:
        del cwd, env
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("", encoding="utf-8")
        raise subprocess.CalledProcessError(returncode=1, cmd=cmd, output="")

    monkeypatch.setattr(run_module, "_run_logged_command", fake_run_logged_command)

    with pytest.raises(RuntimeError) as exc_info:
        run_module._run_hv(
            args=[
                "predict",
                "--algorithm-name",
                "example-ranking-algorithm",
                "--metadata-path",
                str(metadata_dir),
            ],
            log_path=tmp_path / "command.log",
        )

    message = str(exc_info.value)
    assert message.startswith("hv predict failed:")
    assert "Example feature state is missing." in message
    assert "example_feature_state.jsonl" in message
    assert "Available keys omitted." in message
    assert isinstance(exc_info.value, run_module._HvCommandFailure)
    assert exc_info.value.throwable_stacktrace is not None
    assert "Caused by: java.lang.IllegalStateException: Example feature state is missing." in (
        exc_info.value.throwable_stacktrace
    )
    assert "example_feature_state-00000.jsonl" in exc_info.value.throwable_stacktrace


def test_extract_logged_throwable_stacktrace_returns_last_java_cause_block(tmp_path: Path) -> None:
    log_path = tmp_path / "hotvect-offline-utils.log"
    log_path.write_text(
        "\n".join(
            [
                "12 main ERROR - Error while running:com.hotvect.task@1",
                "java.lang.RuntimeException: wrapper failure",
                "\tat com.hotvect.Runner.run(Runner.java:10)",
                "Caused by: java.lang.IllegalStateException: first cause",
                "\tat com.hotvect.Step.one(Step.java:20)",
                "13 main ERROR - Exception encountered",
                "java.util.concurrent.ExecutionException: wrapper failure",
                "\tat com.hotvect.Task.call(Task.java:30)",
                "Caused by: java.lang.IllegalStateException: final root cause",
                "\tat org.example.Encode.run(Encode.java:42)",
                "\t... 4 common frames omitted",
                "14 main INFO - done",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    throwable_stacktrace = run_module._extract_logged_throwable_stacktrace(log_path)

    assert throwable_stacktrace == (
        "Caused by: java.lang.IllegalStateException: final root cause\n"
        "\tat org.example.Encode.run(Encode.java:42)\n"
        "\t... 4 common frames omitted"
    )


@pytest.mark.parametrize("stage", ["audit_parity", "encode_parity", "predict_parity", "system_performance"])
def test_qa_composition_freezes_shared_bindings_and_replaces_each_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], stage: str
) -> None:
    _patch_config_defaults(monkeypatch)
    _patch_builds(monkeypatch)
    _patch_algorithm_definition_derivation(monkeypatch)
    _patch_hv_runner(monkeypatch)
    read_definition = run_module.read_algorithm_definition_from_jar

    def versioned_definition(**kwargs):
        definition = read_definition(**kwargs)
        definition["algorithm_version"] = "1.2.3" if "v1.2.3" in kwargs["algorithm_jar_path"].name else "1.2.4"
        return definition

    monkeypatch.setattr(run_module, "read_algorithm_definition_from_jar", versioned_definition)
    original = {
        "root": "original@1",
        "algorithms": {
            "original@1": {"jar_uri": "s3://artifacts/old-root.jar"},
            "feature-state@1": {
                "jar_uri": "s3://artifacts/state.jar",
                "parameter": {"uri": "s3://artifacts/state.zip"},
            },
        },
        "slot_bindings": {"features": "feature-state@1"},
        "root_definition": {"algorithm_name": "original", "algorithm_version": "1"},
    }
    composition_path = tmp_path / "composition.json"
    composition_path.write_text(json.dumps(original))
    domain = tmp_path / "domain.jar"
    domain.write_bytes(b"domain")
    parameters = _write_fake_parameter_zip(tmp_path / "parameters.zip")
    documents = []
    runner = run_module._run_hv

    def capture(*, args, log_path, cwd=None):
        assert "--algorithm-jar" not in args and "--parameter-path" not in args
        assert args[args.index("--domain-model-jar") + 1] == str(domain)
        document = json.loads(Path(args[args.index("--composition") + 1]).read_text())
        documents.append(document)
        assert document["algorithms"]["feature-state@1"] == original["algorithms"]["feature-state@1"]
        assert document["slot_bindings"] == original["slot_bindings"]
        assert "original@1" not in document["algorithms"]
        assert document["algorithms"][document["root"]]["parameter"]["uri"] == parameters.as_uri()
        composition_path.write_text("{}")
        return runner(args=args, log_path=log_path, cwd=cwd)

    monkeypatch.setattr(run_module, "_run_hv", capture)
    args = _run_args(
        tmp_path / "meta",
        composition=str(composition_path),
        domain_model_jar=[str(domain)],
        parameter_source=str(parameters),
        evaluation_criteria="exact",
        only=stage,
        until="",
        performance_runner="local",
        performance_trials=3,
    )
    run_module.StartCommand().execute(args)
    payload = json.loads(capsys.readouterr().out)
    assert payload["state"] == "completed"
    assert len(documents) == (6 if stage == "system_performance" else 2)
    plan = json.loads((Path(payload["run_dir"]) / "plan.json").read_text())
    assert plan["composition"] == original
    assert plan["stage_options"]["backtest"]["domain_model_jars"] == [str(domain)]
    assert documents[0]["root"].endswith("@1.2.3")
    assert documents[-1]["root"].endswith("@1.2.4")
    if stage in {"predict_parity", "system_performance"}:
        task = "predict" if stage == "predict_parity" else "performance-test"
        assert (
            documents[0]["root_definition"]["hotvect_execution_parameters"][task]
            == documents[-1]["root_definition"]["hotvect_execution_parameters"][task]
        )
    if stage == "predict_parity":
        run_module.StartCommand().execute(
            _run_args(
                tmp_path / "meta",
                resume=payload["run_id"],
                control="",
                treatments=[],
                last_test_date="",
                backtest_days="",
                evaluation_criteria="",
                only=stage,
                until="",
            )
        )
        assert json.loads(capsys.readouterr().out)["state"] == "completed"
        assert len(documents) == 4


def test_qa_composition_cannot_be_silently_ignored_by_training_backtests() -> None:
    with pytest.raises(ValueError, match="training backtests resolve their own dependencies"):
        run_module._validate_composition_stages({"root": "ranker@1"}, ["multi_day_backtest"])


def test_qa_cutoff_preserves_utc_time_and_saved_result_identity(tmp_path):
    context = run_module._resolve_offline_context(
        last_test_date=None, backtest_days=2, training_cutoff_time="2000-08-06T13:00:00+01:00"
    )
    assert context["training_cutoff_time"] == "2000-08-06T12:00:00+00:00"
    assert run_module._offline_cutoff_for_date(context, "2000-08-05").isoformat() == "2000-08-05T12:00:00+00:00"
    sources = []
    for day in ("2000-08-05", "2000-08-06"):
        path = tmp_path / (day + ".json")
        path.write_text(json.dumps({"algorithm_id": "ranker@1", "test_data_time": day + "T12:00:00Z"}))
        sources.append(str(path))
    result = run_module._materialize_existing_backtest_results(
        result_sources=sources, output_base_dir=tmp_path / "output", offline_context=context
    )
    assert len(result["results"]) == 2
    Path(sources[0]).write_text(json.dumps({"algorithm_id": "ranker@1", "test_data_time": "2000-08-05"}))
    with pytest.raises(ValueError, match="requested QA cutoff"):
        run_module._materialize_existing_backtest_results(
            result_sources=sources, output_base_dir=tmp_path / "wrong", offline_context=context
        )


def test_production_selection_uses_logical_cutoff_after_registration_availability(monkeypatch):
    from hotvect.qa.commands.run import _resolve_prod_default_date_matched_parameters

    parameters = [
        _catalog_parameter("old-backfill", datetime(2000, 8, 5, 11, tzinfo=timezone.utc)),
        _catalog_parameter("new-z", datetime(2000, 8, 5, 9, tzinfo=timezone.utc)),
        _catalog_parameter("new-A", datetime(2000, 8, 5, 10, tzinfo=timezone.utc)),
        _catalog_parameter("future", datetime(2000, 8, 5, 13, tzinfo=timezone.utc)),
    ]
    for parameter, day in zip(parameters, (3, 4, 4, 5)):
        parameter.training_cutoff_time = datetime(2000, 8, day, tzinfo=timezone.utc)

    class Client:
        def get_algorithm_parameters_by_algorithm(self, name, version):
            assert (name, version) == ("catalog", "1.0.0")
            return parameters

    monkeypatch.setattr(run_module, "create_client_from_hotvect_config", Client)
    context = {
        "backtest_date_window": {"start_date": "2000-08-05", "end_date": "2000-08-05"},
        "training_cutoff_time": "2000-08-05T12:00:00Z",
    }
    control = {"algorithm": "catalog", "algorithm_version": "1.0.0", "slot_name": "catalog"}
    _, selected = _resolve_prod_default_date_matched_parameters(offline_context=context, control_resolution=control)
    assert selected["2000-08-05"]["algorithm_parameter_id"] == "new-z"
    del context["training_cutoff_time"]
    _, selected = _resolve_prod_default_date_matched_parameters(offline_context=context, control_resolution=control)
    assert selected["2000-08-05"]["algorithm_parameter_id"] == "future"
