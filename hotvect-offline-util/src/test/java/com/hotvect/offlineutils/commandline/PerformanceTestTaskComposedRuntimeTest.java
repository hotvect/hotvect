package com.hotvect.offlineutils.commandline;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.common.SimpleAlgorithmFactory;
import com.hotvect.api.algodefinition.ranking.RankingExampleDecoderFactory;
import com.hotvect.api.algodefinition.ranking.SimpleRankerFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algorithms.BulkScorer;
import com.hotvect.api.algorithms.Ranker;
import com.hotvect.api.codec.ranking.RankingExampleDecoder;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.ranking.RankingResponse;
import com.hotvect.api.data.scoring.BulkScoreResponse;
import com.hotvect.api.data.scoring.ScoringDecision;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.execution.InputSemantic;
import com.hotvect.api.execution.WorkloadMode;
import com.hotvect.onlineutils.experimentmanagement.ExperimentManagementStateSource;
import com.hotvect.onlineutils.experimentmanagement.algodownload.ArtifactUriAlgorithmDownloadClient;
import com.hotvect.onlineutils.experimentmanagement.httpclient.EmsStateSnapshotDocument;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmMetadata;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmWithRevisions;
import com.hotvect.onlineutils.experimentmanagement.models.ParameterRevision;
import com.hotvect.onlineutils.experimentmanagement.models.Slot;
import com.hotvect.onlineutils.experimentmanagement.models.Variant;
import com.hotvect.onlineutils.serving.EmsPredictionRuntime;
import com.hotvect.onlineutils.serving.FixedCompositionRuntime;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import java.util.jar.JarEntry;
import java.util.jar.JarOutputStream;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

class PerformanceTestTaskComposedRuntimeTest {
    private static final String ALGORITHM_NAME = "composed-perf-ranker";
    private static final String ALGORITHM_VERSION = "1";
    private static final ExecutionContext REALTIME_OFFLINE =
            ExecutionContext.of(WorkloadMode.REALTIME, InputSemantic.OFFLINE);
    private static final ExecutionContext BATCH_OFFLINE =
            ExecutionContext.of(WorkloadMode.BATCH, InputSemantic.OFFLINE);

    @TempDir
    Path tempDir;

    @BeforeEach
    void resetObservations() {
        CountingRankerFactory.invocations.set(0);
        CountingRankerFactory.constructions.set(0);
        CountingRankerFactory.executionContext.set(null);
        CountingRankerFactory.localStateStorageAvailable.set(false);
    }

    @Test
    void historyPerformancePinsTheNewestFeatureRevisionWithoutChangingTheReplayBootstrap() {
        var cutoff = Instant.parse("2000-09-24T00:00:00Z");
        var snapshot = new ParameterRevision("training_cutoff_time_20000924T000000Z-base", cutoff,
                "snapshot", null, "file:/snapshot.zip");
        var patch = new ParameterRevision("training_cutoff_time_20000924T001500Z-a", cutoff.plusSeconds(900),
                "patch", cutoff, "file:/patch-a.zip");
        var alternative = new ParameterRevision("training_cutoff_time_20000924T001500Z-Z", patch.trainingCutoffTime(),
                "patch", cutoff, "file:/patch-Z.zip");
        var feature = new AlgorithmMetadata("feature", "1", snapshot.parameterId(), "file:/feature.jar", snapshot.uri());
        var model = new AlgorithmMetadata("model", "1", "model-parameter", "file:/model.jar", "file:/model.zip");
        var history = new EmsStateSnapshotDocument(Map.of(), Map.of("feature@1", feature, "model@1", model),
                Map.of("feature@1", List.of(patch, snapshot, alternative)), null, java.util.Set.of());

        var pinned = Main.pinLatestFeatureRevisions(history);

        assertEquals(patch.parameterId(), pinned.algorithms().get("feature@1").latestAlgorithmParameter());
        assertEquals(patch.uri(), pinned.algorithms().get("feature@1").absoluteS3AlgorithmParameterPath());
        assertEquals(model, pinned.algorithms().get("model@1"));
        assertEquals(snapshot.parameterId(), history.algorithms().get("feature@1").latestAlgorithmParameter());
        assertEquals(history.parameterRevisions(), pinned.parameterRevisions());
    }

