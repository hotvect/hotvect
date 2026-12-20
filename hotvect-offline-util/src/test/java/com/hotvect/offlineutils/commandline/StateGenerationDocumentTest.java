package com.hotvect.offlineutils.commandline;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.input.Partition;
import com.hotvect.api.algodefinition.input.Partitioned;
import com.hotvect.api.algodefinition.input.SourceLocation;
import com.hotvect.api.algodefinition.input.Unpartitioned;
import com.hotvect.api.algodefinition.state.SnapshotGenerationRequest;
import com.hotvect.api.algodefinition.state.SnapshotGenerator;
import com.hotvect.api.algodefinition.state.SnapshotGeneratorFactory;
import com.hotvect.utils.AlgorithmDefinitionReader;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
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
import static org.junit.jupiter.api.Assertions.*;

class StateGenerationDocumentTest {
    private static final ObjectMapper JSON = new ObjectMapper();
    @TempDir Path root;

    @Test
    void generatesCompleteSnapshotFromItsRequest() throws Exception {
        var definition = new AlgorithmDefinitionReader().parse("""
                {"algorithm_name":"counter", "algorithm_version":"1",
                 "algorithm_factory_classname":"%s", "snapshot_generator_factory_classname":"%s", "source_data":{}}
                """.formatted("unused.Factory", GeneratorFactory.class.getName()));
        Path document = root.resolve("request.json");
        Files.writeString(document, """
                {"training_cutoff_time":"2000-09-22T00:30:00Z",
                 "sources":{}, "destination_dir":"%s"}
                """.formatted(root.resolve("output")));
        Options options = OfflineTaskTestOptions.direct();
        options.generationRequest = StateGenerationDocument.read(document.toFile());
        options.destinationFile = options.generationRequest.destinationDir().toFile();
        try (var context = new OfflineTaskContext(new URLClassLoader(new URL[0], getClass().getClassLoader()),
                new SimpleMeterRegistry(), options, definition)) {
            assertEquals(Map.of("target", Instant.parse("2000-09-22T00:30:00Z")),
                    new GenerateSnapshotTask(context).perform());
        }
    }

    @Test
    void rejectsIncompleteRequestsAndDateOnlyBoundaries() throws Exception {
        Path file = root.resolve("invalid.json");
        var json = JSON.createObjectNode().put("training_cutoff_time", "2000-09-22T00:15:00Z")
                .put("destination_dir", root.resolve("out").toString());
        json.putObject("sources");
        json.put("parameter_path", root.toString());
        JSON.writeValue(file.toFile(), json);
        assertThrows(IllegalArgumentException.class, () -> StateGenerationDocument.read(file.toFile()));
        json.remove("parameter_path");
        json.put("training_cutoff_time", "2000-09-22");
        JSON.writeValue(file.toFile(), json);
        assertThrows(java.time.format.DateTimeParseException.class, () -> StateGenerationDocument.read(file.toFile()));
        json.put("training_cutoff_time", "2000-09-22T00:00:00Z").put("unexpected", true);
        JSON.writeValue(file.toFile(), json);
        assertThrows(IllegalArgumentException.class, () -> StateGenerationDocument.read(file.toFile()));
    }

    @Test
    void readsPartitionedAndUnpartitionedSources() throws Exception {
        Path document = root.resolve("request.json");
        Files.writeString(document, """
                {"training_cutoff_time":"2000-09-22T10:15:00Z",
                 "sources":{
                   "events":{"root":"/data/events", "partition_duration":"PT5M",
                             "partitions":[
                               {"path":"/data/events/dt=2000-09-22/hour=10/minute=00", "start":"2000-09-22T10:00:00Z"},
                               {"path":"/data/events/dt=2000-09-22/hour=10/minute=05", "start":"2000-09-22T10:05:00+00:00"}]},
                   "daily":{"root":"/data/daily", "partition_duration":"P1D",
                            "partitions":[{"path":"/data/daily/dt=2000-09-21", "start":"2000-09-21T00:00:00Z"}]},
                   "catalog":{"root":"/data/catalog"}},
                 "destination_dir":"/out"}
                """);
        SnapshotGenerationRequest request = StateGenerationDocument.read(document.toFile());
        Partitioned events = new Partitioned(Path.of("/data/events"), Duration.ofMinutes(5), List.of(
                new Partition(Path.of("/data/events/dt=2000-09-22/hour=10/minute=00"),
                        Instant.parse("2000-09-22T10:00:00Z")),
                new Partition(Path.of("/data/events/dt=2000-09-22/hour=10/minute=05"),
                        Instant.parse("2000-09-22T10:05:00Z"))));
        assertEquals(new SnapshotGenerationRequest(Instant.parse("2000-09-22T10:15:00Z"), Map.of(
                "events", events,
                "daily", new Partitioned(Path.of("/data/daily"), Duration.ofDays(1), List.of(
                        new Partition(Path.of("/data/daily/dt=2000-09-21"), Instant.parse("2000-09-21T00:00:00Z")))),
                "catalog", new Unpartitioned(Path.of("/data/catalog"))), Path.of("/out")), request);
        assertEquals(Instant.parse("2000-09-22T10:10:00Z"), events.endOf(events.partitions().getLast()));
    }

