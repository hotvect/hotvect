"""Real JVM command/SPI isolation, using only a JAR built from this checkout."""

import json
import subprocess
from pathlib import Path
from zipfile import ZipFile

import pytest

from hotvect import hotvectjar
from hotvect.cli.main import main
from hotvect.offline.task import DirectAlgorithmSource, OfflineTaskSpec, build_offline_task_main_args


@pytest.fixture
def generation_jar(tmp_path):
    source = tmp_path / "Generators.java"
    source.write_text(
        """
package fixture;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.input.*;
import com.hotvect.api.algodefinition.state.*;
import com.fasterxml.jackson.core.type.TypeReference;
import java.io.*;
import java.nio.file.*;
import java.util.*;
public class Generators {
    static Map<String,Object> write(Path destination, String value) {
        try { Files.writeString(destination, value); }
        catch (IOException error) { throw new UncheckedIOException(error); }
        return Map.of("value", value);
    }
    public static class Legacy extends TypeReference<String> implements StateGeneratorFactory {
        public StateGenerator getGenerator(AlgorithmDefinition definition, ClassLoader loader) {
            return (sources, destination) -> write(destination.toPath(), "legacy:" + new TreeMap<>(sources).values());
        }
    }
    public static class Patch implements PatchGeneratorFactory {
        public PatchGenerator getGenerator(AlgorithmDefinition definition, ClassLoader loader) {
            return request -> {
                Partitioned events = (Partitioned) request.sources().get("events");
                return write(request.destinationDir().resolve("value.txt"), "patch:" + request.baseTrainingCutoffTime()
                        + ".." + request.trainingCutoffTime() + " first=" + events.partitions().get(0).start());
            };
        }
    }
    public static class Snapshot implements SnapshotGeneratorFactory {
        public SnapshotGenerator getGenerator(AlgorithmDefinition definition, ClassLoader loader) {
            return request -> {
                Partitioned events = (Partitioned) request.sources().get("events");
                Unpartitioned catalog = (Unpartitioned) request.sources().get("catalog");
                Partition last = events.partitions().get(events.partitions().size() - 1);
                return write(request.destinationDir().resolve("value.txt"), "snapshot:" + request.trainingCutoffTime()
                        + " events=" + events.partitions().get(0).start() + ".." + events.endOf(last)
                        + " catalog=" + catalog.root().getFileName());
            };
        }
    }
}
"""
    )
    classes = tmp_path / "classes"
    classes.mkdir()
    subprocess.run(
        ["javac", "-cp", str(hotvectjar.HOTVECT_JAR_PATH), "-d", str(classes), str(source)],
        check=True,
        capture_output=True,
        text=True,
    )
    jar = tmp_path / "generators.jar"
    with ZipFile(jar, "w") as archive:
        for compiled in classes.rglob("*.class"):
            archive.write(compiled, str(compiled.relative_to(classes)))
        for name in ("legacy", "snapshot", "patch"):
            archive.writestr(
                f"{name}-algorithm-definition.json",
                json.dumps(
                    {
                        "algorithm_name": name,
                        "algorithm_version": "1",
                        "snapshot_generator_factory_classname": "fixture.Generators$" + name.title(),
                        "patch_generator_factory_classname": "fixture.Generators$" + name.title(),
                        "source_data": {},
                    }
                ),
            )
    return jar


def _invoke(tmp_path, jar, task, algorithm, *, request=None, source=None):
    spec = OfflineTaskSpec(
        task=task,
        metadata_path=tmp_path / f"{task}-{algorithm}-metadata",
        algorithm_source=DirectAlgorithmSource(jar, algorithm),
        generation_request_path=request,
        source_path=Path(source) if source else None,
        dest_path=tmp_path / "legacy.bin" if task == "generate-state" else None,
    )
    return subprocess.run(
        ["java", "-cp", str(hotvectjar.HOTVECT_JAR_PATH), *build_offline_task_main_args(spec)],
        capture_output=True,
        text=True,
    )


def _request(tmp_path):
    path = tmp_path / "request.json"
    path.write_text(
        json.dumps(
            {
                "training_cutoff_time": "2000-09-22T10:15:00Z",
                "sources": {
                    "events": {
                        "root": "events",
                        "partition_duration": "PT5M",
                        "partitions": [
                            {
                                "path": f"events/dt=2000-09-22/hour=10/minute={minute}",
                                "start": f"2000-09-22T10:{minute}:00Z",
                            }
                            for minute in ("00", "05", "10")
                        ],
                    },
                    "catalog": {"root": "catalog"},
                },
                "destination_dir": str(tmp_path / "snapshot"),
            }
        )
    )
    return path