    @Test
    void fixedCompositionPerformanceTestInvokesTheManagedRuntime() throws Exception {
        Path algorithmJar = writeAlgorithmJar();
        Path composition = writeComposition(algorithmJar);
        Options options = performanceOptions("fixed-input.jsonl", "fixture|1.0\n");

        try (FixedCompositionRuntime runtime = FixedCompositionRuntime.builder()
                     .composition(composition)
                     .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                     .scratchDirectory(tempDir.resolve("fixed-scratch"))
                     .algorithmParentClassLoader(getClass().getClassLoader())
                     .executionContext(REALTIME_OFFLINE)
                     .meterRegistry(new SimpleMeterRegistry())
                     .build();
             OfflineTaskContext context = OfflineTaskContext.forFixedPrediction(
                     new SimpleMeterRegistry(),
                     options,
                      runtime,
                     null)) {
            Map<String, Object> result = new PerformanceTestTask<>(context).perform();

            assertEquals("realtime", result.get("workload_mode"));
            assertEquals(runtime.runtimeId(), result.get("algorithm_runtime_id"));
        }

        assertEquals(6, CountingRankerFactory.invocations.get());
        assertEquals(1, CountingRankerFactory.constructions.get());
        assertEquals(REALTIME_OFFLINE, CountingRankerFactory.executionContext.get());
        assertTrue(CountingRankerFactory.localStateStorageAvailable.get());
    }

    @Test
    void emsPerformanceTestRoutesEveryMeasuredInvocationThroughTheManagedRuntime() throws Exception {
        Path algorithmJar = writeAlgorithmJar();
        AlgorithmMetadata algorithm = new AlgorithmMetadata(
                ALGORITHM_NAME,
                ALGORITHM_VERSION,
                null,
                algorithmJar.toUri().toString(),
                null);
        Slot slot = new Slot(
                "performance-slot-salt",
                1,
                new Variant(1, algorithm, Instant.parse("2000-08-17T00:00:00Z"), false, true, 100),
                List.of(),
                List.of());
        Options options = performanceOptions("ems-input.jsonl", "{\"customer_id\":\"customer-1\"}\n");
        String rootSlot = "performance-slot";
        String assignmentKeyJsonPointer = "/customer_id";

        try (EmsPredictionRuntime runtime = EmsPredictionRuntime.builder()
                     .rootSlot(rootSlot)
                     .stateSource(new StaticStateSource(rootSlot, slot))
                     .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                     .scratchDirectory(tempDir.resolve("ems-scratch"))
                     .algorithmParentClassLoader(getClass().getClassLoader())
                     .executionContext(REALTIME_OFFLINE)
                     .meterRegistry(new SimpleMeterRegistry())
                     .build();
             OfflineTaskContext context = OfflineTaskContext.forEmsPrediction(
                     new SimpleMeterRegistry(),
                     options,
                     runtime.rootDefinitions().get(0),
                     List.of(runtime), runtime,
                     null,
                     List.of("test://performance-state"),
                     rootSlot,
                     assignmentKeyJsonPointer,
                     false, "", java.util.List.of(), null, false)) {
            Map<String, Object> result = new PerformanceTestTask<>(context).perform();

            assertEquals("realtime", result.get("workload_mode"));
            assertEquals("performance-slot", result.get("ems_root_slot"));
            assertEquals(1, ((List<?>) result.get("ems_compositions")).size());
        }

        assertEquals(6, CountingRankerFactory.invocations.get());
        assertEquals(1, CountingRankerFactory.constructions.get());
        assertEquals(REALTIME_OFFLINE, CountingRankerFactory.executionContext.get());
        assertTrue(CountingRankerFactory.localStateStorageAvailable.get());
    }

