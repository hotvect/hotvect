package com.hotvect.onlineutils.experimentmanagement.httpclient;

import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;
import com.hotvect.api.algodefinition.HyperparameterizedAlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.google.common.reflect.TypeToken;
import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.state.ReplayableFeatureStateFactory;
import com.hotvect.api.algodefinition.common.CompositeAlgorithmFactory;
import com.hotvect.api.algodefinition.ranking.SimpleRankerFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algorithms.Ranker;
import com.hotvect.api.algorithms.ReplayableFeatureState;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.data.ranking.OfflineRankingRequest;
import com.hotvect.api.data.ranking.RankingResponse;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.execution.InputSemantic;
import com.hotvect.onlineutils.experimentmanagement.SlotNotFoundException;
import com.hotvect.onlineutils.experimentmanagement.algodownload.ArtifactUriAlgorithmDownloadClient;
import com.hotvect.onlineutils.experimentmanagement.generated.SlotActiveInfo;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmMetadata;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmWithRevisions;
import com.hotvect.onlineutils.experimentmanagement.models.ParameterRevision;
import com.hotvect.onlineutils.serving.EmsPredictionRuntime;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import java.io.IOException;
import java.io.InputStream;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Clock;
import java.time.Duration;
import java.time.Instant;
import java.time.ZoneOffset;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.jar.JarEntry;
import java.util.jar.JarOutputStream;
import java.util.jar.JarFile;
import java.util.zip.ZipEntry;
import java.util.zip.ZipOutputStream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

class EmsSnapshotExporterTest {
    private static final Instant CAPTURE_TIME = Instant.parse("2000-08-14T10:15:30Z");

    @TempDir
    Path tempDir;

    @Test
    void capturesIndependentSharedSelectionsForOfflineReplay() throws Exception {
        Path root = writeAlgorithmJar("root.jar", "root", RootFactory.class,
                "\"dependencies\":{\"child@1\":{\"scope\":\"shared\"}}");
        Path child = writeAlgorithmJar("child.jar", "child", ChildFactory.class, null);
        RecordingClient client = new RecordingClient(Map.of("root-slot", activeInfo("salt", "root", root)));
        AlgorithmMetadata selected = new AlgorithmMetadata("child", "1", null, child.toUri().toString(), null);
        client.algorithms.put(selected.algorithmId(), selected);
        Path output = tempDir.resolve("shared-snapshot.json");
        var exporter = new EmsSnapshotExporter(client, new ArtifactUriAlgorithmDownloadClient(),
                getClass().getClassLoader(), new SimpleMeterRegistry(), Clock.fixed(CAPTURE_TIME, ZoneOffset.UTC));
        assertEquals(Map.of("child@1", selected), exporter.export("root-slot", output).algorithms());
        try (var state = new FileExperimentManagementStateSource(output);
             var replay = EmsPredictionRuntime.builder().rootSlot("root-slot").stateSource(state)
                     .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                     .scratchDirectory(tempDir.resolve("shared-replay"))
                     .algorithmParentClassLoader(getClass().getClassLoader()).build()) {
            assertEquals(selected, state.getAlgorithm(selected.algorithmId()).metadata());
            assertEquals("root", replay.rootDefinitions().getFirst().algorithmId().algorithmName());
            assertThrows(IllegalArgumentException.class, () -> state.getAlgorithm(new AlgorithmId("child", "2")));
        }
    }

