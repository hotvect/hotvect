package com.hotvect.onlineutils.serving;

import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;
import com.hotvect.api.algodefinition.HyperparameterizedAlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.api.algodefinition.AlgorithmId;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.google.common.reflect.TypeToken;
import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.AlgorithmInstance;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.common.CompositeAlgorithmFactory;
import com.hotvect.api.algodefinition.outcome.OutcomeGenerationItem;
import com.hotvect.api.algodefinition.outcome.OutcomeGenerator;
import com.hotvect.api.algodefinition.outcome.OutcomeGeneratorContext;
import com.hotvect.api.algodefinition.outcome.OutcomeGeneratorFactory;
import com.hotvect.api.algodefinition.outcome.OutcomeSchema;
import com.hotvect.api.algodefinition.outcome.OutcomeSink;
import com.hotvect.api.algodefinition.ranking.SimpleRankerFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.data.ranking.OfflineRankingRequest;
import com.hotvect.api.algodefinition.state.ReplayableFeatureStateFactory;
import com.hotvect.api.algorithms.Algorithm;
import com.hotvect.api.algorithms.ReplayableFeatureState;
import com.hotvect.api.algorithms.Ranker;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.ranking.RankingResponse;
import com.hotvect.api.data.topk.TopKRequest;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.execution.InputSemantic;
import com.hotvect.utils.AlgorithmDefinitionReader;
import com.hotvect.onlineutils.experimentmanagement.algodownload.ArtifactUriAlgorithmDownloadClient;
import java.io.IOException;
import java.io.InputStream;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.time.Duration;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.jar.JarEntry;
import java.util.jar.JarOutputStream;
import java.util.zip.ZipEntry;
import java.util.zip.ZipOutputStream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import com.hotvect.onlineutils.hotdeploy.ParameterStore;
import org.junit.jupiter.api.io.TempDir;

class FixedCompositionRuntimeTest {
    private static final ObjectMapper OBJECT_MAPPER = new ObjectMapper();

    @TempDir
    Path tempDir;

    @Test
    void bindsFreshRootParametersAndRetainsOnlyItsReachableDependencies() throws Exception {
        Path rootJar = writeJar("trained.jar", Map.of("trained-algorithm-definition.json",
                definition("trained", "2", LeafFactory.class, null)));
        Path policyJar = writeJar("policy.jar", Map.of("policy-algorithm-definition.json",
                definition("policy", "1", SharedFactoryA.class, null)));
        Path parameters = writeParameters(new ParameterFixture("trained", "2", "training_cutoff_time_20000801T000000Z-fresh", "fresh-model"));
        Path composition = writeComposition("old@1", Map.of(
                "old@1", Artifact.parameterless(tempDir.resolve("unavailable-old.jar")),
                "policy@1", Artifact.parameterless(policyJar)),
                Map.of("policy-slot", "policy@1", "old-slot", "old@1"));
        var effective = new AlgorithmDefinitionReader(InputSemantic.OFFLINE).parse(OBJECT_MAPPER.readTree(
                definition("trained", "2", ParameterReadingFactory.class, "{\"policy-slot\":{\"scope\":\"slot\"}}")));

        try (FixedCompositionRuntime runtime = FixedCompositionRuntime.builder()
                .composition(composition)
                .root(new OfflineRoot(effective, rootJar, parameters))
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .scratchDirectory(tempDir.resolve("bound-root"))
                .algorithmParentClassLoader(getClass().getClassLoader())
                .build()) {
            assertEquals("training_cutoff_time_20000801T000000Z-fresh", runtime.runtimeId().algorithm().parameterId());
            assertEquals("fresh-model", tag(runtime.context().algorithmInstance()));
            assertEquals("shared-a", tag(dependencies(runtime.context().algorithmInstance()).asMap().get("policy-slot")));
            assertEquals(2, runtime.canonicalComposition().path("algorithms").size());
            assertFalse(runtime.canonicalComposition().path("slot_bindings").has("old-slot"));
            assertEquals(effective.rawAlgorithmDefinition(), runtime.canonicalComposition().path("root_definition"));
        }
    }

    @Test
    void preparesLeafRootAndRejectsInvocationAfterClose() throws Exception {
        Path rootJar = writeJar(
                "root.jar",
                Map.of("root-algorithm-definition.json", definition("root", "1", LeafFactory.class, null)));
        Path composition = writeComposition(
                "root@1",
                Map.of("root@1", Artifact.parameterless(rootJar)),
                Map.of());

        FixedCompositionRuntime runtime = runtime(composition);
        try {
            assertEquals(
                    "root",
                    runtime.invoke(rankingRequest()).additionalProperties().get("tag"));
            assertEquals("root@1", runtime.runtimeId().algorithm().algorithmId().value());
            assertEquals("root@1", runtime.canonicalComposition().path("root").asText());
            assertThrows(IllegalArgumentException.class,
                    () -> runtime.invoke(new TopKRequest<>("example", Instant.EPOCH, "shared", 10)));
        } finally {
            runtime.close();
        }

        assertThrows(
                IllegalStateException.class,
                () -> runtime.invoke(rankingRequest()));
    }

    @Test
    void appliesEffectiveRootDefinitionBeforeDiscoveringAndBuildingDependencies() throws Exception {
        Path rootJar = writeJar(
                "root.jar",
                Map.of("root-algorithm-definition.json", definition("root", "1", LeafFactory.class, null)));
        Path policyJar = writeJar(
                "policy.jar",
                Map.of("policy-algorithm-definition.json", definition("policy", "1", SharedFactoryA.class, null)));
        Path composition = writeComposition(
                "root@1",
                Map.of("root@1", Artifact.parameterless(rootJar), "policy@1", Artifact.parameterless(policyJar)),
                Map.of("policy-slot", "policy@1"));
        ObjectNode document = (ObjectNode) OBJECT_MAPPER.readTree(composition.toFile());
        JsonNode effectiveDefinition = OBJECT_MAPPER.readTree(definition(
                "root", "1", DependencyFactory.class, "{\"policy-slot\": {\"scope\": \"slot\"}}"));
        document.set("root_definition", effectiveDefinition);
        OBJECT_MAPPER.writeValue(composition.toFile(), document);

        try (FixedCompositionRuntime runtime = runtime(composition)) {
            AlgorithmInstance<?> root = runtime.context().algorithmInstance();
            assertEquals("composite", tag(root));
            assertEquals("shared-a", tag(dependencies(root).asMap().get("policy-slot")));
            assertEquals(effectiveDefinition, root.algorithmDefinition().rawAlgorithmDefinition());
            assertEquals(effectiveDefinition, runtime.canonicalComposition().get("root_definition"));
        }
    }

