package com.hotvect.onlineutils.hotdeploy;

import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;
import com.hotvect.api.algodefinition.HyperparameterizedAlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import static org.junit.jupiter.api.Assertions.*;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmInstance;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.state.ReplayableFeatureStateFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algorithms.Algorithm;
import com.hotvect.api.algorithms.ReplayableFeatureState;
import com.hotvect.api.data.Request;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.data.ranking.OfflineRankingRequest;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.execution.InputSemantic;
import java.io.InputStream;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.time.Duration;
import java.time.ZoneOffset;
import java.time.format.DateTimeFormatter;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.stream.Stream;
import java.util.stream.StreamSupport;
import java.util.zip.ZipEntry;
import java.util.zip.ZipOutputStream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.MethodSource;

class ParameterStoreTest {
    private static final ObjectMapper JSON = new ObjectMapper();
    private static final Instant MIDNIGHT = Instant.parse("2000-09-22T00:00:00Z");
    private static final Instant QUARTER = MIDNIGHT.plusSeconds(900);
    private static final Instant HALF = MIDNIGHT.plusSeconds(1800);
    @TempDir Path root;

    static Stream<JsonNode> schedulerHistoryCases() throws Exception {
        try (var input = ParameterStoreTest.class.getResourceAsStream("/parameter-history-cases.json")) {
            return StreamSupport.stream(JSON.readTree(input).spliterator(), false);
        }
    }

    @ParameterizedTest
    @MethodSource("schedulerHistoryCases")
    void agreesWithPythonSchedulerOnReplayCoverage(JsonNode scenario) throws Exception {
        for (JsonNode artifact : scenario.required("artifacts")) {
            Instant base = artifact.get(2).isNull() ? null : MIDNIGHT.plusSeconds(artifact.get(2).asLong() * 60);
            write(artifact.get(0).asText(), base == null ? "snapshot" : "patch", base,
                    MIDNIGHT.plusSeconds(artifact.get(1).asLong() * 60), artifact.get(3).asInt(), "1", definition(6));
        }
        var store = ParameterStore.discover(root, definition(6));
        var firstSnapshot = StreamSupport.stream(scenario.required("artifacts").spliterator(), false)
                .filter(artifact -> artifact.get(2).isNull())
                .min(java.util.Comparator.comparingInt(artifact -> artifact.get(1).asInt()));
        JsonNode replay = scenario.required("replay");
        boolean complete = firstSnapshot.isPresent();
        if (complete) {
            try (var factory = factory()) {
                var loader = factory.<ValueState>parameterStateLoader(definition(6), ExecutionContext.batch(InputSemantic.OFFLINE));
                try (var loaded = loader.loadHistory(store.historyFrom(id(firstSnapshot.orElseThrow().get(0).asText(),
                        MIDNIGHT.plusSeconds(firstSnapshot.orElseThrow().get(1).asLong() * 60))),
                        Duration.ofMinutes(5), Duration.ofMinutes(5), true); var graph = loaded.graph()) {
                    for (long second = replay.get(0).asLong() * 60; second < replay.get(1).asLong() * 60; second++) {
                        try {
                            graph.algorithm().forRequest(request(MIDNIGHT.plusSeconds(second), null));
                        } catch (IllegalArgumentException missing) {
                            complete = false;
                            break;
                        }
                    }
                }
            }
        }
        assertEquals(replay.get(2).asBoolean(), complete, scenario.required("name").asText());
    }

    @Test
    void selectsExactTargetProduction() throws Exception {
        write("s-a", "snapshot", null, MIDNIGHT, 1, "10", definition(6));
        write("p-a", "patch", MIDNIGHT, QUARTER, 40, "2", definition(6));
        write("p-b", "patch", MIDNIGHT, QUARTER, 4, "2", definition(6));
        var store = ParameterStore.discover(root, definition(6));
        assertEquals(List.of(id("s-a", MIDNIGHT), id("p-b", QUARTER)), ids(store.resolve(id("p-b", QUARTER))));
        assertEquals(List.of(id("s-a", MIDNIGHT)), ids(store.resolve(id("s-a", MIDNIGHT))));
        assertEquals(List.of(id("s-a", MIDNIGHT), id("p-a", QUARTER)), ids(store.resolve(id("p-a", QUARTER))));
        assertEquals(List.of(id("p-b", QUARTER)), ids(store.updates(MIDNIGHT, QUARTER)));
        assertThrows(IllegalArgumentException.class, () -> store.updates(MIDNIGHT, HALF));
    }