    @Test
    void preservesPatchedTargetForPerformanceAndBootstrapForHistoricalReplay() throws Exception {
        Path root = writeAlgorithmJar("root.jar", "root", StateRootFactory.class,
                "\"dependencies\":{\"child@1\":{\"scope\":\"shared\"}}");
        Path child = writeAlgorithmJar("child.jar", "child", ValueFactory.class,
                "\"parameter_updates\":{\"snapshot_interval\":\"P1D\",\"patch_interval\":\"PT15M\"}");
        Instant base = Instant.parse("2000-08-14T00:00:00Z");
        ParameterRevision snapshot = writeRevision(child, "training_cutoff_time_20000814T000000Z-base",
                "snapshot", base, null, 10);
        ParameterRevision patch = writeRevision(child, "training_cutoff_time_20000814T001500Z-selected",
                "patch", base.plusSeconds(900), base, 2);
        ParameterRevision later = writeRevision(child, "training_cutoff_time_20000814T003000Z-later",
                "patch", base.plusSeconds(1800), patch.trainingCutoffTime(), 3);
        RecordingClient client = new RecordingClient(Map.of("root-slot", activeInfo("salt", "root", root)));
        AlgorithmMetadata selected = new AlgorithmMetadata("child", "1", patch.parameterId(),
                child.toUri().toString(), patch.uri());
        client.algorithms.put(selected.algorithmId(), selected);
        client.revisions = List.of(snapshot, patch, later);
        Path output = tempDir.resolve("patched-export.json");
        var exporter = new EmsSnapshotExporter(client, new ArtifactUriAlgorithmDownloadClient(),
                getClass().getClassLoader(), new SimpleMeterRegistry());
        var document = exporter.export("root-slot", output);
        assertEquals(selected, document.algorithms().get("child@1"));
        assertEquals(List.of(snapshot, patch), document.parameterRevisions().get("child@1").stream()
                .sorted(java.util.Comparator.comparing(ParameterRevision::trainingCutoffTime)).toList());

        // The same recorded request selects history only in batch, even though its ID names the old snapshot.
        var request = OfflineRankingRequest.<String, String>ofAvailableActions("request", "shared", List.of(),
                FeatureStoreResponseContainer.empty(), Map.of(), null,
                AlgorithmRuntimeId.leaf(new ParameterizedAlgorithmId(
                        new HyperparameterizedAlgorithmId(new AlgorithmId("child", "1"), null), snapshot.parameterId())));
        for (var context : List.of(ExecutionContext.realtime(InputSemantic.OFFLINE),
                ExecutionContext.batch(InputSemantic.OFFLINE))) {
            try (var runtime = EmsPredictionRuntime.builder().rootSlot("root-slot")
                    .stateSource(new FileExperimentManagementStateSource(output))
                    .executionContext(context).downloadClient(new ArtifactUriAlgorithmDownloadClient())
                    .algorithmParentClassLoader(getClass().getClassLoader()).build()) {
                int expected = context.equals(ExecutionContext.realtime(InputSemantic.OFFLINE)) ? 12 : 10;
                assertEquals(expected, runtime.invoke("customer", request).result().additionalProperties().get("state"));
            }
        }
    }

    private ParameterRevision writeRevision(Path jar, String id, String kind, Instant cutoff, Instant base, int value)
            throws IOException {
        ObjectMapper mapper = new ObjectMapper();
        var metadata = mapper.createObjectNode().put("algorithm_name", "child").put("algorithm_version", "1")
                .put("parameter_id", id).put("artifact_type", kind).put("training_cutoff_time", cutoff.toString())
                .put("ran_at", cutoff.plusSeconds(1).toString());
        if (base != null) metadata.put("base_training_cutoff_time", base.toString());
        metadata.putObject("inputs");
        try (JarFile source = new JarFile(jar.toFile());
             InputStream definition = source.getInputStream(source.getJarEntry("child-algorithm-definition.json"))) {
            metadata.set("algorithm_definition", mapper.readTree(definition));
        }
        Path archive = tempDir.resolve(id + "-" + kind + ".zip");
        try (ZipOutputStream zip = new ZipOutputStream(Files.newOutputStream(archive))) {
            zip.putNextEntry(new ZipEntry("child/algorithm-parameters.json"));
            zip.write(mapper.writeValueAsBytes(metadata));
            zip.closeEntry();
            zip.putNextEntry(new ZipEntry("child/value.txt"));
            zip.write(Integer.toString(value).getBytes(StandardCharsets.UTF_8));
            zip.closeEntry();
        }
        return new ParameterRevision(id, cutoff, kind, base, archive.toUri().toString());
    }

