package com.hotvect.offlineutils.commandline;

import java.io.File;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.net.URL;
import java.net.URLClassLoader;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.junit.jupiter.params.provider.ValueSource;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.input.Partition;
import com.hotvect.api.algodefinition.input.Partitioned;
import com.hotvect.api.algodefinition.input.Unpartitioned;
import com.hotvect.api.algodefinition.state.SnapshotGenerationRequest;
import com.hotvect.api.algodefinition.state.PatchGenerationRequest;
import com.hotvect.api.algodefinition.state.PatchGenerator;
import com.hotvect.api.algodefinition.state.PatchGeneratorFactory;
import com.hotvect.api.algodefinition.state.SnapshotGenerator;
import com.hotvect.api.algodefinition.state.SnapshotGeneratorFactory;
import com.hotvect.api.algodefinition.state.StateGenerator;
import com.hotvect.api.algodefinition.state.StateGeneratorFactory;
import com.hotvect.utils.AlgorithmDefinitionReader;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

class GenerateStateTaskTest {

    @Test
    void generatesStateWithoutAnAlgorithmFactory(@TempDir Path tempDir) throws Exception {
        AlgorithmDefinition definition = new AlgorithmDefinitionReader().parse("""
                {"algorithm_name":"generated-state", "algorithm_version":"1",
                 "snapshot_generator_factory_classname":"%s"}
                """.formatted(GeneratorFactory.class.getName()));
        Options options = OfflineTaskTestOptions.direct();
        options.destinationFile = tempDir.resolve("state").toFile();
        Path request = tempDir.resolve("request.json");
        Files.writeString(request, """
                {"training_cutoff_time":"2000-09-22T00:00:00Z",
                 "sources":{}, "destination_dir":"%s"}
                """.formatted(options.destinationFile));
        options.generationRequest = StateGenerationDocument.read(request.toFile());
        try (var context = new OfflineTaskContext(
                new URLClassLoader(new URL[0], getClass().getClassLoader()),
                new SimpleMeterRegistry(), options, definition)) {
            Map<String, Object> metadata = new GenerateSnapshotTask(context).call();
            assertEquals(1, metadata.get("records"));
            assertEquals("GenerateSnapshotTask", metadata.get("task_type"));
            assertEquals(GeneratorFactory.class.getName(), metadata.get("state_generator"));
        }
        assertEquals("generated lookup table", Files.readString(options.destinationFile.toPath().resolve("state.txt")));
    }

    public static final class GeneratorFactory implements SnapshotGeneratorFactory {
        @Override
        public SnapshotGenerator getGenerator(AlgorithmDefinition definition, ClassLoader loader) {
            return request -> {
                try {
                    Files.writeString(request.destinationDir().resolve("state.txt"), "generated lookup table");
                } catch (IOException failure) {
                    throw new UncheckedIOException(failure);
                }
                return Map.of("records", 1);
            };
        }
    }

    @Test
    void rejectsFactoryWithoutGeneratorContract(@TempDir Path tempDir) {
        IllegalArgumentException failure = assertThrows(IllegalArgumentException.class,
                () -> GenerateStateTask.generate(new Object(), null, getClass().getClassLoader(), Map.of(), tempDir.toFile()));
        assertEquals("java.lang.Object must implement " + StateGeneratorFactory.class.getName()
                + " for generate-state", failure.getMessage());
    }

    @Test
    void snapshotRequestRunsLegacyGeneratorWithSourcesAndDestination(@TempDir Path tempDir) {
        SnapshotGenerationRequest request = request(tempDir);
        assertEquals(Map.of("sources", Map.of(
                                "events", List.of(tempDir.resolve("events/dt=2000-09-21").toFile(),
                                        tempDir.resolve("events/dt=2000-09-22").toFile()),
                                "catalog", List.of(tempDir.resolve("catalog").toFile())),
                        "destination", request.destinationDir().toFile()),
                GenerateSnapshotTask.generate(new LegacyClassFactory(), null, getClass().getClassLoader(), request));
        IllegalArgumentException failure = assertThrows(IllegalArgumentException.class,
                () -> GenerateSnapshotTask.generate(new Object(), null, getClass().getClassLoader(), request));
        assertEquals("java.lang.Object must implement " + SnapshotGeneratorFactory.class.getName()
                + " or " + StateGeneratorFactory.class.getName(), failure.getMessage());
    }