    @org.junit.jupiter.params.ParameterizedTest
    @org.junit.jupiter.params.provider.CsvSource({"false,true,false", "true,true,false", "false,false,false", "true,false,false",
            "false,true,true", "false,false,true"})
    void recordedReplayWritesOnlyCoveredExamplesAndReportsEmptyCoverage(boolean allUncovered, boolean ordered,
            boolean nestedDebug) throws Exception {
        Path jar = writeAlgorithmJarWithDecoder(",\"reward_function_factory_classname\":\""
                + ParityFixtureAlgorithm.TestRewardFunctionFactory.class.getName() + "\"",
                StrictJsonFixtureDecoderFactory.class.getName());
        AlgorithmMetadata algorithm = new AlgorithmMetadata(ALGORITHM_NAME, ALGORITHM_VERSION, null, jar.toUri().toString(), null);
        Slot slot = new Slot("salt", 1,
                new Variant(1, algorithm, Instant.EPOCH, false, true, 100), List.of(), List.of());
        String rootSlot = "replay-slot";
        try (EmsPredictionRuntime runtime = EmsPredictionRuntime.builder().rootSlot(rootSlot)
                .stateSource(new StaticStateSource(rootSlot, slot))
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .scratchDirectory(tempDir.resolve("replay-scratch"))
                .algorithmParentClassLoader(getClass().getClassLoader())
                .executionContext(BATCH_OFFLINE).meterRegistry(new SimpleMeterRegistry()).build()) {
            var mapper = new com.fasterxml.jackson.databind.ObjectMapper();
            var selection = runtime.preparedCompositions().getFirst().selection();
            String covered = mapper.writeValueAsString(nestedDebug
                    ? Map.of("debug", mapper.writeValueAsString(Map.of(ServingSelectionReplay.PROPERTY, selection)),
                            "payload", "fixture")
                    : Map.of(ServingSelectionReplay.PROPERTY, selection, "payload", "fixture"));
            Options options = performanceOptions("replay-input.jsonl", allUncovered ? "{}\n{}\n" : covered + "\n{}\n");
            options.destinationFile = tempDir.resolve("replay-output").toFile();
            options.ordered = ordered;
            options.unordered = !ordered;
            try (OfflineTaskContext context = OfflineTaskContext.forEmsPrediction(new SimpleMeterRegistry(), options,
                    runtime.rootDefinitions().getFirst(), List.of(runtime), runtime, null, List.of("test://pinned"), rootSlot, null, true,
                    nestedDebug ? "/debug" : "", java.util.List.of(), null, false)) {
                Map<String, Object> result = new PredictTask<>(context).perform();
                Map<?, ?> coverage = (Map<?, ?>) result.get("serving_selection_replay");
                assertEquals(2L, coverage.get("input_record_count"));
                assertEquals(allUncovered ? 0L : 1L, coverage.get("selected_record_count"));
                assertEquals(allUncovered ? 0L : 1L, coverage.get("retained_example_count"));
                assertEquals(allUncovered ? 2L : 1L, coverage.get("skipped_record_count"));
                assertEquals(allUncovered ? 0 : 1, CountingRankerFactory.invocations.get());
                assertEquals(allUncovered ? 0L : 1L, ((Number) result.get("total_record_count")).longValue());
                try (var paths = Files.walk(options.destinationFile.toPath())) {
                    long rows = 0;
                    for (Path path : paths.filter(Files::isRegularFile).filter(p -> p.toString().endsWith(".jsonl")).toList()) {
                        for (String line : Files.readAllLines(path)) {
                            rows++;
                            assertEquals(mapper.valueToTree(selection), mapper.readTree(line).get("replayed_selection"));
                        }
                    }
                    assertEquals(allUncovered ? 0 : 1, rows);
                }
            }
        }
    }