    @Test
    void midnightSnapshotAndPatchAreAlternativePathsNotAnExtraUpdate() throws Exception {
        Instant before = MIDNIGHT.minusSeconds(900);
        write("before", "snapshot", null, before, 1, "8", definition(6));
        write("midnight-patch", "patch", before, MIDNIGHT, 2, "2", definition(6));
        write("midnight-snapshot", "snapshot", null, MIDNIGHT, 3, "10", definition(6));
        write("quarter-patch", "patch", MIDNIGHT, QUARTER, 4, "2", definition(6));
        var store = ParameterStore.discover(root, definition(6));
        assertEquals(List.of(id("midnight-snapshot", MIDNIGHT), id("quarter-patch", QUARTER)), ids(store.resolve(id("quarter-patch", QUARTER))));
        assertEquals(List.of(id("midnight-patch", MIDNIGHT), id("quarter-patch", QUARTER)), ids(store.updates(before, QUARTER)));
        assertEquals(List.of(id("quarter-patch", QUARTER)), ids(store.updates(MIDNIGHT, QUARTER)));
    }

    @Test
    void refusesGapsWrongBasesAndUnrequestedOlderStates() throws Exception {
        write("snapshot", "snapshot", null, MIDNIGHT, 1, "10", definition(6));
        write("orphan", "patch", QUARTER, HALF, 2, "3", definition(6));
        var store = ParameterStore.discover(root, definition(6));
        assertThrows(IllegalArgumentException.class, () -> store.updates(MIDNIGHT, HALF));
    }

    @Test
    void requestLookupUsesLoggedIdentityThenTimestampWithoutHidingCoverageFailures() throws Exception {
        write("snapshot", "snapshot", null, MIDNIGHT, 1, "10", definition(6));
        write("patch", "patch", MIDNIGHT, QUARTER, 2, "2", definition(6));
        var store = ParameterStore.discover(root, definition(6));
        try (var factory = factory()) {
            var loader = factory.<ValueState>parameterStateLoader(definition(6), ExecutionContext.batch(InputSemantic.OFFLINE));
            try (var loaded = loader.loadHistory(store.historyFrom(id("snapshot", MIDNIGHT)), Duration.ofMinutes(15), Duration.ofMinutes(15), true);
                 var graph = loaded.graph()) {
                var history = graph.algorithm();
                assertEquals(10, history.forRequest(request(HALF, id("snapshot", MIDNIGHT))).value());
                assertEquals(12, history.forRequest(request(HALF, id("missing", MIDNIGHT.minusSeconds(900)))).value());
                assertEquals(12, history.forRequest(request(HALF, null)).value());
                assertEquals(12, history.forRequest(request(MIDNIGHT, id("patch", QUARTER))).value());
                assertThrows(IllegalArgumentException.class, () -> history.forRequest(request(MIDNIGHT, null)));
                assertThrows(IllegalArgumentException.class,
                        () -> history.forRequest(request(HALF.plusSeconds(900), id("missing", MIDNIGHT.minusSeconds(900)))));
            }
        }
    }

    @Test
    void disconnectedNewerSnapshotDoesNotHideAnOlderCompleteChain() throws Exception {
        write("old", "snapshot", null, MIDNIGHT, 1, "10", definition(6));
        write("disconnected", "snapshot", null, MIDNIGHT.plusSeconds(300), 2, "99", definition(6));
        write("patch", "patch", MIDNIGHT, QUARTER, 3, "2", definition(6));
        var store = ParameterStore.discover(root, definition(6));
        assertEquals(List.of(id("old", MIDNIGHT), id("patch", QUARTER)), ids(store.resolve(id("patch", QUARTER))));
    }