    @Test
    void legacyCommandRejectsSnapshotGenerator(@TempDir Path tempDir) {
        assertThrows(IllegalArgumentException.class, () -> GenerateStateTask.generate(
                new GeneratorFactory(), null, getClass().getClassLoader(), Map.of(), tempDir.toFile()));
    }

    private static SnapshotGenerationRequest request(Path tempDir) {
        Path events = tempDir.resolve("events");
        return new SnapshotGenerationRequest(Instant.parse("2000-09-23T00:00:00Z"),
                Map.of("events", new Partitioned(events, Duration.ofDays(1), List.of(
                                new Partition(events.resolve("dt=2000-09-21"), Instant.parse("2000-09-21T00:00:00Z")),
                                new Partition(events.resolve("dt=2000-09-22"), Instant.parse("2000-09-22T00:00:00Z")))),
                        "catalog", new Unpartitioned(tempDir.resolve("catalog"))),
                tempDir.resolve("state"));
    }

    @ParameterizedTest
    @CsvSource({"number_of_days,false", "lag_days,false", "number_of_days,true", "lag_days,true"})
    void snapshotTaskRejectsLegacySourceFields(String legacyField, boolean mixed, @TempDir Path tempDir) throws Exception {
        AlgorithmDefinition daily = new AlgorithmDefinitionReader().parse("""
                {"algorithm_name":"daily-state", "algorithm_version":"1", "snapshot_generator_factory_classname":"%s",
                 "source_data":{"catalog":{"data_prefix":"catalog"},
                                "events":{"data_prefix":"events", "%s":2%s}}}
                """.formatted(GeneratorFactory.class.getName(), legacyField,
                mixed ? ", \"window\":\"P2D\", \"lag\":\"PT0S\", \"partition_duration\":\"P1D\"" : ""));
        Options options = OfflineTaskTestOptions.direct();
        options.generationRequest = request(tempDir);
        try (var context = new OfflineTaskContext(
                new URLClassLoader(new URL[0], getClass().getClassLoader()),
                new SimpleMeterRegistry(), options, daily)) {
            IllegalArgumentException failure = assertThrows(IllegalArgumentException.class,
                    () -> new GenerateSnapshotTask(context).perform());
            assertTrue(failure.getMessage().contains("source_data events"), failure.getMessage());
            assertTrue(failure.getMessage().contains("legacy number_of_days/lag_days"), failure.getMessage());
        }
        assertFalse(Files.exists(options.generationRequest.destinationDir()));
    }

    @Test
    void standaloneSnapshotAcceptsWindowedAndStaticSources(@TempDir Path tempDir) throws Exception {
        AlgorithmDefinition definition = new AlgorithmDefinitionReader().parse("""
                {"algorithm_name":"window-state", "algorithm_version":"1", "snapshot_generator_factory_classname":"%s",
                 "source_data":{"catalog":{"uri":"s3://bucket/catalog/"},
                                "events":{"uri":"s3://bucket/events/", "window":"P2D", "lag":"PT0S",
                                          "partition_duration":"P1D"}}}
                """.formatted(GeneratorFactory.class.getName()));
        Options options = OfflineTaskTestOptions.direct();
        options.generationRequest = request(tempDir);
        try (var context = new OfflineTaskContext(
                new URLClassLoader(new URL[0], getClass().getClassLoader()),
                new SimpleMeterRegistry(), options, definition)) {
            assertEquals(Map.of("records", 1), new GenerateSnapshotTask(context).perform());
        }
        assertEquals("generated lookup table", Files.readString(tempDir.resolve("state/state.txt")));
    }