    @Test
    void capturesNestedSlotsWithTheSameGraphPreparationRulesAsPrediction() throws Exception {
        Path rootJar = writeAlgorithmJar(
                "root.jar",
                "root",
                RootFactory.class,
                "\"dependencies\": {\"policy-slot\": {\"scope\": \"slot\"}}");
        Path childJar = writeAlgorithmJar("child.jar", "child", ChildFactory.class, null);
        RecordingClient client = new RecordingClient(Map.of(
                "product-ranking", activeInfo("root-salt", "root", rootJar),
                "policy-slot", activeInfo("policy-salt", "child", childJar)));
        Path output = tempDir.resolve("ems-snapshot.json");

        EmsSnapshotExporter exporter = new EmsSnapshotExporter(
                client,
                new ArtifactUriAlgorithmDownloadClient(),
                getClass().getClassLoader(),
                new SimpleMeterRegistry(),
                Clock.fixed(CAPTURE_TIME, ZoneOffset.UTC));
        EmsStateSnapshotDocument document = exporter.export("product-ranking", output);

        assertTrue(Files.isRegularFile(output));
        assertEquals(List.of("policy-slot", "product-ranking"), document.slots().keySet().stream().toList());
        assertEquals("https://ems.example", document.provenance().sourceUri());
        assertEquals("product-ranking", document.provenance().requestedRootSlot());
        assertEquals(CAPTURE_TIME, document.provenance().captureStartedAt());
        assertEquals(CAPTURE_TIME, document.provenance().captureCompletedAt());
        assertEquals(
                EmsSnapshotExporter.READ_CONSISTENCY,
                document.provenance().readConsistency());
        assertEquals(
                Map.of("policy-slot", CAPTURE_TIME, "product-ranking", CAPTURE_TIME),
                document.provenance().slotCapturedAt());
        assertEquals(1, client.requests().get("product-ranking"));
        assertEquals(1, client.requests().get("policy-slot"));
        assertTrue(client.closed());

        FileExperimentManagementStateSource state = new FileExperimentManagementStateSource(output);
        try (EmsPredictionRuntime replay = EmsPredictionRuntime.builder()
                .rootSlot("product-ranking")
                .stateSource(state)
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .scratchDirectory(tempDir.resolve("replay-scratch"))
                .algorithmParentClassLoader(getClass().getClassLoader())
                .meterRegistry(new SimpleMeterRegistry())
                .build()) {
            assertEquals("root-salt", state.getDefaultVariantAndActiveExperiments("product-ranking").slotSalt());
            assertEquals("policy-salt", state.getDefaultVariantAndActiveExperiments("policy-slot").slotSalt());
            assertEquals("root", replay.rootDefinitions().getFirst().algorithmId().algorithmName());
        }
    }

    @Test
    void capturesASnapshotWithoutAnOptionalSlotThatEmsDoesNotHaveAndReplaysIt() throws Exception {
        Path rootJar = writeAlgorithmJar(
                "root.jar",
                "root",
                RootFactory.class,
                "\"dependencies\": {\"policy-slot\": {\"scope\": \"slot\", \"optional\": true}}");
        RecordingClient client = new RecordingClient(Map.of("product-ranking", activeInfo("root-salt", "root", rootJar)));
        Path output = tempDir.resolve("ems-snapshot.json");

        EmsStateSnapshotDocument document = new EmsSnapshotExporter(
                client,
                new ArtifactUriAlgorithmDownloadClient(),
                getClass().getClassLoader(),
                new SimpleMeterRegistry(),
                Clock.fixed(CAPTURE_TIME, ZoneOffset.UTC)).export("product-ranking", output);

        assertEquals(List.of("product-ranking"), document.slots().keySet().stream().toList());
        assertEquals(1, client.requests().get("policy-slot"));
        FileExperimentManagementStateSource state = new FileExperimentManagementStateSource(output);
        try (EmsPredictionRuntime replay = EmsPredictionRuntime.builder()
                .rootSlot("product-ranking")
                .stateSource(state)
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .scratchDirectory(tempDir.resolve("replay-scratch"))
                .algorithmParentClassLoader(getClass().getClassLoader())
                .meterRegistry(new SimpleMeterRegistry())
                .build()) {
            assertEquals("root", replay.rootDefinitions().getFirst().algorithmId().algorithmName());
        }
    }