    @Test
    void recordedReplayUnionsSelectionsFromMultiplePinnedStates() throws Exception {
        Path jar = writeAlgorithmJarWithDecoder(",\"reward_function_factory_classname\":\""
                + ParityFixtureAlgorithm.TestRewardFunctionFactory.class.getName() + "\"",
                StrictJsonFixtureDecoderFactory.class.getName());
        AlgorithmMetadata algorithm = new AlgorithmMetadata(ALGORITHM_NAME, ALGORITHM_VERSION, null, jar.toUri().toString(), null);
        String rootSlot = "replay-slot";
        Slot firstSlot = new Slot("salt", 1,
                new Variant(1, algorithm, Instant.EPOCH, false, true, 100), List.of(), List.of());
        Slot secondSlot = new Slot("salt", 1,
                new Variant(2, algorithm, Instant.EPOCH, false, true, 100), List.of(), List.of());
        try (EmsPredictionRuntime first = EmsPredictionRuntime.builder().rootSlot(rootSlot)
                .stateSource(new StaticStateSource(rootSlot, firstSlot))
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .scratchDirectory(tempDir.resolve("first-replay-scratch"))
                .algorithmParentClassLoader(getClass().getClassLoader())
                .executionContext(BATCH_OFFLINE).build();
             EmsPredictionRuntime second = EmsPredictionRuntime.builder().rootSlot(rootSlot)
                .stateSource(new StaticStateSource(rootSlot, secondSlot))
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .scratchDirectory(tempDir.resolve("second-replay-scratch"))
                .algorithmParentClassLoader(getClass().getClassLoader())
                .executionContext(BATCH_OFFLINE).build()) {
            var timeline = List.of(
                    new com.hotvect.onlineutils.experimentmanagement.httpclient.EmsHistoryDocument.Period(
                            Instant.EPOCH, Instant.ofEpochSecond(10), null),
                    new com.hotvect.onlineutils.experimentmanagement.httpclient.EmsHistoryDocument.Period(
                            Instant.ofEpochSecond(20), Instant.ofEpochSecond(30), null));
            var routing = PredictTask.timeSelection(new OfflineTaskContext.EmsRuntime(List.of(first, second),
                    first.rootDefinitions().getFirst(), List.of("first", "second"), rootSlot,
                    "/key", true, "", timeline, "/at", false));
            var firstSelection = first.select("key").selection();
            var secondSelection = second.select("key").selection();
            assertEquals(firstSelection, routing.select(Instant.EPOCH, firstSelection, null));
            assertEquals(secondSelection, routing.select(Instant.ofEpochSecond(20), firstSelection, "key"));
            for (long at : List.of(-1L, 10L, 19L, 30L)) {
                org.junit.jupiter.api.Assertions.assertNull(routing.select(Instant.ofEpochSecond(at), firstSelection, "key"));
            }
            var mapper = new com.fasterxml.jackson.databind.ObjectMapper();
            String input = mapper.writeValueAsString(Map.of(
                    ServingSelectionReplay.PROPERTY, first.preparedCompositions().getFirst().selection(), "payload", "fixture"))
                    + "\n" + mapper.writeValueAsString(Map.of(
                    ServingSelectionReplay.PROPERTY, second.preparedCompositions().getFirst().selection(), "payload", "fixture"))
                    + "\n";
            Options options = performanceOptions("replay-two-states.jsonl", input);
            options.destinationFile = tempDir.resolve("replay-two-states-output").toFile();
            options.unordered = true;
            try (OfflineTaskContext context = OfflineTaskContext.forEmsPrediction(new SimpleMeterRegistry(), options,
                    first.rootDefinitions().getFirst(), List.of(first, second), null, null,
                    List.of("test://first", "test://second"), rootSlot, null, true, "", java.util.List.of(), null, false)) {
                Map<String, Object> result = new PredictTask<>(context).perform();
                Map<?, ?> coverage = (Map<?, ?>) result.get("serving_selection_replay");
                assertEquals(2L, coverage.get("input_record_count"));
                assertEquals(2L, coverage.get("selected_record_count"));
                assertEquals(2L, coverage.get("retained_example_count"));
                assertEquals(2, ((List<?>) coverage.get("compositions")).size());
                assertEquals(List.of("test://first", "test://second"), result.get("ems_state_sources"));
                assertEquals(2, CountingRankerFactory.invocations.get());
            }
        }
    }

    @Test
    void fixedCompositionExecutesBulkScorerForPredictionAndPerformanceTest() throws Exception {
        Path algorithmJar = writeBulkScorerJar();
        Path composition = writeComposition(algorithmJar);

        Options predictOptions = performanceOptions("fixed-bulk-predict.jsonl", "fixture|1.0\n");
        predictOptions.destinationFile = tempDir.resolve("fixed-bulk-output").toFile();
        try (FixedCompositionRuntime runtime = FixedCompositionRuntime.builder()
                     .composition(composition)
                     .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                     .algorithmParentClassLoader(getClass().getClassLoader())
                     .executionContext(BATCH_OFFLINE)
                     .build();
             OfflineTaskContext context = OfflineTaskContext.forFixedPrediction(
                     new SimpleMeterRegistry(),
                     predictOptions,
                      runtime,
                     null)) {
            Map<String, Object> result = new PredictTask<>(context).perform();

            assertEquals(1L, result.get("lines_written"));
        }

        Options performanceOptions = performanceOptions("fixed-bulk-performance.jsonl", "fixture|1.0\n");
        try (FixedCompositionRuntime runtime = FixedCompositionRuntime.builder()
                     .composition(composition)
                     .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                     .algorithmParentClassLoader(getClass().getClassLoader())
                     .executionContext(REALTIME_OFFLINE)
                     .build();
             OfflineTaskContext context = OfflineTaskContext.forFixedPrediction(
                     new SimpleMeterRegistry(),
                     performanceOptions,
                      runtime,
                     null)) {
            Map<String, Object> result = new PerformanceTestTask<>(context).perform();

            assertEquals("realtime", result.get("workload_mode"));
        }
    }