    @ParameterizedTest
    @ValueSource(strings = {"number_of_days", "lag_days"})
    void patchTaskRejectsLegacySourceFields(String legacyField, @TempDir Path tempDir) throws Exception {
        AlgorithmDefinition definition = new AlgorithmDefinitionReader().parse("""
                {"algorithm_name":"patch-state", "algorithm_version":"1", "snapshot_generator_factory_classname":"%s",
                 "patch_generator_factory_classname":"%s",
                 "source_data":{"events":{"data_prefix":"events", "read_by":"patch", "lag":"PT0S",
                                          "partition_duration":"P1D", "%s":2}}}
                """.formatted(GeneratorFactory.class.getName(), PatchFactory.class.getName(), legacyField));
        Options options = OfflineTaskTestOptions.direct();
        var snapshot = request(tempDir);
        options.patchGenerationRequest = new PatchGenerationRequest(
                snapshot.trainingCutoffTime().minus(Duration.ofDays(2)), snapshot.trainingCutoffTime(),
                Map.of("events", snapshot.sources().get("events")), snapshot.destinationDir());
        try (var context = new OfflineTaskContext(
                new URLClassLoader(new URL[0], getClass().getClassLoader()),
                new SimpleMeterRegistry(), options, definition)) {
            IllegalArgumentException failure = assertThrows(IllegalArgumentException.class,
                    () -> new GeneratePatchTask(context).perform());
            assertTrue(failure.getMessage().contains("source_data events"), failure.getMessage());
            assertTrue(failure.getMessage().contains("legacy number_of_days/lag_days"), failure.getMessage());
        }
        assertFalse(Files.exists(snapshot.destinationDir()));
    }