    @Test
    void duplicateProductionsBuildOneStatePerTimeNotCombinationsOfChains() throws Exception {
        write("snapshot", "snapshot", null, MIDNIGHT, 1, "10", definition(6));
        for (int step = 1; step <= 40; step++) {
            Instant base = MIDNIGHT.plusSeconds((step - 1) * 900L);
            Instant target = MIDNIGHT.plusSeconds(step * 900L);
            write("patch-" + step + "-a", "patch", base, target, 2, "1", definition(6));
            write("patch-" + step + "-b", "patch", base, target, 3, "1", definition(6));
        }
        // Another compatible route to the same final state is not another history.
        write("long-patch", "patch", MIDNIGHT, MIDNIGHT.plusSeconds(40 * 900L), 4, "40", definition(6));
        var store = ParameterStore.discover(root, definition(6));
        var timeline = store.historyFrom(id("snapshot", MIDNIGHT));
        assertEquals(41, timeline.size());
        try (var factory = factory()) {
            var loader = factory.<ValueState>parameterStateLoader(definition(6), ExecutionContext.batch(InputSemantic.OFFLINE));
            try (var loaded = loader.loadHistory(timeline, Duration.ofMinutes(15), Duration.ZERO, true);
                 var graph = loaded.graph()) {
                var history = graph.algorithm();
                for (int step = 1; step <= 40; step++) {
                    ValueState a = history.forRequest(request(null, id("patch-" + step + "-a", MIDNIGHT.plusSeconds(step * 900L))));
                    assertSame(a, history.forRequest(request(null, id("patch-" + step + "-b", MIDNIGHT.plusSeconds(step * 900L)))));
                    assertEquals(10 + step, a.value());
                }
                assertSame(history.forRequest(request(null, id("patch-40-b", MIDNIGHT.plusSeconds(40 * 900L)))),
                        history.forRequest(request(null, id("long-patch", MIDNIGHT.plusSeconds(40 * 900L)))));
            }
        }
    }

    @Test
    void offlineHistoryLoadsOneStateAtRolloverAndAliasesEquivalentPatchIds() throws Exception {
        write("old", "snapshot", null, MIDNIGHT, 1, "10", definition(6));
        write("patch", "patch", MIDNIGHT, QUARTER, 2, "2", definition(6));
        write("rollover", "snapshot", null, QUARTER, 3, "12", definition(6));
        write("after", "patch", QUARTER, HALF, 4, "3", definition(6));
        var store = ParameterStore.discover(root, definition(6));
        assertEquals(List.of(id("old", MIDNIGHT), id("rollover", QUARTER), id("after", HALF)),
                store.historyFrom(id("old", MIDNIGHT)).stream().map(step -> step.artifact().parameterId()).toList());
        try (var factory = factory()) {
            var loader = factory.<ValueState>parameterStateLoader(definition(6), ExecutionContext.batch(InputSemantic.OFFLINE));
            try (var loaded = loader.loadHistory(store.historyFrom(id("old", MIDNIGHT)), Duration.ofMinutes(15), Duration.ZERO, true);
                 var graph = loaded.graph()) {
                var history = graph.algorithm();
                assertEquals(10, history.forRequest(request(null, id("old", MIDNIGHT))).value());
                assertEquals(12, history.forRequest(request(null, id("patch", QUARTER))).value());
                assertSame(history.forRequest(request(null, id("patch", QUARTER))),
                        history.forRequest(request(null, id("rollover", QUARTER))));
                assertEquals(15, history.forRequest(request(null, id("after", HALF))).value());
            }
        }
    }

    @Test
    void trustsAlgorithmIdentityAcrossRecordedDefinitions() throws Exception {
        write("snapshot", "snapshot", null, MIDNIGHT, 1, "10", definition(12));
        write("patch", "patch", MIDNIGHT, QUARTER, 2, "2", definition(6));
        var store = ParameterStore.discover(root, definition(6));
        assertEquals(List.of(id("snapshot", MIDNIGHT), id("patch", QUARTER)), ids(store.resolve(id("patch", QUARTER))));
    }

    @Test
    void missingScheduledMetadataFailsInsteadOfHidingTheArtifact() throws Exception {
        ObjectNode incomplete = metadata("incomplete", "snapshot", null, MIDNIGHT, 1, definition(12));
        incomplete.remove("inputs");
        writeMetadata(incomplete, "10");
        write("scheduled", "snapshot", null, MIDNIGHT, 1, "10", definition(6));
        assertThrows(IllegalArgumentException.class, () -> ParameterStore.discover(root, definition(6)));
    }