    @Test
    void pinnedEmsCompositionExecutesBulkScorerForPredictionAndPerformanceTest() throws Exception {
        Path algorithmJar = writeBulkScorerJar();
        AlgorithmMetadata algorithm = new AlgorithmMetadata(
                ALGORITHM_NAME,
                ALGORITHM_VERSION,
                null,
                algorithmJar.toUri().toString(),
                null);
        String rootSlot = "bulk-scorer-slot";
        Slot slot = new Slot(
                "bulk-scorer-slot-salt",
                1,
                new Variant(1, algorithm, Instant.parse("2000-08-17T00:00:00Z"), false, true, 100),
                List.of(),
                List.of());

        Options predictOptions = performanceOptions(
                "ems-bulk-predict.jsonl",
                "{\"customer_id\":\"customer-1\"}\n");
        predictOptions.destinationFile = tempDir.resolve("ems-bulk-output").toFile();
        try (EmsPredictionRuntime runtime = EmsPredictionRuntime.builder()
                     .rootSlot(rootSlot)
                     .stateSource(new StaticStateSource(rootSlot, slot))
                     .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                     .algorithmParentClassLoader(getClass().getClassLoader())
                     .executionContext(BATCH_OFFLINE)
                     .build();
             OfflineTaskContext context = OfflineTaskContext.forEmsPrediction(
                     new SimpleMeterRegistry(),
                     predictOptions,
                     runtime.rootDefinitions().getFirst(),
                     List.of(runtime), runtime,
                     null,
                     List.of("test://bulk-scorer-state"),
                     rootSlot,
                     "/customer_id",
                     false, "", java.util.List.of(), null, false)) {
            Map<String, Object> result = new PredictTask<>(context).perform();

            assertEquals(1L, result.get("lines_written"));
            assertEquals(rootSlot, result.get("ems_root_slot"));
        }

        Options performanceOptions = performanceOptions(
                "ems-bulk-performance.jsonl",
                "{\"customer_id\":\"customer-1\"}\n");
        try (EmsPredictionRuntime runtime = EmsPredictionRuntime.builder()
                     .rootSlot(rootSlot)
                     .stateSource(new StaticStateSource(rootSlot, slot))
                     .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                     .algorithmParentClassLoader(getClass().getClassLoader())
                     .executionContext(REALTIME_OFFLINE)
                     .build();
             OfflineTaskContext context = OfflineTaskContext.forEmsPrediction(
                     new SimpleMeterRegistry(),
                     performanceOptions,
                     runtime.rootDefinitions().getFirst(),
                     List.of(runtime), runtime,
                     null,
                     List.of("test://bulk-scorer-state"),
                     rootSlot,
                     "/customer_id",
                     false, "", java.util.List.of(), null, false)) {
            Map<String, Object> result = new PerformanceTestTask<>(context).perform();

            assertEquals("realtime", result.get("workload_mode"));
            assertEquals(rootSlot, result.get("ems_root_slot"));
        }
    }

    @Test
    void fixedCompositionResolvesDefinitionContextBeforeConstructingGraph() throws Exception {
        Path algorithmJar = writeBatchAlgorithmJar();
        Path composition = writeComposition(algorithmJar);

        try (FixedCompositionRuntime ignored = FixedCompositionRuntime.builder()
                .composition(composition)
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .scratchDirectory(tempDir.resolve("fixed-context-scratch"))
                .algorithmParentClassLoader(getClass().getClassLoader())
                .executionContext(REALTIME_OFFLINE)
                .resolveExecutionContext(this::definitionExecutionContext)
                .meterRegistry(new SimpleMeterRegistry())
                .build()) {
            assertEquals(1, CountingRankerFactory.constructions.get());
            assertEquals(BATCH_OFFLINE, CountingRankerFactory.executionContext.get());
        }
    }