    @Test
    void patchTaskAcceptsPatchOnlySourceWithoutWindow(@TempDir Path tempDir) throws Exception {
        AlgorithmDefinition definition = new AlgorithmDefinitionReader().parse("""
                {"algorithm_name":"patch-state", "algorithm_version":"1", "snapshot_generator_factory_classname":"%s",
                 "patch_generator_factory_classname":"%s",
                 "source_data":{"events":{"uri":"s3://bucket/events/", "read_by":"patch", "lag":"PT0S",
                                          "partition_duration":"P1D"}}}
                """.formatted(GeneratorFactory.class.getName(), PatchFactory.class.getName()));
        Options options = OfflineTaskTestOptions.direct();
        var snapshot = request(tempDir);
        options.patchGenerationRequest = new PatchGenerationRequest(
                snapshot.trainingCutoffTime().minus(Duration.ofDays(2)), snapshot.trainingCutoffTime(),
                Map.of("events", snapshot.sources().get("events")), snapshot.destinationDir());
        options.destinationFile = snapshot.destinationDir().toFile();
        try (var context = new OfflineTaskContext(
                new URLClassLoader(new URL[0], getClass().getClassLoader()),
                new SimpleMeterRegistry(), options, definition)) {
            Map<String, Object> metadata = new GeneratePatchTask(context).call();
            assertEquals(snapshot.trainingCutoffTime(), metadata.get("cutoff"));
            assertEquals("GeneratePatchTask", metadata.get("task_type"));
            assertEquals(PatchFactory.class.getName(), metadata.get("state_generator"));
        }
        assertTrue(Files.isDirectory(snapshot.destinationDir()));
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void typedGeneratorsRejectS3UriSourceField(boolean alsoDeclaresUri, @TempDir Path tempDir) throws Exception {
        var definition = new AlgorithmDefinitionReader().parse("""
                {"algorithm_name":"state", "algorithm_version":"1", "snapshot_generator_factory_classname":"%s",
                 "patch_generator_factory_classname":"%s", "source_data":{"events":{"s3_uri":"s3://bucket/events/"%s}}}
                """.formatted(GeneratorFactory.class.getName(), PatchFactory.class.getName(),
                alsoDeclaresUri ? ", \"uri\":\"s3://bucket/other/\"" : ""));
        var loader = getClass().getClassLoader();
        var snapshot = request(tempDir);
        var patch = new PatchGenerationRequest(snapshot.trainingCutoffTime().minus(Duration.ofDays(2)),
                snapshot.trainingCutoffTime(), snapshot.sources(), snapshot.destinationDir());
        String message = "source_data.events.s3_uri is unsupported in Hotvect v12; use uri";
        assertEquals(message, assertThrows(IllegalArgumentException.class,
                () -> GenerateSnapshotTask.generate(new GeneratorFactory(), definition, loader, snapshot)).getMessage());
        assertEquals(message, assertThrows(IllegalArgumentException.class,
                () -> GeneratePatchTask.generate(new PatchFactory(), definition, loader, patch)).getMessage());
        assertFalse(Files.exists(snapshot.destinationDir()));
    }

    public static final class PatchFactory implements PatchGeneratorFactory {
        @Override
        public PatchGenerator getGenerator(AlgorithmDefinition definition, ClassLoader loader) {
            return request -> Map.of("cutoff", request.trainingCutoffTime());
        }
    }

    @SuppressWarnings("deprecation")
    @Test
    void snapshotDestinationIsCreatedAsADirectoryAndMustNotBeAFile(@TempDir Path tempDir) throws Exception {
        SnapshotGenerationRequest request = request(tempDir);
        AlgorithmDefinition definition = new AlgorithmDefinitionReader().parse("""
                {"algorithm_name":"snapshot", "algorithm_version":"1", "snapshot_generator_factory_classname":"%s"}
                """.formatted(GeneratorFactory.class.getName()));
        GenerateSnapshotTask.generate(new GeneratorFactory(), definition, getClass().getClassLoader(), request);
        assertTrue(Files.isDirectory(request.destinationDir()));

        Path occupied = tempDir.resolve("occupied");
        Files.writeString(occupied, "not a directory");
        SnapshotGenerationRequest onFile = new SnapshotGenerationRequest(request.trainingCutoffTime(),
                request.sources(), occupied);
        assertThrows(java.io.UncheckedIOException.class, () -> GenerateSnapshotTask.generate(
                new GeneratorFactory(), definition, getClass().getClassLoader(), onFile));
    }

    public static final class LegacyClassFactory implements StateGeneratorFactory {
        @Override
        public StateGenerator getGenerator(AlgorithmDefinition definition, ClassLoader loader) {
            return new LegacyGenerator();
        }
    }

    @SuppressWarnings("deprecation")
    static final class LegacyGenerator implements StateGenerator {
        @Override
        public Map<String, Object> apply(Map<String, List<File>> sourceFiles, File destFile) {
            return Map.of("sources", sourceFiles, "destination", destFile);
        }
    }

    @SuppressWarnings("deprecation")
    public static final class LegacyLambdaFactory implements StateGeneratorFactory {
        @Override
        public StateGenerator getGenerator(AlgorithmDefinition definition, ClassLoader loader) {
            return (sourceFiles, destFile) -> Map.of("sources", sourceFiles, "destination", destFile);
        }
    }

    @Test
    void addsTaskMetadataWhenGeneratorReturnsNull() {
        Map<String, Object> metadata = GenerationTask.withTaskMetadata(
                null,
                "example.StateGenerator",
                options(),
                GenerateStateTask.class.getSimpleName());

        assertEquals("GenerateStateTask", metadata.get("task_type"));
        assertEquals("example.StateGenerator", metadata.get("state_generator"));
        assertEquals("state.json", metadata.get("destination_file"));
    }

    @Test
    void copiesImmutableGeneratorMetadataBeforeAddingTaskFields() {
        Map<String, Object> generatorMetadata = Map.of("records", 3, "task_type", "generator");

        Map<String, Object> metadata = GenerationTask.withTaskMetadata(
                generatorMetadata,
                "example.StateGenerator",
                options(),
                GenerateStateTask.class.getSimpleName());

        assertEquals(3, metadata.get("records"));
        assertEquals("GenerateStateTask", metadata.get("task_type"));
        assertEquals("generator", generatorMetadata.get("task_type"));
    }

    private static Options options() {
        Options options = new Options();
        options.destinationFile = new File("state.json");
        options.metadataLocation = new File("metadata");
        options.sourceFiles = Map.of("state", List.of(new File("source.jsonl")));
        return options;
    }
}