    @Test
    void rejectsEffectiveDefinitionForAnotherRoot() throws Exception {
        Path rootJar = writeJar(
                "root.jar",
                Map.of("root-algorithm-definition.json", definition("root", "1", LeafFactory.class, null)));
        Path composition = writeComposition("root@1", Map.of("root@1", Artifact.parameterless(rootJar)), Map.of());
        ObjectNode document = (ObjectNode) OBJECT_MAPPER.readTree(composition.toFile());
        document.set("root_definition", OBJECT_MAPPER.readTree(definition("root", "2", LeafFactory.class, null)));
        OBJECT_MAPPER.writeValue(composition.toFile(), document);

        IllegalArgumentException error = assertThrows(
                IllegalArgumentException.class, () -> FixedAlgorithmComposition.read(composition));
        assertTrue(error.getMessage().contains("root_definition must describe root@1"));
    }

    @Test
    void reusesABorrowedContextAndClosesSynchronouslyAtTaskEnd() throws Exception {
        Path rootJar = writeJar(
                "root.jar",
                Map.of("root-algorithm-definition.json", definition(
                        "root", "1", CloseTrackingRankerFactory.class, null)));
        Path composition = writeComposition(
                "root@1",
                Map.of("root@1", Artifact.parameterless(rootJar)),
                Map.of());
        FixedCompositionRuntime runtime = runtime(composition);
        AlgorithmRuntimeContext context = runtime.context();
        CloseTrackingRanker algorithm = (CloseTrackingRanker) context.algorithmInstance().algorithm();
        try (runtime) {
            assertSame(context, runtime.context());
            algorithm.rank(rankingRequest());
            assertEquals(0, algorithm.closeCalls);
        }

        assertEquals(1, algorithm.closeCalls);
        assertSame(Thread.currentThread(), algorithm.closedOn);
        assertThrows(IllegalStateException.class, runtime::context);
        assertThrows(IllegalStateException.class, context::algorithmInstance);
        runtime.close();
        assertEquals(1, algorithm.closeCalls);
    }

    @Test
    void shutdownSurfacesAlgorithmCleanupFailureAndStillReleasesArtifacts() throws Exception {
        Path rootJar = writeJar("root.jar", Map.of(
                "root-algorithm-definition.json", definition("root", "1", FailingCloseFactory.class, null)));
        Path composition = writeComposition("root@1", Map.of("root@1", Artifact.parameterless(rootJar)), Map.of());
        FixedCompositionRuntime runtime = runtime(composition);
        Path scratch = tempDir.resolve("scratch-1");
        List<Path> stagedJars;
        try (var files = Files.list(scratch)) {
            stagedJars = files.filter(path -> path.toString().endsWith(".jar")).toList();
        }
        assertEquals(1, stagedJars.size());

        IllegalStateException failure = assertThrows(IllegalStateException.class, runtime::close);

        assertEquals("algorithm cleanup failed", failure.getMessage());
        assertTrue(stagedJars.stream().noneMatch(Files::exists));
    }

    @Test
    void preparesParameterizedNestedSlotsAsOneFixedGraph() throws Exception {
        Path rootJar = writeJar(
                "root.jar",
                Map.of(
                        "root-algorithm-definition.json",
                        definition(
                                "root",
                                "1",
                                DependencyFactory.class,
                                "{\"policy-slot\": {\"scope\": \"slot\"}}")));
        Path parameterArchive = writeParameters("root", "1", "training_cutoff_time_20000801T000000Z-root-p1");
        Path policyAJar = writeJar(
                "policy-a.jar",
                Map.of(
                        "policy-a-algorithm-definition.json",
                        definition(
                                "policy-a",
                                "1",
                                DependencyFactory.class,
                                "{\"feature-slot\": {\"scope\": \"slot\"}}")));
        Path encoderJar = writeJar(
                "encoder.jar",
                Map.of("encoder-algorithm-definition.json", definition("encoder", "2", LeafFactory.class, null)));
        Path composition = writeComposition(
                "root@1",
                Map.of(
                        "root@1", Artifact.parameterized(rootJar, parameterArchive),
                        "policy-a@1", Artifact.parameterless(policyAJar),
                        "encoder@2", Artifact.parameterless(encoderJar)),
                Map.of(
                        "policy-slot", "policy-a@1",
                        "feature-slot", "encoder@2"));

        try (FixedCompositionRuntime runtime = runtime(composition)) {
            AlgorithmRuntimeContext context = runtime.context();
            JsonNode configuredParameter = runtime.canonicalComposition()
                    .path("algorithms")
                    .path("root@1")
                    .path("parameter");
            assertFalse(configuredParameter.has("id"));
            assertEquals(parameterArchive.toUri().toString(), configuredParameter.path("uri").asText());
            AlgorithmInstance<?> root = context.algorithmInstance();
            assertEquals("training_cutoff_time_20000801T000000Z-root-p1", root.algorithmParameterMetadata().parameterId());
            AlgorithmInstance<?> policyA = dependencies(root).asMap().get("policy-slot");
            assertEquals("policy-a", policyA.algorithmDefinition().algorithmId().algorithmName());

            AlgorithmInstance<?> encoderA = dependencies(policyA).asMap().get("feature-slot");
            assertEquals("encoder@2", encoderA.algorithmDefinition().algorithmId().value());
        }
    }