    @Test
    void emsCompositionResolvesDefinitionContextBeforeConstructingGraph() throws Exception {
        Path algorithmJar = writeBatchAlgorithmJar();
        AlgorithmMetadata algorithm = new AlgorithmMetadata(
                ALGORITHM_NAME,
                ALGORITHM_VERSION,
                null,
                algorithmJar.toUri().toString(),
                null);
        Slot slot = new Slot(
                "performance-slot-salt",
                1,
                new Variant(1, algorithm, Instant.parse("2000-08-17T00:00:00Z"), false, true, 100),
                List.of(),
                List.of());

        try (EmsPredictionRuntime ignored = EmsPredictionRuntime.builder()
                .rootSlot("performance-slot")
                .stateSource(new StaticStateSource("performance-slot", slot))
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .scratchDirectory(tempDir.resolve("ems-context-scratch"))
                .algorithmParentClassLoader(getClass().getClassLoader())
                .executionContext(REALTIME_OFFLINE)
                .resolveExecutionContext(this::definitionExecutionContext)
                .meterRegistry(new SimpleMeterRegistry())
                .build()) {
            assertEquals(1, CountingRankerFactory.constructions.get());
            assertEquals(BATCH_OFFLINE, CountingRankerFactory.executionContext.get());
        }
    }

    @Test
    void fixedCompositionHonorsExplicitUnorderedOutput() throws Exception {
        Path algorithmJar = writeOrderedPredictionAlgorithmJar();
        Path composition = writeComposition(algorithmJar);
        Options options = parallelPredictionOptions();

        try (var ignored = FixedCompositionRuntime.builder()
                .composition(composition)
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .algorithmParentClassLoader(getClass().getClassLoader())
                .executionContext(BATCH_OFFLINE)
                .resolveExecutionContext(definitions -> {
                    Main.applyManagedExecutionOptions(options, definitions, "predict");
                    return BATCH_OFFLINE;
                })
                .meterRegistry(new SimpleMeterRegistry())
                .build()) {
            assertTrue(options.unordered);
        }
    }

    @Test
    void emsCompositionHonorsExplicitUnorderedOutput() throws Exception {
        Path algorithmJar = writeOrderedPredictionAlgorithmJar();
        AlgorithmMetadata algorithm = new AlgorithmMetadata(
                ALGORITHM_NAME,
                ALGORITHM_VERSION,
                null,
                algorithmJar.toUri().toString(),
                null);
        String rootSlot = "prediction-slot";
        Slot slot = new Slot(
                "prediction-slot-salt",
                1,
                new Variant(1, algorithm, Instant.parse("2000-08-17T00:00:00Z"), false, true, 100),
                List.of(),
                List.of());
        Options options = parallelPredictionOptions();

        try (var ignored = EmsPredictionRuntime.builder()
                .rootSlot(rootSlot)
                .stateSource(new StaticStateSource(rootSlot, slot))
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .algorithmParentClassLoader(getClass().getClassLoader())
                .executionContext(BATCH_OFFLINE)
                .resolveExecutionContext(definitions -> {
                    Main.applyManagedExecutionOptions(options, definitions, "predict");
                    return BATCH_OFFLINE;
                })
                .meterRegistry(new SimpleMeterRegistry())
                .build()) {
            assertTrue(options.unordered);
        }
    }

    private Options performanceOptions(String fileName, String input) throws IOException {
        Path inputPath = tempDir.resolve(fileName);
        Files.writeString(inputPath, input);
        Options options = new Options();
        options.sourceFiles = Map.of("default", List.of(inputPath.toFile()));
        options.samples = 1;
        options.samplePoolSize = 1;
        options.targetThroughputFraction = 0.0;
        options.maxThreads = 1;
        options.batchSize = 1;
        options.performanceTestWorkloadMode = "realtime";
        return options;
    }

    private Path writeAlgorithmJar() throws IOException {
        return writeAlgorithmJar("");
    }

    private Path writeBatchAlgorithmJar() throws IOException {
        return writeAlgorithmJar("""
                ,
                  "hotvect_execution_parameters": {
                    "performance-test": {"workload_mode": "batch"}
                  }
                """);
    }

    private Path writeOrderedPredictionAlgorithmJar() throws IOException {
        return writeAlgorithmJar("""
                ,
                  "hotvect_execution_parameters": {
                    "predict": {"ordered": true}
                  }
                """);
    }