    @Test
    void validatesStrictTimeAndArtifactKindMetadata() throws Exception {
        write("p", "patch", QUARTER, QUARTER, 1, "1", definition(6));
        assertThrows(IllegalArgumentException.class, () -> ParameterStore.discover(root, definition(6)));
        ObjectNode metadata = metadata("p", "snapshot", null, MIDNIGHT, 1, definition(6));
        metadata.put("training_cutoff_time", "2000-09-22");
        assertThrows(java.time.format.DateTimeParseException.class, () -> ParameterStore.readMetadata(metadata));
        metadata.put("training_cutoff_time", "2000-09-22T02:00:00+02:00");
        assertEquals(MIDNIGHT, ParameterStore.readMetadata(metadata).trainingCutoffTime());
    }

    @Test
    void onlyPatchesDeclareABaseBeforeTheTarget() {
        for (Instant base : List.of(QUARTER, HALF)) {
            assertThrows(IllegalArgumentException.class, () -> ParameterStore.readMetadata(
                    metadata("p", "patch", base, QUARTER, 1, definition(6))));
        }
        assertThrows(IllegalArgumentException.class, () -> ParameterStore.readMetadata(
                metadata("p", "patch", null, QUARTER, 1, definition(6))));
        assertThrows(IllegalArgumentException.class, () -> ParameterStore.readMetadata(
                metadata("s", "snapshot", MIDNIGHT, QUARTER, 1, definition(6))));
    }

    @Test
    void appliesSamePatchToEquivalentBaseIdsAndRetainsHeldGraphs() throws Exception {
        write("s-a", "snapshot", null, MIDNIGHT, 1, "10", definition(6));
        write("s-b", "snapshot", null, MIDNIGHT, 2, "10", definition(6));
        write("patch", "patch", MIDNIGHT, QUARTER, 3, "2", definition(6));
        var store = ParameterStore.discover(root, definition(6));
        try (var factory = factory()) {
            var loader = factory.<ValueState>parameterStateLoader(definition(6), ExecutionContext.batch(InputSemantic.OFFLINE));
            try (var a = loader.snapshot(store.artifact(id("s-a", MIDNIGHT)));
                 var b = loader.snapshot(store.artifact(id("s-b", MIDNIGHT)));
                 var heldGraph = a.graph();
                 var nextA = loader.apply(a, store.artifact(id("patch", QUARTER)));
                 var nextB = loader.apply(b, store.artifact(id("patch", QUARTER)))) {
                ValueState original = a.state();
                a.close();
                assertThrows(IllegalStateException.class, a::state);
                assertThrows(IllegalStateException.class, a::graph);
                assertEquals(10, heldGraph.algorithm().forRequest(null).value());
                assertFalse(original.closed);
                assertEquals(12, nextA.state().value());
                assertEquals(12, nextB.state().value());
                heldGraph.close();
                assertTrue(original.closed);
                assertEquals(12, nextA.state().value());
            }
        }
    }

