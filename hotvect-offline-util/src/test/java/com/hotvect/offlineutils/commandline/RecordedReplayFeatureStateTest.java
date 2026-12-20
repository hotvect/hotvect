package com.hotvect.offlineutils.commandline;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.execution.InputSemantic;
import com.hotvect.api.execution.WorkloadMode;
import com.hotvect.onlineutils.experimentmanagement.ExperimentManagementStateSource;
import com.hotvect.onlineutils.experimentmanagement.algodownload.ArtifactUriAlgorithmDownloadClient;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmMetadata;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmWithRevisions;
import com.hotvect.onlineutils.experimentmanagement.models.ParameterRevision;
import com.hotvect.onlineutils.experimentmanagement.models.Slot;
import com.hotvect.onlineutils.experimentmanagement.models.Variant;
import com.hotvect.onlineutils.hotdeploy.ReplayStateHistoryFixture;
import com.hotvect.onlineutils.serving.EmsPredictionRuntime;
import com.hotvect.onlineutils.serving.AlgorithmSelection;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Set;
import java.util.zip.ZipEntry;
import java.util.zip.ZipOutputStream;
import java.util.jar.JarEntry;
import java.util.jar.JarOutputStream;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNotEquals;
import static org.junit.jupiter.api.Assertions.assertSame;