    @Test
    void readsFileMountsAlongsideTableIntervals() throws Exception {
        Path file = root.resolve("patch.json");
        Files.writeString(file, """
                {"base_training_cutoff_time":"2000-09-22T10:00:00Z","training_cutoff_time":"2000-09-22T10:15:00Z",
                 "sources":{
                   "offers":{"table":"catalog.`two words`.offers",
                             "partition_duration":"PT15M","partitions":[{"start":"2000-09-22T10:00:00Z"}]},
                   "catalog":{"table":"catalog.default.styles"},
                   "events":{"root":"/data/a b","partition_duration":"PT5M",
                             "partitions":[{"path":"/mounts/receipt[1]","start":"2000-09-22T10:05:00Z"}]},
                   "static":{"root":"/data/static"}}, "destination_dir":"/out"}
                """);
        var request = StateGenerationDocument.readPatch(file.toFile());
        var offers = assertInstanceOf(Partitioned.class, request.sources().get("offers"));
        assertEquals(new SourceLocation.Table("catalog.`two words`.offers"), offers.location());
        assertEquals(List.of(new Partition(Instant.parse("2000-09-22T10:00:00Z"))), offers.partitions());
        assertEquals(request.trainingCutoffTime(), offers.endOf(offers.partitions().getFirst()));
        assertThrows(IllegalStateException.class, offers::root);
        assertThrows(IllegalStateException.class, offers.partitions().getFirst()::path);
        assertEquals(new Unpartitioned(new SourceLocation.Table("catalog.default.styles")), request.sources().get("catalog"));
        assertEquals(Path.of("/data/a b"), request.sources().get("events").root());
        var events = assertInstanceOf(Partitioned.class, request.sources().get("events"));
        assertEquals(Path.of("/mounts/receipt[1]"), events.partitions().getFirst().path());
        assertEquals(Path.of("/data/static"), request.sources().get("static").root());
    }

    @Test
    void fileCliRejectsTableRequestsBeforeOpeningTheAlgorithmJar() throws Exception {
        for (String operation : List.of("generate-snapshot", "generate-patch")) {
            var body = JSON.createObjectNode().put("training_cutoff_time", "2000-09-22T10:15:00Z")
                    .put("destination_dir", root.resolve("out").toString());
            body.putObject("sources").putObject("offers").put("table", "catalog.offers");
            if (operation.equals("generate-patch")) body.put("base_training_cutoff_time", "2000-09-22T10:00:00Z");
            Path request = root.resolve("request.json");
            JSON.writeValue(request.toFile(), body);
            var cli = new picocli.CommandLine(new Main.RootCommand());
            var error = new java.util.concurrent.atomic.AtomicReference<Exception>();
            cli.setExecutionExceptionHandler((failure, command, parseResult) -> {
                error.set(failure);
                return 1;
            });
            int status = cli.execute(operation, "--algorithm-jar", root.resolve("absent.jar").toString(),
                    "--algorithm-definition", "unused", "--request", request.toString(),
                    "--metadata-path", root.resolve("metadata").toString());
            assertEquals(1, status);
            assertInstanceOf(IllegalArgumentException.class, error.get());
            assertTrue(error.get().getMessage().contains("The file runner requires mounted files; source offers is a table"));
            assertFalse(Files.exists(root.resolve("metadata")));
            assertFalse(Files.exists(root.resolve("out")));
        }
    }