    @Test
    void leavesNoCompletedOutputWhenArtifactInspectionFails() throws Exception {
        RecordingClient client = new RecordingClient(Map.of(
                "product-ranking",
                activeInfo("root-salt", "root", tempDir.resolve("missing-root.jar"))));
        Path output = tempDir.resolve("ems-snapshot.json");
        EmsSnapshotExporter exporter = new EmsSnapshotExporter(
                client,
                new ArtifactUriAlgorithmDownloadClient(),
                getClass().getClassLoader(),
                new SimpleMeterRegistry(),
                Clock.fixed(CAPTURE_TIME, ZoneOffset.UTC));

        assertThrows(RuntimeException.class, () -> exporter.export("product-ranking", output));

        assertFalse(Files.exists(output));
        assertTrue(client.closed());
    }

    @Test
    void createsMissingSnapshotOutputDirectories() throws Exception {
        Path output = tempDir.resolve("nested/snapshots/ems-snapshot.json");
        EmsStateSnapshotDocument document = new EmsStateSnapshotDocument(Map.of(), Map.of(), Map.of(), null, java.util.Set.of());

        EmsStateSnapshotDocument.writeAtomically(output, document);

        assertTrue(Files.isRegularFile(output));
        assertEquals(document, EmsStateSnapshotDocument.read(output));
    }

    private SlotActiveInfo activeInfo(String salt, String algorithmName, Path jar) throws IOException {
        return ExperimentManagementServiceClient.decodeSlotStateDocument(
                """
                {
                  "slot_salt": "%1$s",
                  "total_number_of_shards": 1,
                  "default_variant": {
                    "variant_id": 1,
                    "algorithm": {
                      "algorithm_name": "%2$s",
                      "algorithm_version": "1",
                      "absolute_s3_algorithm_jar_path": "%3$s"
                    },
                    "created_at": "2000-08-14T10:15:30Z",
                    "is_default": true
                  },
                  "experiments": [],
                  "user_forced_assignments": []
                }
                """.formatted(salt, algorithmName, jar.toUri()));
    }

    private Path writeAlgorithmJar(String fileName, String algorithmName, Class<?> factory, String extraDefinition)
            throws IOException {
        Path jar = tempDir.resolve(fileName);
        String suffix = extraDefinition == null ? "" : "," + extraDefinition;
        String definition = """
                {
                  "algorithm_name": "%s",
                  "algorithm_version": "1",
                  "algorithm_factory_classname": "%s"%s
                }
                """.formatted(algorithmName, factory.getName(), suffix);
        try (JarOutputStream output = new JarOutputStream(Files.newOutputStream(jar))) {
            output.putNextEntry(new JarEntry(algorithmName + "-algorithm-definition.json"));
            output.write(definition.getBytes(StandardCharsets.UTF_8));
            output.closeEntry();
        }
        return jar;
    }

    private static final class RecordingClient extends ExperimentManagementServiceClient {
        private final Map<AlgorithmId, AlgorithmMetadata> algorithms = new LinkedHashMap<>();
        private List<ParameterRevision> revisions = List.of();
        private final Map<String, SlotActiveInfo> documents;
        private final Map<String, Integer> requests = new LinkedHashMap<>();
        private final AtomicBoolean closed = new AtomicBoolean();

        private RecordingClient(Map<String, SlotActiveInfo> documents) {
            super(
                    URI.create("https://ems.example"),
                    Duration.ofSeconds(1),
                    Duration.ofSeconds(1),
                    () -> "unused");
            this.documents = Map.copyOf(documents);
        }

