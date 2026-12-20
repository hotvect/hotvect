import atexit
from pathlib import Path

import pytest


# Bundled jars are typically staged into hotvect/hotvectjar/ by build tooling.
# Unit tests only validate CLI argument composition, so create dummy jars if none are present.
def _ensure_offline_util_jar_present() -> None:
    jar_dir = Path(__file__).resolve().parents[2] / "hotvectjar"
    jar_dir.mkdir(parents=True, exist_ok=True)
    required_patterns = {
        "hotvect-offline-util-*-jar-with-dependencies.jar": "hotvect-offline-util-test-jar-with-dependencies.jar",
        "hotvect-algorithm-demo-*-jar-with-dependencies.jar": "hotvect-algorithm-demo-test-jar-with-dependencies.jar",
    }
    for pattern, filename in required_patterns.items():
        existing = list(jar_dir.glob(pattern))
        if len(existing) == 0:
            dummy = jar_dir / filename
            dummy.touch(exist_ok=True)
            atexit.register(lambda path=dummy: path.unlink(missing_ok=True))


def _make_pipeline(tmp_path: Path, *, algorithm_definition: dict, jvm_options=None):
    _ensure_offline_util_jar_present()
    from hotvect.pyhotvect import AlgorithmPipeline, AlgorithmPipelineContext

    pipeline = AlgorithmPipeline.__new__(AlgorithmPipeline)
    pipeline._prepared_offline_sources = {}
    pipeline.metadata_path = lambda: str(tmp_path / "metadata")
    pipeline.shared_dependencies = set()
    pipeline.dependency_pipelines = {}
    pipeline.algorithm_definition = algorithm_definition
    pipeline.algorithm_pipeline_context = AlgorithmPipelineContext(
        algorithm_jar_path=tmp_path / "algo.jar",
        data_base_path=tmp_path,
        metadata_base_path=tmp_path,
        output_base_path=tmp_path,
        jvm_options=jvm_options,
    )

    def _write_algorithm_definition() -> str:
        return str(tmp_path / "algorithm_definition.json")

    pipeline._write_algorithm_definition = _write_algorithm_definition
    return pipeline


def test_base_command_appends_exit_on_oom_when_no_jvm_options(tmp_path: Path):
    pipeline = _make_pipeline(tmp_path, algorithm_definition={}, jvm_options=None)

    command = pipeline._base_command(task_name="train", metadata_location=str(tmp_path / "meta"))

    assert command.count("-XX:+ExitOnOutOfMemoryError") == 1


def test_base_command_does_not_duplicate_exit_on_oom_when_provided_via_algorithm_definition(tmp_path: Path):
    pipeline = _make_pipeline(
        tmp_path,
        algorithm_definition={
            "hotvect_execution_parameters": {"jvm_args": ["-Xmx2g", "-XX:+ExitOnOutOfMemoryError"]},
        },
        jvm_options=["-Xmx512m"],
    )

    command = pipeline._base_command(task_name="train", metadata_location=str(tmp_path / "meta"))

    assert command.count("-XX:+ExitOnOutOfMemoryError") == 1


def test_base_command_does_not_duplicate_exit_on_oom_when_provided_via_pipeline_context(tmp_path: Path):
    pipeline = _make_pipeline(
        tmp_path,
        algorithm_definition={},
        jvm_options=["-Xmx2g", "-XX:+ExitOnOutOfMemoryError"],
    )

    command = pipeline._base_command(task_name="train", metadata_location=str(tmp_path / "meta"))

    assert command.count("-XX:+ExitOnOutOfMemoryError") == 1


def test_base_command_adds_default_heap_cap_when_only_non_heap_jvm_args_are_provided(tmp_path: Path):
    pipeline = _make_pipeline(
        tmp_path,
        algorithm_definition={},
        jvm_options=["-Dfoo=bar"],
    )

    command = pipeline._base_command(task_name="train", metadata_location=str(tmp_path / "meta"))

    assert "-Dfoo=bar" in command
    assert command.count("-XX:MaxRAMPercentage=80") == 1
    assert command.count("-XX:+ExitOnOutOfMemoryError") == 1


def test_base_command_rejects_conflicting_heap_options(tmp_path: Path):
    import pytest

    pipeline = _make_pipeline(
        tmp_path,
        algorithm_definition={},
        jvm_options=["-Xmx32g", "-XX:MaxRAMPercentage=80"],
    )

    with pytest.raises(ValueError, match="Specify either -Xmx"):
        pipeline._base_command(task_name="train", metadata_location=str(tmp_path / "meta"))