    @Test
    void buildsOneOfflineHistoryWithExactIdAndDelayedSimulationLookup() throws Exception {
        write("s-a", "snapshot", null, MIDNIGHT, 1, "10", definition(6));
        write("s-b", "snapshot", null, MIDNIGHT, 2, "10", definition(6));
        write("p-a", "patch", MIDNIGHT, QUARTER, 3, "2", definition(6));
        write("p-b", "patch", MIDNIGHT, QUARTER, 4, "2", definition(6));
        write("p-half", "patch", QUARTER, HALF, 5, "3", definition(6));
        var store = ParameterStore.discover(root, definition(6));
        var timeline = store.historyFrom(id("s-a", MIDNIGHT));
        assertEquals(List.of(id("s-a", MIDNIGHT), id("p-b", QUARTER), id("p-half", HALF)),
                timeline.stream().map(step -> step.artifact().parameterId()).toList());
        assertEquals(List.of(id("s-a", MIDNIGHT), id("s-b", MIDNIGHT)), timeline.getFirst().parameterIds());
        assertEquals(List.of(id("p-a", QUARTER), id("p-b", QUARTER)), timeline.get(1).parameterIds());

        try (var factory = factory()) {
            var loader = factory.<ValueState>parameterStateLoader(
                    definition(6), ExecutionContext.batch(InputSemantic.OFFLINE));
            var loaded = loader.loadHistory(timeline, Duration.ofMinutes(15), Duration.ofMinutes(15), true);
            var graph = loaded.graph();
            loaded.close();
            try (graph) {
                var history = graph.algorithm();
                assertEquals(10, history.forRequest(request(null, id("s-b", MIDNIGHT))).value());
                assertEquals(12, history.forRequest(request(null, id("p-a", QUARTER))).value());
                assertEquals(10, history.forRequest(request(QUARTER.plusSeconds(899), null)).value());
                assertEquals(12, history.forRequest(request(HALF, null)).value());
                assertEquals(15, history.forRequest(request(HALF.plusSeconds(900), null)).value());
                assertThrows(IllegalArgumentException.class,
                        () -> history.forRequest(request(null, id("missing", MIDNIGHT.minusSeconds(900)))));
                assertThrows(IllegalArgumentException.class,
                        () -> history.forRequest(request(HALF.plusSeconds(1800), null)));
            }
        }
    }

    @Test
    void corruptPatchLeavesPreviousReadable() throws Exception {
        write("s", "snapshot", null, MIDNIGHT, 1, "10", definition(6));
        write("bad", "patch", MIDNIGHT, QUARTER, 2, "broken", definition(6));
        var store = ParameterStore.discover(root, definition(6));
        try (var factory = factory()) {
            var loader = factory.<ValueState>parameterStateLoader(definition(6), ExecutionContext.batch(InputSemantic.OFFLINE));
            try (var state = loader.snapshot(store.artifact(id("s", MIDNIGHT)))) {
                assertThrows(NumberFormatException.class, () -> loader.apply(state, store.artifact(id("bad", QUARTER))));
                assertEquals(10, state.state().value());
            }
        }
    }

    @Test
    void suppliesSnapshotAndPatchMetadataAndAttachesItToEachResult() throws Exception {
        Path snapshot = write("snapshot", "snapshot", null, MIDNIGHT, 1, "10", definition(6));
        write("patch", "patch", MIDNIGHT, QUARTER, 2, "2", definition(6));
        write("next-patch", "patch", QUARTER, HALF, 3, "3", definition(6));
        var store = ParameterStore.discover(root, definition(6));
        var context = ExecutionContext.batch(InputSemantic.OFFLINE);
        try (var factory = factory();
             AlgorithmGraph<ReplayableFeatureState<ValueState>> direct = factory.loadGraph(
                     definition(6), snapshot.toFile(), AlgorithmDependencies.empty(), context)) {
            assertEquals(store.artifact(id("snapshot", MIDNIGHT)).metadata().parameter(), direct.algorithm().forRequest(null).metadata);
            assertSame(direct.root().algorithmParameterMetadata(), direct.algorithm().forRequest(null).metadata);
            var loader = factory.<ValueState>parameterStateLoader(definition(6), context);
            try (var base = loader.snapshot(store.artifact(id("snapshot", MIDNIGHT)));
                 var patched = loader.apply(base, store.artifact(id("patch", QUARTER)));
                 var next = loader.apply(patched, store.artifact(id("next-patch", HALF)));
                 var patchedGraph = patched.graph();
                 var nextGraph = next.graph()) {
                assertSame(base.metadata().parameter(), base.state().metadata);
                assertSame(base.state().metadata, patched.state().previousMetadata);
                assertSame(patched.state().metadata, next.state().previousMetadata);
                assertSame(patchedGraph.root().algorithmParameterMetadata(), patched.state().metadata);
                assertSame(nextGraph.root().algorithmParameterMetadata(), next.state().metadata);
                assertEquals(Optional.of(QUARTER), patched.state().metadata.trainingCutoffTime());
                assertEquals(Optional.of(HALF), next.state().metadata.trainingCutoffTime());
                assertEquals(10, base.state().value());
                assertEquals(12, patched.state().value());
                assertEquals(15, next.state().value());
            }
        }
    }