    @Test
    void resolvesPrivateChildrenAndExplicitlyBoundSharedChildren() throws Exception {
        Path rootJar = writeJar(
                "root-with-packaged-dependencies.jar",
                Map.of(
                        "root-algorithm-definition.json",
                        definition(
                                "root",
                                "1",
                                DependencyFactory.class,
                                "{\"private-child\": {}, \"shared-child@1\": {\"scope\": \"shared\"}}"),
                        "private-child-algorithm-definition.json",
                        definition("private-child", "1", LeafFactory.class, null),
                        "shared-child-algorithm-definition.json",
                        definition("shared-child", "1", LeafFactory.class, null)));
        Path composition = writeComposition(
                "root@1",
                Map.of("root@1", Artifact.parameterless(rootJar), "shared-child@1", Artifact.parameterless(rootJar)),
                Map.of());

        try (FixedCompositionRuntime runtime = runtime(composition)) {
            AlgorithmRuntimeContext context = runtime.context();
            AlgorithmInstance<?> root = context.algorithmInstance();
            assertEquals(
                    List.of("private-child", "shared-child"),
                    dependencies(root).asMap().keySet().stream().toList());
            assertEquals("private-child@1", dependencies(root).asMap().get("private-child")
                    .algorithmDefinition().algorithmId().value());
            assertEquals("shared-child@1", dependencies(root).asMap().get("shared-child")
                    .algorithmDefinition().algorithmId().value());
        }
    }