    private Path writeBulkScorerJar() throws IOException {
        Path jar = tempDir.resolve(ALGORITHM_NAME + "-bulk-scorer.jar");
        String definition = """
                {
                  "algorithm_name": "%s",
                  "algorithm_version": "%s",
                  "decoder_factory_classname": "%s",
                  "reward_function_factory_classname": "%s",
                  "algorithm_factory_classname": "%s"
                }
                """.formatted(
                ALGORITHM_NAME,
                ALGORITHM_VERSION,
                JsonFixtureDecoderFactory.class.getName(),
                ParityFixtureAlgorithm.TestRewardFunctionFactory.class.getName(),
                BulkScorerFactory.class.getName());
        try (JarOutputStream output = new JarOutputStream(Files.newOutputStream(jar))) {
            output.putNextEntry(new JarEntry(ALGORITHM_NAME + "-algorithm-definition.json"));
            output.write(definition.getBytes(StandardCharsets.UTF_8));
            output.closeEntry();
        }
        return jar;
    }

    private static Options parallelPredictionOptions() {
        Options options = new Options();
        options.unordered = true;
        options.requireUnorderedOutput = true;
        return options;
    }

    private Path writeAlgorithmJar(String executionParameters) throws IOException {
        return writeAlgorithmJarWithDecoder(executionParameters, JsonFixtureDecoderFactory.class.getName());
    }

    private Path writeAlgorithmJarWithDecoder(String executionParameters, String decoderFactory) throws IOException {
        Path jar = tempDir.resolve(ALGORITHM_NAME + ".jar");
        String definition = """
                {
                  "algorithm_name": "%s",
                  "algorithm_version": "%s",
                  "decoder_factory_classname": "%s",
                  "algorithm_factory_classname": "%s"%s
                }
                """.formatted(
                ALGORITHM_NAME,
                ALGORITHM_VERSION,
                decoderFactory,
                CountingRankerFactory.class.getName(),
                executionParameters);
        try (JarOutputStream output = new JarOutputStream(Files.newOutputStream(jar))) {
            output.putNextEntry(new JarEntry(ALGORITHM_NAME + "-algorithm-definition.json"));
            output.write(definition.getBytes(StandardCharsets.UTF_8));
            output.closeEntry();
        }
        return jar;
    }

    private ExecutionContext definitionExecutionContext(List<AlgorithmDefinition> definitions) {
        assertEquals(0, CountingRankerFactory.constructions.get());
        assertEquals(1, definitions.size());
        String configured = Main.resolvePerformanceTestWorkloadMode(
                Optional.of(definitions.getFirst().rawAlgorithmDefinition()),
                null);
        return ExecutionContext.of(
                PerformanceTestTask.resolveWorkloadMode(configured),
                InputSemantic.OFFLINE);
    }

    private Path writeComposition(Path algorithmJar) throws IOException {
        Path composition = tempDir.resolve("composition.json");
        Files.writeString(
                composition,
                """
                        {
                          "root": "%1$s@%2$s",
                          "algorithms": {
                            "%1$s@%2$s": {"jar_uri": "%3$s"}
                          },
                          "slot_bindings": {}
                        }
                        """.formatted(ALGORITHM_NAME, ALGORITHM_VERSION, algorithmJar.toUri()));
        return composition;
    }

    private record StaticStateSource(String rootSlot, Slot slot) implements ExperimentManagementStateSource {
        @Override
        public AlgorithmWithRevisions getAlgorithm(com.hotvect.api.algodefinition.AlgorithmId id) {
            throw new IllegalArgumentException("No shared algorithm in this fixture: " + id);
        }

        @Override
        public Slot getDefaultVariantAndActiveExperiments(String requestedSlot) {
            if (!rootSlot.equals(requestedSlot)) {
                throw new IllegalArgumentException("Unexpected EMS slot: " + requestedSlot);
            }
            return slot;
        }

        @Override
        public void close() {
        }
    }

    public static final class JsonFixtureDecoderFactory implements RankingExampleDecoderFactory<
            ParityFixtureAlgorithm.SharedContext,
            ParityFixtureAlgorithm.ActionContext,
            Double> {
        @Override
        @SuppressWarnings("removal")
        public RankingExampleDecoder<
                ParityFixtureAlgorithm.SharedContext,
                ParityFixtureAlgorithm.ActionContext,
                Double> apply(Optional<JsonNode> hyperparameter) {
            RankingExampleDecoder<
                    ParityFixtureAlgorithm.SharedContext,
                    ParityFixtureAlgorithm.ActionContext,
                    Double> fixtureDecoder = new ParityFixtureAlgorithm.ExampleDecoderFactory().apply(hyperparameter);
            return input -> fixtureDecoder.apply("fixture|1.0");
        }
    }