@pytest.mark.parametrize("kind", ["snapshot", "patch"])
def test_normal_file_cli_generates_state_without_hotvect_config(tmp_path, generation_jar, kind):
    request = _request(tmp_path)
    if kind == "patch":
        patch = json.loads(request.read_text())
        patch["base_training_cutoff_time"] = "2000-09-22T10:00:00Z"
        request.write_text(json.dumps(patch))
    meta = tmp_path / "meta"
    assert (
        main(
            [
                "--config-path",
                str(tmp_path / "absent.json"),
                "algorithm",
                "generate-" + kind,
                "--algorithm-jar",
                str(generation_jar),
                "--algorithm-name",
                kind,
                "--request",
                str(request),
                "--metadata-path",
                str(meta),
            ]
        )
        == 0
    )
    assert (tmp_path / "snapshot/value.txt").read_text().startswith(kind + ":")
    assert json.loads((meta / "metadata.json").read_text())["state_generator"] == "fixture.Generators$" + kind.title()


@pytest.mark.parametrize("source", ['{"events":["a","b"]}', '["a","b"]', "a,b"])
def test_real_jvm_legacy_and_snapshot(tmp_path, generation_jar, source):
    legacy = _invoke(tmp_path, generation_jar, "generate-state", "legacy", source=source)
    assert legacy.returncode == 0, legacy.stdout + legacy.stderr
    assert (tmp_path / "legacy.bin").read_text() == "legacy:[[a, b]]"
    snapshot = _invoke(tmp_path, generation_jar, "generate-snapshot", "snapshot", request=_request(tmp_path))
    assert snapshot.returncode == 0, snapshot.stdout + snapshot.stderr
    assert (tmp_path / "snapshot" / "value.txt").read_text() == (
        "snapshot:2000-09-22T10:15:00Z events=2000-09-22T10:00:00Z..2000-09-22T10:15:00Z catalog=catalog"
    )


def test_real_jvm_snapshot_request_runs_legacy_generator(tmp_path, generation_jar):
    result = _invoke(tmp_path, generation_jar, "generate-snapshot", "legacy", request=_request(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    # A deprecated StateGenerator keeps its File contract: it receives the path as-is and may write a file there.
    assert (tmp_path / "snapshot").read_text() == (
        "legacy:[[catalog], [events/dt=2000-09-22/hour=10/minute=00, events/dt=2000-09-22/hour=10/minute=05, "
        "events/dt=2000-09-22/hour=10/minute=10]]"
    )


def test_normal_cli_resolves_legacy_factory_ancestry_from_bundled_worker(tmp_path, generation_jar):
    # TypeReference is supplied by the default worker classpath and absent from the algorithm JAR.
    assert (
        main(
            [
                "algorithm",
                "generate-snapshot",
                "--algorithm-jar",
                str(generation_jar),
                "--algorithm-name",
                "legacy",
                "--request",
                str(_request(tmp_path)),
                "--metadata-path",
                str(tmp_path / "meta"),
            ]
        )
        == 0
    )
    assert (tmp_path / "snapshot").read_text().startswith("legacy:")


def test_real_jvm_legacy_command_rejects_snapshot_factory(tmp_path, generation_jar):
    result = _invoke(tmp_path, generation_jar, "generate-state", "snapshot", source='{"events":["a"]}')
    assert result.returncode != 0
    assert "must implement" in result.stdout + result.stderr


def test_real_jvm_patch_uses_the_same_resolved_sources_and_directory(tmp_path, generation_jar):
    path = _request(tmp_path)
    request = json.loads(path.read_text())
    request["base_training_cutoff_time"] = "2000-09-22T10:00:00Z"
    path.write_text(json.dumps(request))
    result = _invoke(tmp_path, generation_jar, "generate-patch", "patch", request=path)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path / "snapshot" / "value.txt").read_text() == (
        "patch:2000-09-22T10:00:00Z..2000-09-22T10:15:00Z first=2000-09-22T10:00:00Z"
    )
    snapshot = _invoke(tmp_path, generation_jar, "generate-snapshot", "snapshot", request=path)
    assert snapshot.returncode != 0
    assert "Unknown generation request field: base_training_cutoff_time" in snapshot.stdout + snapshot.stderr


@pytest.mark.parametrize("base", [None, "2000-09-22T10:15:00Z", "2000-09-22T10:20:00Z"])
def test_real_jvm_patch_rejects_missing_or_invalid_base(tmp_path, generation_jar, base):
    path = _request(tmp_path)
    request = json.loads(path.read_text())
    if base is not None:
        request["base_training_cutoff_time"] = base
    path.write_text(json.dumps(request))
    result = _invoke(tmp_path, generation_jar, "generate-patch", "patch", request=path)
    assert result.returncode != 0
    assert not (tmp_path / "snapshot").exists()