    static AlgorithmDefinition definition(int windowHours) {
        ObjectNode raw = JSON.createObjectNode().put("algorithm_name", "state").put("algorithm_version", "1")
                .put("algorithm_factory_classname", ValueFactory.class.getName());
        raw.putObject("algorithm_parameters").put("window_hours", windowHours);
        raw.putObject("parameter_updates").put("snapshot_interval", "P1D").put("patch_interval", "PT15M");
        return new AlgorithmDefinition(raw, new AlgorithmId("state", "1"), Map.of(), null, null, null, null,
                null, null, ValueFactory.class.getName(), Optional.empty(), Optional.empty(), Optional.empty(),
                Optional.empty(), Optional.of(raw.get("algorithm_parameters")));
    }

    @Test
    void inputProvenanceDoesNotFilterHistoryOrRecomputePartitions() throws Exception {
        AlgorithmDefinition scoped = new com.hotvect.utils.AlgorithmDefinitionReader().parse("""
                {"algorithm_name":"state", "algorithm_version":"1", "algorithm_factory_classname":"%s",
                 "source_data":{"events":{"window":"PT15M","lag":"PT0S","partition_duration":"PT15M",
                   "uri":{"test":"s3://bucket/Test/Events/","production":"s3://bucket/Prod/Events/"}}},
                 "parameter_updates":{"snapshot_interval":"P1D","patch_interval":"PT15M"}}
                """.formatted(ValueFactory.class.getName()));
        ObjectNode snapshot = metadata("test", "snapshot", null, MIDNIGHT, 1, scoped);
        snapshot.withObject("/inputs").putObject("events")
                .put("source_uri", "s3://bucket/Test/Events/").putArray("partitions").addObject().put("label", MIDNIGHT.minusSeconds(3600).toString());
        writeMetadata(snapshot, "10");
        ObjectNode patch = metadata("prod", "patch", MIDNIGHT, QUARTER, 2, scoped);
        patch.withObject("/inputs").putObject("events")
                .put("source_uri", "s3://bucket/Prod/Events/").putArray("partitions").addObject().put("label", MIDNIGHT.toString());
        writeMetadata(patch, "2");
        var store = ParameterStore.discover(root, scoped);
        assertEquals(List.of(id("test", MIDNIGHT), id("prod", QUARTER)), ids(store.resolve(id("prod", QUARTER))));
    }

    @Test
    void readsWindowedAndStaticTableProvenanceFromTheSameZip() throws Exception {
        AlgorithmDefinition definition = definition(6);
        ObjectNode snapshot = metadata("tables", "snapshot", null, QUARTER, 1, definition);
        URI offers = URI.create("table:catalog.shop.%60offer%20updates%60");
        URI brands = URI.create("table:catalog.shop.brands");
        ObjectNode window = snapshot.withObject("/inputs").putObject("offers");
        window.put("source", "offers").put("source_uri", offers.toString())
                .put("start", MIDNIGHT.toString()).put("end", QUARTER.toString());
        window.putArray("partitions").addObject().put("source", "offers")
                .put("label", MIDNIGHT.toString()).put("duration", "PT900S");
        ObjectNode staticInputs = snapshot.putObject("static_inputs").put("brands", brands.toString());
        writeMetadata(snapshot, "10");

        var store = ParameterStore.discover(root, definition);
        var artifact = store.resolve(id("tables", QUARTER)).getFirst();
        assertEquals(Map.of("offers", new InputProvenance(offers, List.of(MIDNIGHT)),
                        "brands", new InputProvenance(brands, List.of())),
                artifact.metadata().inputProvenance());

        staticInputs.put("offers", offers.toString());
        Path duplicate = writeMetadata(snapshot, "10");
        var failure = assertThrows(IllegalArgumentException.class, () -> ParameterStore.inspect(duplicate, definition));
        assertTrue(failure.getMessage().contains("both inputs and static_inputs: offers"));
    }

    private AlgorithmInstanceFactory factory() {
        return new AlgorithmInstanceFactory(getClass().getClassLoader(), new AlgorithmInstanceFactory.Options(
                InputSemantic.OFFLINE, true, false, Optional.of(root.resolve("local"))));
    }