    public static final class StrictJsonFixtureDecoderFactory implements RankingExampleDecoderFactory<
            ParityFixtureAlgorithm.SharedContext,
            ParityFixtureAlgorithm.ActionContext,
            Double> {
        @Override
        @SuppressWarnings("removal")
        public RankingExampleDecoder<
                ParityFixtureAlgorithm.SharedContext,
                ParityFixtureAlgorithm.ActionContext,
                Double> apply(Optional<JsonNode> hyperparameter) {
            var fixtureDecoder = new ParityFixtureAlgorithm.ExampleDecoderFactory().apply(hyperparameter);
            return input -> {
                final JsonNode row;
                try {
                    row = new com.fasterxml.jackson.databind.ObjectMapper().readTree(input);
                } catch (com.fasterxml.jackson.core.JsonProcessingException error) {
                    throw new IllegalArgumentException("Invalid fixture JSON", error);
                }
                if (!row.isObject() || row.size() != (row.has("debug") ? 2 : 1)
                        || !"fixture".equals(row.path("payload").asText())) {
                    throw new IllegalArgumentException("Unexpected replay decoder input: " + input);
                }
                return fixtureDecoder.apply("fixture|1.0");
            };
        }
    }

    public static final class CountingRankerFactory implements SimpleRankerFactory<
            ParityFixtureAlgorithm.SharedContext,
            ParityFixtureAlgorithm.ActionContext> {
        private static final AtomicInteger invocations = new AtomicInteger();
        private static final AtomicInteger constructions = new AtomicInteger();
        private static final AtomicReference<ExecutionContext> executionContext = new AtomicReference<>();
        private static final AtomicBoolean localStateStorageAvailable = new AtomicBoolean();

        @Override
        @SuppressWarnings("removal")
        public Ranker<ParityFixtureAlgorithm.SharedContext, ParityFixtureAlgorithm.ActionContext> apply(
                Optional<JsonNode> hyperparameter) {
            throw new AssertionError("Runtime-aware factory method must be used");
        }

        @Override
        public Ranker<ParityFixtureAlgorithm.SharedContext, ParityFixtureAlgorithm.ActionContext> create(
                ExecutionContext observedExecutionContext,
                Optional<LocalStateStorage> localStateStorage,
                Optional<JsonNode> hyperparameter) {
            constructions.incrementAndGet();
            executionContext.set(observedExecutionContext);
            localStateStorageAvailable.set(localStateStorage.isPresent());
            return new CountingRanker();
        }
    }

    private static final class CountingRanker implements Ranker<
            ParityFixtureAlgorithm.SharedContext,
            ParityFixtureAlgorithm.ActionContext> {
        @Override
        public RankingResponse<ParityFixtureAlgorithm.ActionContext> rank(
                RankingRequest<
                        ParityFixtureAlgorithm.SharedContext,
                        ParityFixtureAlgorithm.ActionContext> request) {
            CountingRankerFactory.invocations.incrementAndGet();
            return RankingResponse.newResponse(java.util.stream.IntStream.range(0, request.actions().size())
                    .mapToObj(i -> com.hotvect.api.data.ranking.RankingDecision.builder(
                            request.actions().get(i).actionId(), i, request.actions().get(i).action()).build())
                    .toList());
        }
    }

    public static final class BulkScorerFactory implements SimpleAlgorithmFactory<BulkScorer<
            ParityFixtureAlgorithm.SharedContext,
            ParityFixtureAlgorithm.ActionContext>> {
        @Override
        @SuppressWarnings("removal")
        public BulkScorer<ParityFixtureAlgorithm.SharedContext, ParityFixtureAlgorithm.ActionContext> apply(
                Optional<JsonNode> hyperparameter) {
            return new FixtureBulkScorer();
        }
    }

    private static final class FixtureBulkScorer implements BulkScorer<
            ParityFixtureAlgorithm.SharedContext,
            ParityFixtureAlgorithm.ActionContext> {
        @Override
        public BulkScoreResponse<ParityFixtureAlgorithm.ActionContext> score(
                RankingRequest<
                        ParityFixtureAlgorithm.SharedContext,
                        ParityFixtureAlgorithm.ActionContext> request) {
            List<ScoringDecision<ParityFixtureAlgorithm.ActionContext>> decisions = request.actions().stream()
                    .map(action -> ScoringDecision.of(action.actionId(), action.action(), 1.0))
                    .toList();
            return BulkScoreResponse.of(decisions, FeatureStoreResponseContainer.empty());
        }
    }
}