def test_base_command_uses_offline_util_subcommand_when_known_task(tmp_path: Path):
    pipeline = _make_pipeline(tmp_path, algorithm_definition={}, jvm_options=None)

    command = pipeline._base_command(task_name="predict", metadata_location=str(tmp_path / "meta"))

    main_index = command.index("com.hotvect.offlineutils.commandline.Main")
    assert command[main_index + 1] == "predict"
    assert "--predict" not in command


@pytest.mark.parametrize("task", ["generate-state", "generate-snapshot"])
def test_generate_state_does_not_include_execution_options(tmp_path: Path, task: str):
    pipeline = _make_pipeline(tmp_path, algorithm_definition={}, jvm_options=None)
    pipeline.algorithm_pipeline_context = pipeline.algorithm_pipeline_context._replace(
        max_threads=3,
        queue_length=7,
        read_queue_length=13,
        write_queue_length=17,
        batch_size=11,
    )

    command = pipeline._base_command(task_name=task, metadata_location=str(tmp_path / "meta"))

    main_index = command.index("com.hotvect.offlineutils.commandline.Main")
    assert command[main_index + 1] == task
    assert "--max-threads" not in command
    assert "--queue-length" not in command
    assert "--read-queue-length" not in command
    assert "--write-queue-length" not in command
    assert "--batch-size" not in command


def test_base_command_includes_split_queue_lengths_for_encode(tmp_path: Path):
    pipeline = _make_pipeline(tmp_path, algorithm_definition={}, jvm_options=None)
    pipeline.algorithm_pipeline_context = pipeline.algorithm_pipeline_context._replace(
        queue_length=7,
        read_queue_length=13,
        write_queue_length=17,
        batch_size=11,
    )

    command = pipeline._base_command(task_name="encode", metadata_location=str(tmp_path / "meta"))

    assert "--queue-length" in command
    assert command[command.index("--queue-length") + 1] == "7"
    assert "--read-queue-length" in command
    assert command[command.index("--read-queue-length") + 1] == "13"
    assert "--write-queue-length" in command
    assert command[command.index("--write-queue-length") + 1] == "17"


@pytest.mark.parametrize("task", ["generate-state", "generate-snapshot"])
def test_generate_state_uses_hyphenated_task_key_for_jvm_args(tmp_path: Path, task: str):
    pipeline = _make_pipeline(
        tmp_path,
        algorithm_definition={
            "hotvect_execution_parameters": {
                "generate-state": {"jvm_args": ["-Xmx2g"]},
            },
        },
        jvm_options=None,
    )

    command = pipeline._base_command(task_name=task, metadata_location=str(tmp_path / "meta"))

    assert "-Xmx2g" in command


@pytest.mark.parametrize("task_name", ["predict", "performance-test"])
@pytest.mark.parametrize("source_kind", ["fixed", "ems"])
def test_scoring_binds_current_root_to_existing_source(tmp_path: Path, task_name: str, source_kind: str):
    from hotvect.offline.task import EmsSnapshotSource, FixedCompositionSource

    domain = tmp_path / "domain.jar"
    (tmp_path / "composition.json").write_text("{}")
    source = (
        FixedCompositionSource(tmp_path / "composition.json", (domain,))
        if source_kind == "fixed"
        else EmsSnapshotSource("root-slot", tmp_path / "state.json", "/customer", (domain,))
    )
    pipeline = _make_pipeline(tmp_path, algorithm_definition={})
    pipeline.materialize_predict_parameter_package = lambda: str(tmp_path / "trained.parameters.zip")
    pipeline.algorithm_pipeline_context = pipeline.algorithm_pipeline_context._replace(algorithm_source=source)

    command = pipeline._base_command(task_name, str(tmp_path / "meta"))

    assert command[command.index("--algorithm-jar") + 1] == str(tmp_path / "algo.jar")
    assert command[command.index("--algorithm-definition") + 1] == str(tmp_path / "algorithm_definition.json")
    assert command[command.index("--parameters") + 1] == str(tmp_path / "trained.parameters.zip")
    assert command[command.index("--domain-model-jar") + 1] == str(domain)
    if source_kind == "fixed":
        assert command[command.index("--composition") + 1] == str(source.composition_path)
    else:
        assert command[command.index("--ems-state") + 1] == str(source.state_path)
        assert command[command.index("--assignment-key-json-pointer") + 1] == "/customer"