    @Test
    void sharedParameterArchiveIsSeparateFromParentAndPrivateChildren() throws Exception {
        Path rootJar = writeJar(
                "parameterized-root-with-packaged-dependencies.jar",
                Map.of(
                        "root-algorithm-definition.json",
                        definition(
                                "root",
                                "1",
                                DependencyFactory.class,
                                "{\"private-child\": {}, \"shared-child@1\": {\"scope\": \"shared\"}}"),
                        "private-child-algorithm-definition.json",
                        definition("private-child", "1", ParameterReadingFactory.class, null),
                        "shared-child-algorithm-definition.json",
                        definition("shared-child", "1", ParameterReadingFactory.class, null)));
        Path parameters = writeParameters(
                new ParameterFixture("root", "1", "training_cutoff_time_20000801T000000Z-root-p1", null),
                new ParameterFixture("private-child", "1", "training_cutoff_time_20000801T000000Z-private-p1", "private-model"));
        Path sharedParameters = writeParameters(new ParameterFixture("shared-child", "1", "training_cutoff_time_20000801T000000Z-shared-p1", "shared-model"));
        Path composition = writeComposition(
                "root@1",
                Map.of("root@1", Artifact.parameterized(rootJar, parameters),
                        "shared-child@1", Artifact.parameterized(rootJar, sharedParameters)),
                Map.of());

        try (FixedCompositionRuntime runtime = runtime(composition)) {
            AlgorithmRuntimeContext context = runtime.context();
            AlgorithmInstance<?> root = context.algorithmInstance();
            assertEquals("training_cutoff_time_20000801T000000Z-root-p1", root.algorithmParameterMetadata().parameterId());
            AlgorithmInstance<?> privateChild = dependencies(root).asMap().get("private-child");
            assertEquals("training_cutoff_time_20000801T000000Z-private-p1", privateChild.algorithmParameterMetadata().parameterId());
            assertEquals("private-model", tag(privateChild));
            AlgorithmInstance<?> sharedChild = dependencies(root).asMap().get("shared-child");
            assertEquals("training_cutoff_time_20000801T000000Z-shared-p1", sharedChild.algorithmParameterMetadata().parameterId());
            assertEquals("shared-model", tag(sharedChild));
        }
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void reconstructsSharedParameterHistoryOnceForOfflineRows(boolean preparedHistory) throws Exception {
        Instant midnight = Instant.parse("2000-09-22T00:00:00Z");
        Instant quarter = midnight.plus(Duration.ofMinutes(15));
        Path rootJar = writeJar(
                "history-root.jar",
                Map.of("history-root-algorithm-definition.json", definition(
                        "history-root",
                        "1",
                        HistoryRootFactory.class,
                        "{\"state@1\":{\"scope\":\"shared\"}}")));
        String stateDefinition = """
                {"algorithm_name":"state","algorithm_version":"1",
                 "algorithm_factory_classname":"%s",
                 "source_data":{"events":{"window":"PT15M","lag":"PT0S","partition_duration":"PT15M","uri":"s3://bucket/events/"}},
                 "parameter_updates":{"snapshot_interval":"P1D","patch_interval":"PT15M"}}
                """.formatted(HistoryValueFactory.class.getName());
        Path stateJar = writeJar(
                "history-state.jar",
                Map.of("state-algorithm-definition.json", stateDefinition));
        Path parameterRoot = tempDir.resolve("history-parameters");
        Path snapshot = writeStateArtifact(
                parameterRoot, stateDefinition, "training_cutoff_time_20000922T000000Z-snapshot", "snapshot", null, midnight, midnight.plusSeconds(1), "10");
        writeStateArtifact(
                parameterRoot, stateDefinition, "training_cutoff_time_20000922T001500Z-patch-a", "patch", midnight, quarter, quarter.plusSeconds(1), "2");
        writeStateArtifact(
                parameterRoot, stateDefinition, "training_cutoff_time_20000922T001500Z-patch-b", "patch", midnight, quarter, quarter.plusSeconds(2), "2");
        Path composition = writeComposition(
                "history-root@1",
                Map.of(
                        "history-root@1", Artifact.parameterless(rootJar),
                        "state@1", Artifact.parameterized(stateJar, snapshot)),
                Map.of());

        if (preparedHistory) {
            ObjectNode document = (ObjectNode) OBJECT_MAPPER.readTree(composition.toFile());
            var revisions = document.putObject("parameter_revisions").putArray("state@1");
            var parsed = new AlgorithmDefinitionReader(InputSemantic.OFFLINE).parse(OBJECT_MAPPER.readTree(stateDefinition));
            Path downloads = Files.createDirectories(tempDir.resolve("downloaded-artifacts"));
            try (var files = Files.walk(parameterRoot)) {
                for (Path archive : files.filter(path -> path.toString().endsWith(".zip")).toList()) {
                    var artifact = ParameterStore.inspect(archive, parsed);
                    Path staged = Files.copy(archive, downloads.resolve("staged-" + archive.getFileName()));
                    var revision = revisions.addObject();
                    revision.put("algorithm_parameter_id", artifact.parameterId());
                    revision.put("training_cutoff_time", artifact.trainingCutoffTime().toString());
                    revision.put("artifact_type", artifact.metadata().artifactType() == com.hotvect.onlineutils.hotdeploy.ParameterArtifactType.SNAPSHOT ? "snapshot" : "patch");
                    artifact.metadata().baseTrainingCutoffTime().ifPresent(base -> revision.put("base_training_cutoff_time", base.toString()));
                    revision.put("absolute_s3_path", staged.toUri().toString());
                    if (archive.equals(snapshot)) {
                        ((ObjectNode) document.path("algorithms").path("state@1").path("parameter")).put("uri", staged.toUri().toString());
                    }
                    Files.delete(archive);
                }
            }
            OBJECT_MAPPER.writeValue(composition.toFile(), document);
        }
        try (FixedCompositionRuntime runtime = runtime(composition)) {
            if (!preparedHistory) {
                Files.delete(snapshot);
                assertEquals("10", historyValue(runtime, Map.of("parameter_id", "training_cutoff_time_20000922T000000Z-snapshot")));
                assertEquals("12", historyValue(runtime, Map.of("parameter_id", "training_cutoff_time_20000922T001500Z-patch-a")));
            } else {
                assertEquals("10", historyValue(runtime, Map.of("parameter_id", "training_cutoff_time_20000922T001500Z-patch-a",
                        "request_time", quarter.plusSeconds(299).toString())));
            }
            assertEquals("10", historyValue(runtime, Map.of("request_time", quarter.plusSeconds(299).toString())));
            assertEquals("12", historyValue(runtime, Map.of(
                    "request_time", quarter.plus(Duration.ofMinutes(5)).toString())));
            assertThrows(IllegalArgumentException.class,
                    () -> historyValue(runtime, Map.of("parameter_id", "missing")));
        }
    }

    @Test
    void buildsOutcomeGeneratorWithSharedReplayableFeatureStateHistory() throws Exception {
        Instant midnight = Instant.parse("2000-09-22T00:00:00Z");
        Instant quarter = Instant.parse("2000-09-22T00:15:00Z");
        String outcomeDefinition = """
                {"algorithm_name":"history-outcome","algorithm_version":"1",
                 "outcome_generator_factory_classname":"%s",
                 "outcome_generator_parameters":{"multiplier":2},
                 "dependencies":{"state@1":{"scope":"shared"}}}
                """.formatted(HistoryOutcomeGeneratorFactory.class.getName());
        Path outcomeJar = writeJar(
                "history-outcome.jar",
                Map.of("history-outcome-algorithm-definition.json", outcomeDefinition));
        String stateDefinition = """
                {"algorithm_name":"state","algorithm_version":"1",
                 "algorithm_factory_classname":"%s",
                 "source_data":{"events":{"window":"PT15M","lag":"PT0S","partition_duration":"PT15M","uri":"s3://bucket/events/"}},
                 "parameter_updates":{"snapshot_interval":"P1D","patch_interval":"PT15M"}}
                """.formatted(HistoryValueFactory.class.getName());
        Path stateJar = writeJar(
                "history-outcome-state.jar",
                Map.of("state-algorithm-definition.json", stateDefinition));
        Path parameterRoot = tempDir.resolve("outcome-history-parameters");
        Path snapshot = writeStateArtifact(
                parameterRoot, stateDefinition, "training_cutoff_time_20000922T000000Z-snapshot", "snapshot", null, midnight, midnight.plusSeconds(1), "10");
        writeStateArtifact(
                parameterRoot, stateDefinition, "training_cutoff_time_20000922T001500Z-patch", "patch", midnight, quarter, quarter.plusSeconds(1), "3");
        Path composition = writeComposition(
                "history-outcome@1",
                Map.of(
                        "history-outcome@1", Artifact.parameterless(outcomeJar),
                        "state@1", Artifact.parameterized(stateJar, snapshot)),
                Map.of());

        try (FixedCompositionRuntime runtime = FixedCompositionRuntime.builder()
                .composition(composition)
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .scratchDirectory(Files.createDirectory(tempDir.resolve("scratch-" + scratchSequence.incrementAndGet())))
                .algorithmParentClassLoader(getClass().getClassLoader())
                .buildOutcomeGenerator()) {
            OutcomeGenerator<OfflineRankingRequest<String, String>, Integer> generator = runtime.outcomeGenerator();
            OfflineRankingRequest<String, String> early = OfflineRankingRequest.ofAvailableActions(
                    "ex-1", "q", List.of(), FeatureStoreResponseContainer.empty(), Map.of(),
                    quarter.plusSeconds(60), null);
            OfflineRankingRequest<String, String> later = OfflineRankingRequest.ofAvailableActions(
                    "ex-2", "q", List.of(), FeatureStoreResponseContainer.empty(), Map.of(),
                    quarter.plus(Duration.ofMinutes(6)), null);
            Map<String, Integer> written = new LinkedHashMap<>();
            Map<String, Object> metadata = generator.generate(
                    List.of(
                            new OutcomeGenerationItem<>(early, List.of("a")),
                            new OutcomeGenerationItem<>(later, List.of("b"))).stream(),
                    (exampleId, actionId, outcome) -> written.put(exampleId + ":" + actionId, outcome));
            assertEquals(Map.of("ex-1:a", 20, "ex-2:b", 26), written);
            assertEquals(2, metadata.get("items"));
        }
    }

    @Test
    void rejectsMissingUnusedAndCyclicCompositionConfiguration() throws Exception {
        Path rootWithSlot = writeJar(
                "root-with-slot.jar",
                Map.of(
                        "root-algorithm-definition.json",
                        definition(
                                "root",
                                "1",
                                DependencyFactory.class,
                                "{\"children-slot\": {\"scope\": \"slot\"}}")));
        Path childWithSameSlot = writeJar(
                "child-with-same-slot.jar",
                Map.of(
                        "child-algorithm-definition.json",
                        definition(
                                "child",
                                "1",
                                DependencyFactory.class,
                                "{\"children-slot\": {\"scope\": \"slot\"}}")));
        Path childLeaf = writeJar(
                "child.jar",
                Map.of("child-algorithm-definition.json", definition("child", "1", LeafFactory.class, null)));
        Path leaf = writeJar(
                "unused.jar",
                Map.of("unused-algorithm-definition.json", definition("unused", "1", LeafFactory.class, null)));

        Path missingBinding = writeComposition(
                "root@1",
                Map.of("root@1", Artifact.parameterless(rootWithSlot)),
                Map.of());
        IllegalArgumentException missing = assertThrows(IllegalArgumentException.class, () -> runtime(missingBinding));
        assertTrue(missing.getMessage().contains("does not bind slot children-slot"));

        Path unusedAlgorithm = writeComposition(
                "root@1",
                Map.of(
                        "root@1", Artifact.parameterless(rootWithSlot),
                        "child@1", Artifact.parameterless(childLeaf),
                        "unused@1", Artifact.parameterless(leaf)),
                Map.of("children-slot", "child@1"));
        IllegalArgumentException unreachableAlgorithm =
                assertThrows(IllegalArgumentException.class, () -> runtime(unusedAlgorithm));
        assertTrue(unreachableAlgorithm.getMessage().contains("not reachable from root"));
        assertTrue(unreachableAlgorithm.getMessage().contains("unused@1"));

        Path unusedBinding = writeComposition(
                "unused@1",
                Map.of("unused@1", Artifact.parameterless(leaf)),
                Map.of("unused-slot", "unused@1"));
        IllegalArgumentException unreachableBinding =
                assertThrows(IllegalArgumentException.class, () -> runtime(unusedBinding));
        assertTrue(unreachableBinding.getMessage().contains("slot bindings are not reachable"));

        Path cycle = writeComposition(
                "root@1",
                Map.of(
                        "root@1", Artifact.parameterless(rootWithSlot),
                        "child@1", Artifact.parameterless(childWithSameSlot)),
                Map.of("children-slot", "child@1"));
        IllegalArgumentException cyclic = assertThrows(IllegalArgumentException.class, () -> runtime(cycle));
        assertTrue(cyclic.getMessage().contains("Cyclic fixed composition slot dependency"));
    }

    @Test
    void leavesAnOptionalSlotAbsentUnlessTheCompositionBindsIt() throws Exception {
        String optionalSlot = "{\"policy-slot\": {\"scope\": \"slot\", \"optional\": true}}";
        Path root = writeJar(
                "root.jar",
                Map.of("root-algorithm-definition.json",
                        definition("root", "1", DependencyFactory.class, optionalSlot)));
        Path policy = writeJar(
                "policy.jar",
                Map.of("policy-algorithm-definition.json", definition("policy", "1", SharedFactoryA.class, null)));
        TypeToken<Ranker<String, String>> rankerType = new TypeToken<>() { };

        Path unbound = writeComposition("root@1", Map.of("root@1", Artifact.parameterless(root)), Map.of());
        try (FixedCompositionRuntime runtime = runtime(unbound)) {
            AlgorithmDependencies dependencies = dependencies(runtime.context().algorithmInstance());
            assertEquals(Optional.empty(), dependencies.optional("policy-slot", rankerType));
            assertFalse(runtime.canonicalComposition().path("slot_bindings").has("policy-slot"));
        }

        Path bound = writeComposition(
                "root@1",
                Map.of("root@1", Artifact.parameterless(root), "policy@1", Artifact.parameterless(policy)),
                Map.of("policy-slot", "policy@1"));
        try (FixedCompositionRuntime runtime = runtime(bound)) {
            AlgorithmDependencies dependencies = dependencies(runtime.context().algorithmInstance());
            assertEquals(
                    "shared-a",
                    ((TaggedRanker) dependencies.optional("policy-slot", rankerType).orElseThrow()).tag());
        }

        Path unusedPolicy = writeComposition(
                "root@1",
                Map.of("root@1", Artifact.parameterless(root), "policy@1", Artifact.parameterless(policy)),
                Map.of());
        IllegalArgumentException unreachable =
                assertThrows(IllegalArgumentException.class, () -> runtime(unusedPolicy));
        assertTrue(unreachable.getMessage().contains("not reachable from root"));
    }

    @Test
    void stillRequiresASlotThatAnyReachableDeclarationMarksRequired() throws Exception {
        Path root = writeJar(
                "root.jar",
                Map.of(
                        "root-algorithm-definition.json",
                        definition(
                                "root", "1", DependencyFactory.class,
                                "{\"policy-slot\": {\"scope\": \"slot\", \"optional\": true}, \"child\": {}}"),
                        "child-algorithm-definition.json",
                        definition("child", "1", DependencyFactory.class, "{\"policy-slot\": {\"scope\": \"slot\"}}")));
        Path composition = writeComposition(
                "root@1", Map.of("root@1", Artifact.parameterless(root)), Map.of());

        IllegalArgumentException missing = assertThrows(IllegalArgumentException.class, () -> runtime(composition));
        assertTrue(missing.getMessage().contains("does not bind slot policy-slot"));
    }

    @Test
    void rejectsWrongArtifactIdentityAndSharesExplicitChildOffline() throws Exception {
        Path wrongIdentityJar = writeJar(
                "wrong-identity.jar",
                Map.of("root-algorithm-definition.json", definition("root", "2", LeafFactory.class, null)));
        Path wrongIdentity = writeComposition(
                "root@1",
                Map.of("root@1", Artifact.parameterless(wrongIdentityJar)),
                Map.of());
        IllegalStateException identityFailure = assertThrows(IllegalStateException.class, () -> runtime(wrongIdentity));
        assertTrue(identityFailure.getMessage().contains("JAR contains root@2 but the configured selection is root@1"));

        Path rootJar = writeJar(
                "root-with-slot.jar",
                Map.of(
                        "root-algorithm-definition.json",
                        definition(
                                "root",
                                "1",
                                DependencyFactory.class,
                                "{\"first-slot\": {\"scope\": \"slot\"}, "
                                        + "\"second-slot\": {\"scope\": \"slot\"}}")));
        Path first = writeJar(
                "first.jar",
                Map.of(
                        "first-algorithm-definition.json",
                        definition(
                                "first",
                                "1",
                                DependencyFactory.class,
                                "{\"shared@1\": {\"scope\": \"shared\"}}"),
                        "shared-algorithm-definition.json",
                        definition("shared", "1", SharedFactoryA.class, null)));
        Path second = writeJar(
                "second.jar",
                Map.of(
                        "second-algorithm-definition.json",
                        definition(
                                "second",
                                "1",
                                DependencyFactory.class,
                                "{\"shared@1\": {\"scope\": \"shared\"}}"),
                        "shared-algorithm-definition.json",
                        definition("shared", "1", SharedFactoryB.class, null)));
        Path composition = writeComposition(
                "root@1",
                Map.of(
                        "root@1", Artifact.parameterless(rootJar),
                        "first@1", Artifact.parameterless(first),
                        "second@1", Artifact.parameterless(second),
                        "shared@1", Artifact.parameterless(first)),
                Map.of(
                        "first-slot", "first@1",
                        "second-slot", "second@1"));
        try (FixedCompositionRuntime runtime = runtime(composition)) {
            AlgorithmRuntimeContext context = runtime.context();
            AlgorithmInstance<?> root = context.algorithmInstance();
            AlgorithmInstance<?> firstShared = dependencies(
                    dependencies(root).asMap().get("first-slot")).asMap().get("shared");
            AlgorithmInstance<?> secondShared = dependencies(
                    dependencies(root).asMap().get("second-slot")).asMap().get("shared");
            assertSame(firstShared, secondShared);
            assertEquals("shared-a", tag(firstShared));
            assertEquals("shared-a", tag(secondShared));
        }
    }

    @Test
    void rejectsDuplicateCatalogKeysAndPluralSlotBindings() throws Exception {
        Path rootJar = writeJar(
                "root.jar",
                Map.of("root-algorithm-definition.json", definition("root", "1", LeafFactory.class, null)));
        String rootUri = rootJar.toUri().toString();

        Path duplicateCatalogKey = tempDir.resolve("duplicate-catalog.json");
        Files.writeString(
                duplicateCatalogKey,
                """
                {
                  "root": "root@1",
                  "algorithms": {
                    "root@1": {"jar_uri": "%s"},
                    "root@1": {"jar_uri": "%s"}
                  },
                  "slot_bindings": {}
                }
                """.formatted(rootUri, rootUri));
        assertThrows(IOException.class, () -> FixedAlgorithmComposition.read(duplicateCatalogKey));

        Path pluralBinding = tempDir.resolve("plural-binding.json");
        Files.writeString(
                pluralBinding,
                """
                {
                  "root": "root@1",
                  "algorithms": {"root@1": {"jar_uri": "%s"}},
                  "slot_bindings": {"slot": ["root@1"]}
                }
                """.formatted(rootUri));
        assertThrows(IOException.class, () -> FixedAlgorithmComposition.read(pluralBinding));
    }

    @Test
    void rejectsUnknownAndTrailingCompositionContent() throws Exception {
        Path rootJar = writeJar(
                "root.jar",
                Map.of("root-algorithm-definition.json", definition("root", "1", LeafFactory.class, null)));
        String rootUri = rootJar.toUri().toString();

        Path unknownField = tempDir.resolve("unknown-field.json");
        Files.writeString(
                unknownField,
                """
                {
                  "root": "root@1",
                  "algorithms": {"root@1": {"jar_uri": "%s"}},
                  "slot_bindings": {},
                  "unexpected": true
                }
                """.formatted(rootUri));
        assertThrows(IOException.class, () -> FixedAlgorithmComposition.read(unknownField));

        Path trailingDocument = tempDir.resolve("trailing-document.json");
        Files.writeString(
                trailingDocument,
                """
                {"root":"root@1","algorithms":{"root@1":{"jar_uri":"%s"}},"slot_bindings":{}}
                {"not":"part of the composition"}
                """.formatted(rootUri));
        assertThrows(IOException.class, () -> FixedAlgorithmComposition.read(trailingDocument));
    }

    private FixedCompositionRuntime runtime(Path composition) throws Exception {
        return FixedCompositionRuntime.builder()
                .composition(composition)
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .scratchDirectory(Files.createDirectory(tempDir.resolve("scratch-" + scratchSequence.incrementAndGet())))
                .algorithmParentClassLoader(getClass().getClassLoader())
                .build();
    }

    private final AtomicInteger scratchSequence = new AtomicInteger();

    private Path writeComposition(
            String root,
            Map<String, Artifact> algorithms,
            Map<String, String> slotBindings) throws IOException {
        ObjectNode document = OBJECT_MAPPER.createObjectNode();
        document.put("root", root);
        ObjectNode catalog = document.putObject("algorithms");
        algorithms.forEach((id, artifact) -> {
            ObjectNode entry = catalog.putObject(id);
            entry.put("jar_uri", artifact.jar().toUri().toString());
            if (artifact.parameterArchive() != null) {
                ObjectNode parameter = entry.putObject("parameter");
                parameter.put("uri", artifact.parameterArchive().toUri().toString());
            }
        });
        ObjectNode bindings = document.putObject("slot_bindings");
        slotBindings.forEach(bindings::put);
        Path composition = tempDir.resolve("composition-" + compositionSequence.incrementAndGet() + ".json");
        OBJECT_MAPPER.writeValue(composition.toFile(), document);
        return composition;
    }

    private final AtomicInteger compositionSequence = new AtomicInteger();

    private Path writeJar(String name, Map<String, String> definitions) throws IOException {
        Path jar = tempDir.resolve(name);
        try (JarOutputStream output = new JarOutputStream(Files.newOutputStream(jar))) {
            for (Map.Entry<String, String> definition : definitions.entrySet()) {
                output.putNextEntry(new JarEntry(definition.getKey()));
                output.write(definition.getValue().getBytes(StandardCharsets.UTF_8));
                output.closeEntry();
            }
        }
        return jar;
    }

    private Path writeParameters(String algorithmName, String algorithmVersion, String parameterId) throws IOException {
        return writeParameters(new ParameterFixture(algorithmName, algorithmVersion, parameterId, null));
    }

    private Path writeParameters(ParameterFixture... fixtures) throws IOException {
        Path parameters = tempDir.resolve(fixtures[0].algorithmName() + "-" + fixtures[0].parameterId() + ".zip");
        try (ZipOutputStream output = new ZipOutputStream(Files.newOutputStream(parameters))) {
            for (ParameterFixture fixture : fixtures) {
                output.putNextEntry(new ZipEntry(fixture.algorithmName() + "/algorithm-parameters.json"));
                output.write("""
                        {"algorithm_name":"%s","algorithm_version":"%s",\
                        "parameter_id":"%s","ran_at":"%s","training_cutoff_time":"2000-08-01T00:00:00Z"}
                        """.formatted(
                                fixture.algorithmName(),
                                fixture.algorithmVersion(),
                                fixture.parameterId(),
                                Instant.parse("2000-08-01T00:00:00Z"))
                        .getBytes(StandardCharsets.UTF_8));
                output.closeEntry();
                if (fixture.model() != null) {
                    output.putNextEntry(new ZipEntry(fixture.algorithmName() + "/model.txt"));
                    output.write(fixture.model().getBytes(StandardCharsets.UTF_8));
                    output.closeEntry();
                }
            }
        }
        return parameters;
    }

    private Path writeStateArtifact(
            Path root,
            String definition,
            String id,
            String kind,
            Instant base,
            Instant target,
            Instant ranAt,
            String value) throws Exception {
        ObjectNode metadata = OBJECT_MAPPER.createObjectNode()
                .put("algorithm_name", "state")
                .put("algorithm_version", "1")
                .put("parameter_id", id)
                .put("artifact_type", kind)
                .put("training_cutoff_time", target.toString())
                .put("ran_at", ranAt.toString());
        if (base != null) metadata.put("base_training_cutoff_time", base.toString());
        metadata.set("algorithm_definition", OBJECT_MAPPER.readTree(definition));
        metadata.putObject("inputs")
                .putObject("events")
                .put("source_uri", "s3://bucket/events/")
                .putArray("partitions")
                .addObject().put("label", target.minusSeconds(900).toString());
        String suffix = kind.equals("snapshot") ? "-snapshot.zip" : "-patch.zip";
        Path archive = root.resolve("state/1/" + id + "/" + id + suffix);
        Files.createDirectories(archive.getParent());
        try (ZipOutputStream output = new ZipOutputStream(Files.newOutputStream(archive))) {
            output.putNextEntry(new ZipEntry("state/algorithm-parameters.json"));
            output.write(OBJECT_MAPPER.writeValueAsBytes(metadata));
            output.closeEntry();
            output.putNextEntry(new ZipEntry("state/value.txt"));
            output.write(value.getBytes(StandardCharsets.UTF_8));
            output.closeEntry();
        }
        return archive;
    }

    private static String historyValue(FixedCompositionRuntime runtime, Map<String, Object> selection) {
        Instant time = selection.containsKey("request_time") ? Instant.parse((String) selection.get("request_time")) : null;
        AlgorithmRuntimeId recorded = selection.containsKey("parameter_id")
                ? AlgorithmRuntimeId.leaf(new ParameterizedAlgorithmId(
                        new HyperparameterizedAlgorithmId(new AlgorithmId("state", "1"), null),
                        (String) selection.get("parameter_id"))) : null;
        RankingRequest<String, String> request = OfflineRankingRequest.ofAvailableActions(
                "example", "shared", List.of(), FeatureStoreResponseContainer.empty(), Map.of(),
                time, recorded);
        return (String) runtime.invoke(request).additionalProperties().get("state");
    }

    private static String definition(String name, String version, Class<?> factory, String dependencies) {
        String dependencyField = dependencies == null ? "" : ",\"dependencies\":" + dependencies;
        return """
                {"algorithm_name":"%s","algorithm_version":"%s",\
                "algorithm_factory_classname":"%s"%s}
                """.formatted(name, version, factory.getName(), dependencyField);
    }

    private static String tag(AlgorithmInstance<?> instance) {
        return ((TaggedRanker) instance.algorithm()).tag();
    }

    private static RankingRequest<String, String> rankingRequest() {
        return RankingRequest.ofAvailableActions("example", "shared", List.of());
    }

    private static AlgorithmDependencies dependencies(AlgorithmInstance<?> instance) {
        return ((TaggedRanker) instance.algorithm()).dependencies();
    }

    private record Artifact(Path jar, Path parameterArchive) {
        private static Artifact parameterless(Path jar) {
            return new Artifact(jar, null);
        }

        private static Artifact parameterized(Path jar, Path parameterArchive) {
            return new Artifact(jar, parameterArchive);
        }
    }

    private record ParameterFixture(
            String algorithmName,
            String algorithmVersion,
            String parameterId,
            String model) {
    }

    public static final class LeafFactory implements SimpleRankerFactory<String, String> {
        @Override
        @SuppressWarnings("removal")
        public Ranker<String, String> apply(Optional<JsonNode> hyperparameter) {
            return new TaggedRanker("root", AlgorithmDependencies.empty());
        }
    }

    public static final class DependencyFactory implements CompositeAlgorithmFactory<Ranker<String, String>> {
        @Override
        public Ranker<String, String> create(
                ExecutionContext executionContext,
                Optional<LocalStateStorage> localStateStorage,
                Optional<JsonNode> hyperparameters,
                Map<String, InputStream> parameters,
                AlgorithmDependencies dependencies) {
            return new TaggedRanker("composite", dependencies);
        }
    }

    public static final class ParameterReadingFactory implements CompositeAlgorithmFactory<Ranker<String, String>> {
        @Override
        public Ranker<String, String> create(
                ExecutionContext executionContext,
                Optional<LocalStateStorage> localStateStorage,
                Optional<JsonNode> hyperparameters,
                Map<String, InputStream> parameters,
                AlgorithmDependencies dependencies) {
            try {
                InputStream model = Objects.requireNonNull(parameters.get("model.txt"), "model.txt is required");
                return new TaggedRanker(
                        new String(model.readAllBytes(), StandardCharsets.UTF_8),
                        dependencies);
            } catch (IOException error) {
                throw new RuntimeException(error);
            }
        }
    }

    public static final class SharedFactoryA implements SimpleRankerFactory<String, String> {
        @Override
        @SuppressWarnings("removal")
        public Ranker<String, String> apply(Optional<JsonNode> hyperparameter) {
            return new TaggedRanker("shared-a", AlgorithmDependencies.empty());
        }
    }

    public static final class SharedFactoryB implements SimpleRankerFactory<String, String> {
        @Override
        @SuppressWarnings("removal")
        public Ranker<String, String> apply(Optional<JsonNode> hyperparameter) {
            return new TaggedRanker("shared-b", AlgorithmDependencies.empty());
        }
    }

    public static final class HistoryRootFactory implements CompositeAlgorithmFactory<Ranker<String, String>> {
        @Override
        public Ranker<String, String> create(
                ExecutionContext executionContext,
                Optional<LocalStateStorage> localStateStorage,
                Optional<JsonNode> hyperparameters,
                Map<String, InputStream> parameters,
                AlgorithmDependencies dependencies) {
            ReplayableFeatureState<ValueView> state = dependencies.only("state", new TypeToken<ReplayableFeatureState<ValueView>>() {});
            return request -> RankingResponse.newResponse(
                    List.of(), Map.of("state", Integer.toString(state.forRequest(request).value())));
        }
    }

    public static final class HistoryOutcomeGeneratorFactory
            implements OutcomeGeneratorFactory<OfflineRankingRequest<String, String>, Integer> {
        private static final OutcomeSchema<Integer> SCHEMA = OutcomeSchema.<Integer>builder()
                .intField("value", false, v -> v)
                .build(r -> r.getInt("value"));

        @Override
        public OutcomeSchema<Integer> schema() {
            return SCHEMA;
        }

        @Override
        public OutcomeGenerator<OfflineRankingRequest<String, String>, Integer> create(OutcomeGeneratorContext context) {
            int multiplier = ((Number) context.parameters().getOrDefault("multiplier", 1)).intValue();
            ReplayableFeatureState<ValueView> state =
                    context.dependencies().only("state", new TypeToken<ReplayableFeatureState<ValueView>>() {});
            return (items, sink) -> {
                AtomicInteger count = new AtomicInteger();
                items.forEach(item -> {
                    count.incrementAndGet();
                    int stateValue = state.forRequest(item.request()).value();
                    for (String actionId : item.actionIds()) {
                        sink.write(item.exampleId(), actionId, stateValue * multiplier);
                    }
                });
                return Map.of("items", count.get());
            };
        }
    }

    public static final class HistoryValueFactory
            implements ReplayableFeatureStateFactory<ValueView> {
        @Override
        public ValueAlgorithm create(AlgorithmParameterMetadata snapshotMetadata, ExecutionContext context,
                Optional<LocalStateStorage> storage, Map<String, InputStream> snapshotInputs,
                Optional<JsonNode> hyperparameters) {
            return new ValueAlgorithm(read(snapshotInputs));
        }

        @Override
        public ValueAlgorithm createPatched(
                ValueView previous, AlgorithmParameterMetadata previousMetadata,
                AlgorithmParameterMetadata targetMetadata,
                ExecutionContext executionContext,
                Optional<LocalStateStorage> localStateStorage,
                Map<String, InputStream> patchInputs,
                Optional<JsonNode> hyperparameters) {
            return new ValueAlgorithm(previous.value() + read(patchInputs));
        }

        private static int read(Map<String, InputStream> parameters) {
            try {
                return Integer.parseInt(new String(
                        parameters.get("value.txt").readAllBytes(), StandardCharsets.UTF_8));
            } catch (IOException error) {
                throw new RuntimeException(error);
            }
        }
    }

    public interface ValueView {
        int value();
    }

    public static final class ValueAlgorithm implements ValueView {
        private final int value;


        private ValueAlgorithm(int value) {
            this.value = value;
        }

        @Override
        public int value() {
            return value;
        }
    }

    public static final class FailingCloseFactory implements SimpleRankerFactory<String, String> {
        @Override
        @SuppressWarnings("removal")
        public Ranker<String, String> apply(Optional<JsonNode> hyperparameter) {
            return new Ranker<>() {
                @Override
                public RankingResponse<String> rank(RankingRequest<String, String> request) {
                    return RankingResponse.newResponse(List.of());
                }

                @Override
                public void close() {
                    throw new IllegalStateException("algorithm cleanup failed");
                }
            };
        }
    }

    public static final class CloseTrackingRankerFactory implements SimpleRankerFactory<String, String> {
        @Override
        @SuppressWarnings("removal")
        public Ranker<String, String> apply(Optional<JsonNode> hyperparameter) {
            return new CloseTrackingRanker();
        }
    }

    private static final class CloseTrackingRanker implements Ranker<String, String> {
        private int closeCalls;
        private Thread closedOn;

        @Override
        public RankingResponse<String> rank(RankingRequest<String, String> request) {
            return RankingResponse.newResponse(List.of());
        }

        @Override
        public void close() {
            closeCalls++;
            closedOn = Thread.currentThread();
        }
    }

    public record TaggedRanker(
            String tag,
            AlgorithmDependencies dependencies) implements Ranker<String, String> {
        @Override
        public RankingResponse<String> rank(RankingRequest<String, String> request) {
            return RankingResponse.newResponse(List.of(), Map.of("tag", tag));
        }
    }
}