class RecordedReplayFeatureStateTest {
    @TempDir
    Path temporary;
    private final List<ParameterRevision> revisions = new ArrayList<>();

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void recordedGraphReplacesDecoderIdentityWithoutChangingRequestTime(boolean ordered) throws Exception {
        ReplayStateHistoryFixture.OBSERVED.clear();
        String name = "replay-history";
        String rootSlot = "search";
        Path jar = temporary.resolve("algorithm.jar");
        String definition = new ObjectMapper().writeValueAsString(Map.of(
                "algorithm_name", name, "algorithm_version", "1",
                "algorithm_factory_classname", ReplayStateHistoryFixture.Factory.class.getName(),
                "decoder_factory_classname", ReplayStateHistoryFixture.Decoder.class.getName()));
        try (JarOutputStream output = new JarOutputStream(Files.newOutputStream(jar))) {
            output.putNextEntry(new JarEntry(name + "-algorithm-definition.json"));
            output.write(definition.getBytes(StandardCharsets.UTF_8));
            output.closeEntry();
        }
        var algorithm = new AlgorithmMetadata(name, "1", null, jar.toUri().toString(), null);
        var slot = new Slot("salt", 1, new Variant(1, algorithm, Instant.EPOCH, false, true, 100), List.of(), List.of());
        ExperimentManagementStateSource stateSource = new ExperimentManagementStateSource() {
            public AlgorithmWithRevisions getAlgorithm(com.hotvect.api.algodefinition.AlgorithmId id) {
                throw new IllegalArgumentException("Unexpected shared algorithm " + id);
            }

            public Slot getDefaultVariantAndActiveExperiments(String requestedSlot) {
                assertEquals(rootSlot, requestedSlot);
                return slot;
            }

            public void close() { }
        };
        try (EmsPredictionRuntime runtime = EmsPredictionRuntime.builder().rootSlot(rootSlot)
                .stateSource(stateSource).downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .scratchDirectory(temporary.resolve("runtime"))
                .algorithmParentClassLoader(getClass().getClassLoader())
                .executionContext(ExecutionContext.of(WorkloadMode.BATCH, InputSemantic.OFFLINE)).build()) {
            var mapper = new ObjectMapper();
            var selection = runtime.preparedCompositions().getFirst().selection();
            Path input = temporary.resolve("requests.jsonl");
            Files.writeString(input, String.join("\n", List.of(
                    mapper.writeValueAsString(Map.of("__serving_selection", selection, "id", "timed",
                            "request_time", "1970-01-01T00:00:17Z")),
                    mapper.writeValueAsString(Map.of("__serving_selection", selection, "id", "seven",
                            "request_time", "1970-01-01T00:00:07Z", "parameter_id", "training_cutoff_time_19700101T000009Z-nine")),
                    mapper.writeValueAsString(Map.of("__serving_selection", selection, "id", "nine",
                            "request_time", "1970-01-01T00:00:09Z", "parameter_id", "training_cutoff_time_19700101T000007Z-seven"))
            )) + "\n");
            Options options = new Options();
            options.sourceFiles = Map.of("default", List.of(input.toFile()));
            options.destinationFile = temporary.resolve("predictions").toFile();
            options.ordered = ordered;
            options.unordered = !ordered;
            options.maxThreads = 2;
            options.batchSize = 1;
            try (OfflineTaskContext context = OfflineTaskContext.forEmsPrediction(new SimpleMeterRegistry(), options,
                    runtime.rootDefinitions().getFirst(), List.of(runtime), runtime, null,
                    List.of("test://snapshot"), rootSlot, null, true, "", java.util.List.of(), null, false)) {
                var result = new PredictTask<>(context).perform();
                assertEquals(3L, ((Map<?, ?>) result.get("serving_selection_replay")).get("retained_example_count"));
            }
        }
        assertEquals(Map.of("timed", 17, "seven", 7, "nine", 9), ReplayStateHistoryFixture.OBSERVED);
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void replaysRecordedSnapshotAndPatchAfterNewerStateArrives(boolean ordered) throws Exception {
        ReplayStateHistoryFixture.OBSERVED.clear();
        var mapper = new ObjectMapper();
        String stateDefinition = """
                {"algorithm_name":"state","algorithm_version":"1","algorithm_factory_classname":"%s",
                 "parameter_updates":{"snapshot_interval":"PT30M","patch_interval":"PT15M"},
                 "source_data":{"events":{"window":"PT15M","lag":"PT0S","partition_duration":"PT15M",
                   "uri":"s3://bucket/events/"}}}
                """.formatted(ReplayStateHistoryFixture.StateFactory.class.getName());
        Path jar = writeHistoryJar(stateDefinition);
        Path snapshot = writeState("snapshot", 0, 10, stateDefinition);
        AlgorithmSelection snapshotSelection;
        try (var runtime = historyRuntime(jar, snapshot, "before")) {
            snapshotSelection = runtime.preparedCompositions().getFirst().selection();
        }
        writeState("patch", 15, 2, stateDefinition);
        AlgorithmSelection patchSelection;
        try (var runtime = historyRuntime(jar, snapshot, "patched")) {
            patchSelection = runtime.preparedCompositions().getFirst().selection();
        }
        Path rollover = writeState("snapshot", 30, 30, stateDefinition);
        writeState("patch", 45, 4, stateDefinition);
        try (var recent = historyRuntime(jar, rollover, "recent");
             var history = historyRuntime(jar, snapshot, "history")) {
            var latest = recent.preparedCompositions().getFirst().selection();
            assertEquals(latest, history.preparedCompositions().getFirst().selection());
            AlgorithmSelection sameCutoff = withStateId(mapper, patchSelection,
                    "training_cutoff_time_20000922T001500Z-other");
            AlgorithmSelection unavailable = withStateId(mapper, latest,
                    "training_cutoff_time_20000921T234500Z-expired");
            Path input = temporary.resolve("recorded.jsonl");
            Files.writeString(input, String.join("\n", List.of(
                    mapper.writeValueAsString(Map.of("__serving_selection", snapshotSelection, "id", "snapshot",
                            "request_time", "2000-09-22T00:55:00Z", "parameter_id",
                            "training_cutoff_time_20000922T004500Z-test")),
                    mapper.writeValueAsString(Map.of("__serving_selection", patchSelection, "id", "patch")),
                    mapper.writeValueAsString(Map.of("__serving_selection", latest, "id", "latest")),
                    mapper.writeValueAsString(Map.of("__serving_selection", sameCutoff, "id", "same-cutoff")),
                    mapper.writeValueAsString(Map.of("__serving_selection", unavailable, "id", "estimated",
                            "request_time", "2000-09-22T00:31:00Z")))) + "\n");
            Options options = new Options();
            options.sourceFiles = Map.of("default", List.of(input.toFile()));
            options.destinationFile = temporary.resolve("predictions").toFile();
            options.ordered = ordered;
            options.unordered = !ordered;
            options.maxThreads = 2;
            options.batchSize = 1;
            try (var context = OfflineTaskContext.forEmsPrediction(new SimpleMeterRegistry(), options,
                    recent.rootDefinitions().getFirst(), List.of(recent, history), null, null,
                    List.of("test://recent", "test://history"), "search", null, true, "", java.util.List.of(), null, false)) {
                var coverage = (Map<?, ?>) new PredictTask<>(context).perform().get("serving_selection_replay");
                assertEquals(5L, coverage.get("retained_example_count"));
                assertEquals(0L, coverage.get("skipped_record_count"));
            }
            var replayed = new java.util.HashSet<AlgorithmSelection>();
            try (var files = Files.list(options.destinationFile.toPath())) {
                for (Path file : files.toList()) {
                    for (String line : Files.readAllLines(file)) {
                        replayed.add(mapper.treeToValue(mapper.readTree(line).required("replayed_selection"),
                                AlgorithmSelection.class));
                    }
                }
            }
            assertEquals(Set.of(snapshotSelection, patchSelection, latest, sameCutoff, unavailable), replayed);
        }
        assertEquals(Map.of("snapshot", 10, "patch", 12, "latest", 34, "same-cutoff", 12, "estimated", 12), ReplayStateHistoryFixture.OBSERVED);
    }

    @Test
    void sharesOneHistoryAndItsArtifactAcrossPeriodsUntilTaskClose() throws Exception {
        String definition = """
                {"algorithm_name":"state","algorithm_version":"1","algorithm_factory_classname":"%s",
                 "parameter_updates":{"snapshot_interval":"PT1H","patch_interval":"PT15M"}}
                """.formatted(ReplayStateHistoryFixture.StateFactory.class.getName());
        Path jar = writeHistoryJar(definition);
        Path snapshot = writeState("snapshot", 0, 10, definition);
        writeState("patch", 15, 2, definition);
        writeState("patch", 30, 3, definition);
        int snapshots = ReplayStateHistoryFixture.StateFactory.snapshots;
        int patches = ReplayStateHistoryFixture.StateFactory.patches;
        int closed = ReplayStateHistoryFixture.StateFactory.closedStates;
        var periods = EmsPredictionRuntime.builder().rootSlot("search")
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .scratchDirectory(temporary.resolve("shared-history"))
                .algorithmParentClassLoader(getClass().getClassLoader())
                .buildPeriods(List.of(historySource(jar, snapshot), historySource(jar, snapshot)));
        try (periods) {
            var first = periods.runtimes().getFirst();
            var second = periods.runtimes().getLast();
            assertEquals(snapshots + 1, ReplayStateHistoryFixture.StateFactory.snapshots);
            assertEquals(patches + 2, ReplayStateHistoryFixture.StateFactory.patches);
            assertSame(first.select("customer").context().algorithmInstance(),
                    second.select("customer").context().algorithmInstance());
            first.close();
            assertEquals(closed, ReplayStateHistoryFixture.StateFactory.closedStates);
            var request = com.hotvect.api.data.ranking.OfflineRankingRequest.ofAvailableActions(
                    "after-first-period-closes", "shared", List.of(com.hotvect.api.data.AvailableAction.of("a", "a")),
                    com.hotvect.api.data.FeatureStoreResponseContainer.empty(), Map.of(),
                    Instant.parse("2000-09-22T00:36:00Z"), null);
            second.invoke("customer", request);
            assertEquals(15, ReplayStateHistoryFixture.OBSERVED.get("after-first-period-closes"));
        }
        assertEquals(closed + 3, ReplayStateHistoryFixture.StateFactory.closedStates);
        periods.close();
        assertEquals(closed + 3, ReplayStateHistoryFixture.StateFactory.closedStates);
    }

    private Path writeHistoryJar(String stateDefinition) throws Exception {
        String rootDefinition = new ObjectMapper().writeValueAsString(Map.of(
                "algorithm_name", "root", "algorithm_version", "1",
                "algorithm_factory_classname", ReplayStateHistoryFixture.RootWithStateFactory.class.getName(),
                "decoder_factory_classname", ReplayStateHistoryFixture.Decoder.class.getName(),
                "dependencies", Map.of("state@1", Map.of("scope", "shared"))));
        Path jar = temporary.resolve("algorithms.jar");
        try (var output = new JarOutputStream(Files.newOutputStream(jar))) {
            for (var entry : Map.of("root", rootDefinition, "state", stateDefinition).entrySet()) {
                output.putNextEntry(new JarEntry(entry.getKey() + "-algorithm-definition.json"));
                output.write(entry.getValue().getBytes(StandardCharsets.UTF_8));
                output.closeEntry();
            }
        }
        return jar;
    }

    private static AlgorithmSelection withStateId(ObjectMapper mapper, AlgorithmSelection selection,
            String parameterId) throws Exception {
        var json = mapper.valueToTree(selection);
        ((com.fasterxml.jackson.databind.node.ObjectNode) json.path("runtimeId").path("dependencies")
                .path("state").path("algorithm")).put("parameterId", parameterId);
        return mapper.treeToValue(json, AlgorithmSelection.class);
    }

    private Path writeState(String kind, int minute, int value, String definition) throws Exception {
        var mapper = new ObjectMapper();
        Instant cutoff = Instant.parse("2000-09-22T00:00:00Z").plusSeconds(minute * 60L);
        String id = "training_cutoff_time_20000922T00%02d00Z-test".formatted(minute);
        var metadata = mapper.createObjectNode().put("algorithm_name", "state").put("algorithm_version", "1")
                .put("parameter_id", id).put("artifact_type", kind).put("training_cutoff_time", cutoff.toString())
                .put("ran_at", cutoff.toString());
        if (kind.equals("patch")) metadata.put("base_training_cutoff_time", cutoff.minusSeconds(900).toString());
        metadata.set("algorithm_definition", mapper.readTree(definition));
        metadata.putObject("inputs").putObject("events").put("source_uri", "s3://bucket/events/")
                .putArray("partitions").addObject().put("label", cutoff.minusSeconds(900).toString());
        Path archive = temporary.resolve("parameters/state/1/" + id + "/" + id + "-" + kind + ".zip");
        Files.createDirectories(archive.getParent());
        try (var output = new ZipOutputStream(Files.newOutputStream(archive))) {
            output.putNextEntry(new ZipEntry("state/algorithm-parameters.json"));
            output.write(mapper.writeValueAsBytes(metadata));
            output.closeEntry();
            output.putNextEntry(new ZipEntry("state/value.txt"));
            output.write(Integer.toString(value).getBytes(StandardCharsets.UTF_8));
            output.closeEntry();
        }
        revisions.add(new ParameterRevision(id, cutoff, kind,
                kind.equals("patch") ? cutoff.minusSeconds(900) : null, archive.toUri().toString()));
        return archive;
    }

    private EmsPredictionRuntime historyRuntime(Path jar, Path snapshot, String scratch) throws Exception {
        return EmsPredictionRuntime.builder().rootSlot("search").stateSource(historySource(jar, snapshot))
                .downloadClient(new ArtifactUriAlgorithmDownloadClient()).scratchDirectory(temporary.resolve(scratch))
                .algorithmParentClassLoader(getClass().getClassLoader()).build();
    }

    private ExperimentManagementStateSource historySource(Path jar, Path snapshot) {
        var root = new AlgorithmMetadata("root", "1", null, jar.toUri().toString(), null);
        var state = new AlgorithmMetadata("state", "1", snapshot.getParent().getFileName().toString(),
                jar.toUri().toString(), snapshot.toUri().toString());
        var slot = new Slot("salt", 1, new Variant(1, root, Instant.EPOCH, false, true, 100), List.of(), List.of());
        var retainedRevisions = List.copyOf(revisions);
        return new ExperimentManagementStateSource() {
            public AlgorithmWithRevisions getAlgorithm(com.hotvect.api.algodefinition.AlgorithmId id) {
                return new AlgorithmWithRevisions(state, retainedRevisions);
            }
            public Slot getDefaultVariantAndActiveExperiments(String name) { return slot; }
            public ParameterRevision getParameterRevision(String id) {
                return retainedRevisions.stream().filter(revision -> revision.parameterId().equals(id))
                        .findFirst().orElseThrow();
            }
            public List<ParameterRevision> getParameterRevisions(com.hotvect.api.algodefinition.AlgorithmId id,
                    Instant from, Instant through) {
                assertNotEquals(Instant.MAX, through);
                return retainedRevisions.stream().filter(revision -> revision.trainingCutoffTime().isAfter(from)
                        && !revision.trainingCutoffTime().isAfter(through)).toList();
            }
            public void close() { }
        };
    }
}