    @Test
    void rejectsMixedWireShapes() throws Exception {
        Path file = root.resolve("source.json");
        var document = JSON.createObjectNode().put("training_cutoff_time", "2000-09-22T10:15:00Z")
                .put("destination_dir", "/out");
        var spec = document.putObject("sources").putObject("s");
        spec.put("table", "offers").put("root", "/data");
        JSON.writeValue(file.toFile(), document);
        assertThrows(IllegalArgumentException.class, () -> StateGenerationDocument.read(file.toFile()));
        spec.remove("root");
        spec.put("partition_duration", "PT15M");
        var part = spec.putArray("partitions").addObject().put("start", "2000-09-22T10:00:00Z").put("path", "/fake");
        JSON.writeValue(file.toFile(), document);
        assertThrows(IllegalArgumentException.class, () -> StateGenerationDocument.read(file.toFile()));
        spec.remove("table");
        spec.put("root", "/data");
        part.remove("path");
        JSON.writeValue(file.toFile(), document);
        assertThrows(IllegalArgumentException.class, () -> StateGenerationDocument.read(file.toFile()));
    }

    @Test
    void fileOnlyLegacyGeneratorsFailBeforeProcessingTableSources() throws Exception {
        Instant start = Instant.parse("2000-09-22T10:00:00Z");
        SourceLocation.Table table = new SourceLocation.Table("catalog.offers");
        for (var source : List.of(new Partitioned(table, Duration.ofMinutes(15), List.of(new Partition(start))),
                new Unpartitioned(table))) {
            var request = new SnapshotGenerationRequest(start, Map.of("offers", source), root.resolve("output"));
            var failure = assertThrows(IllegalArgumentException.class, () -> GenerateSnapshotTask.generate(
                    new GenerateStateTaskTest.LegacyClassFactory(), null, getClass().getClassLoader(), request));
            assertTrue(failure.getMessage().contains("source offers is a table: catalog.offers"));
            assertFalse(Files.exists(request.destinationDir()));
        }
        assertThrows(IllegalArgumentException.class, () -> new Partitioned(table, Duration.ofMinutes(15),
                List.of(new Partition(root, start))));
        assertThrows(IllegalArgumentException.class, () -> new Partitioned(root, Duration.ofMinutes(15),
                List.of(new Partition(start))));
    }

    @Test
    void rejectsInconsistentSourceShapes() throws Exception {
        String partition = "{\"path\":\"/e/a\", \"start\":\"2000-09-22T10:00:00Z\"}";
        for (String source : List.of(
                "{\"root\":\"/c\", \"partitions\":[]}",
                "{\"root\":\"/e\", \"partition_duration\":\"PT5M\"}",
                "{\"root\":\"/e\", \"partition_duration\":\"PT5M\", \"partitions\":[]}",
                "{\"partition_duration\":\"PT5M\", \"partitions\":[" + partition + "]}",
                "{\"root\":\"/e\", \"partition_duration\":\"PT0S\", \"partitions\":[" + partition + "]}",
                "{\"root\":\"/e\", \"partition_duration\":\"PT5M\", \"partitions\":["
                        + partition + ", " + partition + "]}",
                "{\"root\":\"/e\", \"partition_duration\":\"PT5M\", \"partitions\":["
                        + "{\"path\":\"/e/a\", \"start\":\"2000-09-22T10:00:00Z\", \"end\":\"x\"}]}",
                "{\"root\":\"/c\", \"extra\":true}",
                "[\"/c\"]")) {
            Path file = root.resolve("invalid-source.json");
            Files.writeString(file, "{\"training_cutoff_time\":\"2000-09-22T10:15:00Z\", \"sources\":{\"s\":" + source
                    + "}, \"destination_dir\":\"/out\"}");
            assertThrows(IllegalArgumentException.class, () -> StateGenerationDocument.read(file.toFile()), source);
        }
    }

    public static class GeneratorFactory implements SnapshotGeneratorFactory {
        @Override public SnapshotGenerator getGenerator(AlgorithmDefinition definition, ClassLoader loader) {
            return request -> Map.of("target", request.trainingCutoffTime());
        }
    }
}