    private static String id(String suffix, Instant cutoff) {
        return "training_cutoff_time_" + DateTimeFormatter.ofPattern("uuuuMMdd'T'HHmmss'Z'")
                .withZone(ZoneOffset.UTC).format(cutoff) + "-" + suffix;
    }

    private static List<String> ids(List<ParameterStore.Artifact> chain) {
        return chain.stream().map(ParameterStore.Artifact::parameterId).toList();
    }

    private static ObjectNode metadata(String id, String kind, Instant base, Instant target, int produced,
            AlgorithmDefinition definition) {
        ObjectNode node = JSON.createObjectNode().put("algorithm_name", "state").put("algorithm_version", "1")
                .put("parameter_id", id(id, target)).put("artifact_type", kind).put("training_cutoff_time", target.toString())
                .put("ran_at", MIDNIGHT.plusSeconds(produced).toString());
        if (base != null) node.put("base_training_cutoff_time", base.toString());
        else node.putNull("base_training_cutoff_time");
        node.set("algorithm_definition", definition.rawAlgorithmDefinition());
        node.putObject("inputs");
        return node;
    }

    private Path write(String id, String kind, Instant base, Instant target, int produced, String value,
            AlgorithmDefinition definition) throws Exception {
        return writeMetadata(metadata(id, kind, base, target, produced, definition), value);
    }

    private Path writeMetadata(ObjectNode metadata, String value) throws Exception {
        String id = metadata.required("parameter_id").textValue();
        String kind = metadata.required("artifact_type").textValue();
        Path file = root.resolve("state/1/" + id + "/" + id
                + (kind.equals("snapshot") ? "-snapshot.zip" : "-patch.zip"));
        Files.createDirectories(file.getParent());
        try (var output = new ZipOutputStream(Files.newOutputStream(file))) {
            output.putNextEntry(new ZipEntry("state/algorithm-parameters.json"));
            output.write(JSON.writeValueAsBytes(metadata));
            output.closeEntry();
            output.putNextEntry(new ZipEntry("state/value.txt"));
            output.write(value.getBytes(StandardCharsets.UTF_8));
            output.closeEntry();
        }
        return file;
    }

    private static Request<?> request(Instant occurredAt, String parameterId) {
        return OfflineRankingRequest.ofAvailableActions("row", "shared", List.of(),
                FeatureStoreResponseContainer.empty(), Map.of(), occurredAt,
                parameterId == null ? null : AlgorithmRuntimeId.leaf(new ParameterizedAlgorithmId(
                        new HyperparameterizedAlgorithmId(new AlgorithmId("state", "1"), null), parameterId)));
    }

    public static final class ValueState implements AutoCloseable {
        private final int value;
        private final AlgorithmParameterMetadata metadata;
        private final AlgorithmParameterMetadata previousMetadata;
        boolean closed;
        ValueState(int value, AlgorithmParameterMetadata metadata, AlgorithmParameterMetadata previousMetadata) {
            this.value = value;
            this.metadata = metadata;
            this.previousMetadata = previousMetadata;
        }

        int value() {
            if (closed) throw new IllegalStateException("Closed");
            return value;
        }
        @Override public void close() { closed = true; }
    }

    public static final class ValueFactory implements ReplayableFeatureStateFactory<ValueState> {
        @Override public ValueState create(AlgorithmParameterMetadata snapshotMetadata, ExecutionContext context,
                Optional<LocalStateStorage> storage, Map<String, InputStream> snapshotInputs,
                Optional<JsonNode> hyperparameters) {
            return new ValueState(read(snapshotInputs), snapshotMetadata, null);
        }
        @Override public ValueState createPatched(ValueState previous, AlgorithmParameterMetadata previousMetadata,
                AlgorithmParameterMetadata targetMetadata, ExecutionContext context,
                Optional<LocalStateStorage> storage, Map<String, InputStream> patchInputs,
                Optional<JsonNode> hyperparameters) {
            return new ValueState(previous.value() + read(patchInputs),
                    targetMetadata, previousMetadata);
        }
        private int read(Map<String, InputStream> inputs) {
            try { return Integer.parseInt(new String(inputs.get("value.txt").readAllBytes(), StandardCharsets.UTF_8)); }
            catch (java.io.IOException failure) { throw new java.io.UncheckedIOException(failure); }
        }
    }
}