        @Override
        public AlgorithmWithRevisions getAlgorithm(AlgorithmId id) {
            if (!algorithms.containsKey(id)) {
                throw new IllegalArgumentException("Unexpected shared algorithm: " + id);
            }
            var metadata = algorithms.get(id);
            var selected = revisions.stream().filter(revision -> revision.parameterId().equals(metadata.latestAlgorithmParameter()))
                    .findFirst();
            return new AlgorithmWithRevisions(metadata, selected.isEmpty() ? List.of() : revisions.stream()
                    .filter(revision -> !revision.trainingCutoffTime().isAfter(selected.get().trainingCutoffTime())).toList());
        }

        @Override
        public ParameterRevision getParameterRevision(String id) {
            return revisions.stream().filter(revision -> revision.parameterId().equals(id)).findFirst().orElseThrow();
        }

        @Override
        public ParameterRevision getLatestSnapshot(AlgorithmId id, Instant through) {
            return revisions.stream().filter(revision -> revision.artifactType().equals("snapshot")
                            && !revision.trainingCutoffTime().isAfter(through))
                    .max(java.util.Comparator.comparing(ParameterRevision::trainingCutoffTime)).orElseThrow();
        }

        @Override
        public List<ParameterRevision> getParameterRevisions(AlgorithmId id, Instant from, Instant through) {
            return revisions.stream().filter(revision -> revision.trainingCutoffTime().isAfter(from)
                    && !revision.trainingCutoffTime().isAfter(through)).toList();
        }

        @Override
        public SlotActiveInfo getDefaultVariantAndActiveExperimentsDocument(String slotName) {
            requests.merge(slotName, 1, Integer::sum);
            SlotActiveInfo document = documents.get(slotName);
            if (document == null) {
                throw new SlotNotFoundException(slotName, "not configured in the test");
            }
            return document;
        }

        @Override
        public void close() {
            closed.set(true);
        }

        private Map<String, Integer> requests() {
            return Map.copyOf(requests);
        }

        private boolean closed() {
            return closed.get();
        }
    }

    public static final class RootFactory implements CompositeAlgorithmFactory<Ranker<String, String>> {
        @Override
        public Ranker<String, String> create(
                ExecutionContext executionContext,
                Optional<LocalStateStorage> localStateStorage,
                Optional<JsonNode> hyperparameters,
                Map<String, InputStream> parameters,
                AlgorithmDependencies dependencies) {
            assertTrue(localStateStorage.isPresent());
            return request -> RankingResponse.newResponse(List.of());
        }
    }

    public static final class ChildFactory implements SimpleRankerFactory<String, String> {
        @Override
        @SuppressWarnings("removal")
        public Ranker<String, String> apply(Optional<JsonNode> hyperparameter) {
            return request -> RankingResponse.newResponse(List.of());
        }
    }

    public static final class StateRootFactory implements CompositeAlgorithmFactory<Ranker<String, String>> {
        @Override
        public Ranker<String, String> create(ExecutionContext context, Optional<LocalStateStorage> storage,
                Optional<JsonNode> hyperparameters, Map<String, InputStream> parameters, AlgorithmDependencies dependencies) {
            ReplayableFeatureState<Integer> state = dependencies.only("child", new TypeToken<ReplayableFeatureState<Integer>>() {});
            return request -> RankingResponse.newResponse(List.of(), Map.of("state", state.forRequest(request)));
        }
    }

    public static final class ValueFactory implements ReplayableFeatureStateFactory<Integer> {
        @Override
        public Integer create(AlgorithmParameterMetadata metadata, ExecutionContext context,
                Optional<LocalStateStorage> storage, Map<String, InputStream> parameters, Optional<JsonNode> hyperparameters) {
            return read(parameters);
        }

        @Override
        public Integer createPatched(Integer previous, AlgorithmParameterMetadata previousMetadata, AlgorithmParameterMetadata metadata,
                ExecutionContext context, Optional<LocalStateStorage> storage, Map<String, InputStream> parameters,
                Optional<JsonNode> hyperparameters) {
            return previous + read(parameters);
        }

        private static int read(Map<String, InputStream> parameters) {
            try {
                return Integer.parseInt(new String(parameters.get("value.txt").readAllBytes(), StandardCharsets.UTF_8));
            } catch (IOException error) {
                throw new java.io.UncheckedIOException(error);
            }
        }
    }
}
