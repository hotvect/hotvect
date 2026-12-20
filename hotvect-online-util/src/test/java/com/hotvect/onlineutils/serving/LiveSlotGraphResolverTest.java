package com.hotvect.onlineutils.serving;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertDoesNotThrow;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.google.common.hash.Hashing;
import com.google.common.reflect.TypeToken;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmInstance;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.HyperparameterizedAlgorithmId;
import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;
import com.hotvect.api.algodefinition.common.CompositeAlgorithmFactory;
import com.hotvect.api.algodefinition.ranking.SimpleRankerFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algodefinition.state.ReplayableFeatureStateFactory;
import com.hotvect.api.algodefinition.topk.SimpleTopKFactory;
import com.hotvect.api.algorithms.Ranker;
import com.hotvect.api.algorithms.ReplayableFeatureState;
import com.hotvect.api.algorithms.TopK;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.ranking.RankingResponse;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.data.topk.InteractiveSearchResponse;
import com.hotvect.api.data.topk.SearchSuggestions;
import com.hotvect.api.data.topk.TopKRequest;
import com.hotvect.api.data.topk.TopKResponse;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.execution.InputSemantic;
import com.hotvect.onlineutils.experimentmanagement.algodownload.AlgorithmDownloader;
import com.hotvect.onlineutils.experimentmanagement.algodownload.DownloadedAlgorithmArtifact;
import com.hotvect.onlineutils.experimentmanagement.algodownload.DownloadedAlgorithmArtifacts;
import com.hotvect.onlineutils.experimentmanagement.SlotNotFoundException;
import com.hotvect.onlineutils.experimentmanagement.algodownload.ParameterArtifactMirror;
import com.hotvect.onlineutils.experimentmanagement.algodownload.ParameterArtifactMirrorFixtures;
import com.hotvect.onlineutils.experimentmanagement.httpclient.ExperimentManagementServiceClient;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmMetadata;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmWithRevisions;
import com.hotvect.onlineutils.experimentmanagement.models.ParameterRevision;
import com.hotvect.onlineutils.experimentmanagement.models.Experiment;
import com.hotvect.onlineutils.experimentmanagement.models.Shard;
import com.hotvect.onlineutils.experimentmanagement.models.Slot;
import com.hotvect.onlineutils.experimentmanagement.models.UserForcedAssignment;
import com.hotvect.onlineutils.experimentmanagement.models.Variant;
import com.hotvect.onlineutils.hotdeploy.AlgorithmArtifactProvider;
import com.hotvect.onlineutils.hotdeploy.AlgorithmGraph;
import com.hotvect.onlineutils.hotdeploy.AlgorithmGraphDependencies;
import com.hotvect.onlineutils.hotdeploy.AlgorithmInstanceFactory;
import com.hotvect.onlineutils.hotdeploy.SharedNodeInterner;
import java.io.File;
import java.io.IOException;
import java.io.InputStream;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Duration;
import java.time.Instant;
import java.util.Arrays;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import java.util.jar.JarEntry;
import java.util.jar.JarOutputStream;
import java.util.zip.ZipEntry;
import java.util.zip.ZipOutputStream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

class LiveSlotGraphResolverTest {
    private static final ObjectMapper JSON = new ObjectMapper();

    @TempDir
    Path tempDir;

    @Test
    void discoversSharedChildWithoutAnyChildSlotAndRetainsSnapshotWhenLookupFails() throws Exception {
        AlgorithmMetadata root = metadata("shared-root");
        AlgorithmMetadata child = metadata("bridge");
        Map<AlgorithmMetadata, Map<String, String>> definitions = Map.of(
                root, Map.of("shared-root-algorithm-definition.json", definition("shared-root", RootFactory.class,
                        "\"dependencies\":{\"bridge@1\":{\"scope\":\"shared\"}}")),
                child, Map.of("bridge-algorithm-definition.json", definition("bridge", ChildFactory.class, null)));
        MutableEmsClient client = new MutableEmsClient(Map.of("root-slot", rootSlot(root)));
        client.algorithms.put(child.algorithmId(), child);
        AlgorithmRepository repository = repository(new DefinitionBackedDownloader(tempDir, definitions));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")), repository, client, Duration.ofMinutes(1));
        try {
            resolver.refreshNow();
            assertTrue(resolver.status().ready());
            assertEquals(List.of("root-slot"), client.requestedSlots());
            assertEquals(List.of(child.algorithmId()), client.requestedAlgorithms);
            long generation = resolver.status().generation();
            client.algorithms.clear();
            assertThrows(IOException.class, resolver::refreshNow);
            assertEquals(generation, resolver.status().generation());
            assertTrue(invokeRanker(resolver, "root-slot", "search", "customer").result());
        } finally {
            close(resolver, repository, client);
        }
    }

    @Test
    void activatesOnlyRegisteredTargetsRetriesGapsAndRetainsInflightGraphs() throws Exception {
        IncrementalStateFactory.reset();
        Instant midnight = Instant.parse("2000-09-22T00:00:00Z");
        Instant quarter = midnight.plusSeconds(900);
        Instant half = quarter.plusSeconds(900);
        Path parameterRoot = tempDir.resolve("published");
        String stateDefinition = incrementalStateDefinition();
        Path snapshot = writeStateArtifact(
                parameterRoot, stateDefinition, "training_cutoff_time_20000922T000000Z-snapshot", "snapshot", null, midnight, "1");

        AlgorithmMetadata firstRoot = metadata("incremental-root-a");
        AlgorithmMetadata secondRoot = metadata("incremental-root-b");
        AlgorithmMetadata state = new AlgorithmMetadata(
                "state",
                "1",
                "training_cutoff_time_20000922T000000Z-snapshot",
                "s3://test/state.jar",
                snapshot.toUri().toString());
        Map<AlgorithmMetadata, Map<String, String>> definitions = Map.of(
                firstRoot, Map.of(
                        "incremental-root-a-algorithm-definition.json",
                        definition(
                                "incremental-root-a",
                                IncrementalRootFactory.class,
                                "\"dependencies\":{\"state@1\":{\"scope\":\"shared\"}}")),
                secondRoot, Map.of(
                        "incremental-root-b-algorithm-definition.json",
                        definition(
                                "incremental-root-b",
                                IncrementalRootFactory.class,
                                "\"dependencies\":{\"state@1\":{\"scope\":\"shared\"}}")),
                state, Map.of("state-algorithm-definition.json", stateDefinition));
        MutableEmsClient client = new MutableEmsClient(Map.of(
                "root-a", rootSlot(firstRoot),
                "root-b", rootSlot(secondRoot)));
        client.s3Parameters = true;
        client.register(state, snapshot, "snapshot", midnight, null, true);
        DefinitionBackedDownloader downloader = new DefinitionBackedDownloader(tempDir, definitions);
        Path staging = tempDir.resolve("staged-parameters");
        AlgorithmRepository repository = new AlgorithmRepository(
                downloader, ParameterArtifactMirrorFixtures.localS3(staging), null, AlgorithmDependencies.empty());
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of(
                        "root-a", servingSlot("root-a", "search"),
                        "root-b", servingSlot("root-b", "homepage")),
                repository,
                client,
                Duration.ofMinutes(1));
        ExecutorService executor = Executors.newSingleThreadExecutor();
        try {
            resolver.refreshNow();
            assertEquals("1", invokeState(resolver, "root-a", "search"));
            assertEquals("1", invokeState(resolver, "root-b", "homepage"));
            assertEquals(2, downloader.graphLoadCount());
            assertEquals(1, IncrementalStateFactory.snapshotConstructions());
            assertNoDownloads(staging);

            CountDownLatch invocationStarted = new CountDownLatch(1);
            CountDownLatch releaseInvocation = new CountDownLatch(1);
            Future<String> held = executor.submit(() -> resolver.invoke(
                            servingSlot("root-a", "search"),
                            "held-customer",
                            (Ranker<String, String> ranker) -> {
                                invocationStarted.countDown();
                                try {
                                    if (!releaseInvocation.await(10, TimeUnit.SECONDS)) {
                                        throw new IllegalStateException("Timed out waiting to release held invocation");
                                    }
                                } catch (InterruptedException error) {
                                    Thread.currentThread().interrupt();
                                    throw new IllegalStateException("Held invocation was interrupted", error);
                                }
                                return stateValue(ranker);
                            })
                    .result());
            assertTrue(invocationStarted.await(10, TimeUnit.SECONDS));

            Path quarterPatch = writeStateArtifact(parameterRoot, stateDefinition, "training_cutoff_time_20000922T001500Z-patch-1", "patch", midnight, quarter, "2");
            resolver.refreshNow();
            assertEquals("1", invokeState(resolver, "root-a", "search"));
            client.register(state, quarterPatch, "patch", quarter, midnight, true);
            resolver.refreshNow();
            assertEquals("2", invokeState(resolver, "root-a", "search"));
            assertEquals("2", invokeState(resolver, "root-b", "homepage"));
            assertEquals(4, downloader.graphLoadCount());
            assertEquals(1, IncrementalStateFactory.patchApplications());
            assertNoDownloads(staging);
            releaseInvocation.countDown();
            assertEquals("1", held.get(10, TimeUnit.SECONDS));

            // The later target may register before its predecessor. Keep serving and retry the same target.
            Instant threeQuarters = half.plusSeconds(900);
            Path orphan = writeStateArtifact(parameterRoot, stateDefinition, "training_cutoff_time_20000922T004500Z-orphan", "patch", half, threeQuarters, "4");
            client.register(state, orphan, "patch", threeQuarters, half, true);
            long activeGeneration = resolver.status().generation();
            assertThrows(IllegalArgumentException.class, resolver::refreshNow);
            assertEquals(activeGeneration, resolver.status().generation());
            assertEquals("2", invokeState(resolver, "root-a", "search"));
            Path missing = writeStateArtifact(parameterRoot, stateDefinition, "training_cutoff_time_20000922T003000Z-late", "patch", quarter, half, "3");
            client.register(state, missing, "patch", half, quarter, false);
            byte[] retainedSnapshot = Files.readAllBytes(snapshot);
            Files.delete(snapshot); // A warm state does not need to reread its expired bootstrap.
            resolver.refreshNow();
            assertEquals("4", invokeState(resolver, "root-a", "search"));
            assertEquals(1, IncrementalStateFactory.snapshotConstructions());

            // A fresh runtime reconstructs the same pinned patch from the registered snapshot and chain.
            var coldRepository = new AlgorithmRepository(
                    new DefinitionBackedDownloader(tempDir.resolve("cold"), definitions),
                    ParameterArtifactMirrorFixtures.localS3(tempDir.resolve("cold-staging")),
                    null, AlgorithmDependencies.empty());
            var cold = new LiveSlotGraphResolver(Map.of("root-a", servingSlot("root-a", "search")),
                    coldRepository, client, Duration.ofMinutes(1));
            try {
                assertThrows(java.io.UncheckedIOException.class, cold::refreshNow);
                Files.write(snapshot, retainedSnapshot);
                cold.refreshNow();
                assertEquals("4", invokeState(cold, "root-a", "search"));
            } finally {
                cold.close();
                coldRepository.close();
            }

            Instant hour = threeQuarters.plusSeconds(900);
            Path bad = writeStateArtifact(parameterRoot, stateDefinition, "training_cutoff_time_20000922T010000Z-bad", "patch", threeQuarters, hour, "broken");
            client.register(state, bad, "patch", hour, threeQuarters, true);
            activeGeneration = resolver.status().generation();
            assertThrows(NumberFormatException.class, resolver::refreshNow);
            assertNoDownloads(staging);
            assertEquals(activeGeneration, resolver.status().generation());
            assertEquals("4", invokeState(resolver, "root-a", "search"));
            assertEquals("4", invokeState(resolver, "root-b", "homepage"));

            Path healed = writeStateArtifact(parameterRoot, stateDefinition, "training_cutoff_time_20000922T011500Z-healed", "snapshot", null, hour.plusSeconds(900), "6");
            client.register(state, healed, "snapshot", hour.plusSeconds(900), null, true);
            resolver.refreshNow();
            assertEquals("6", invokeState(resolver, "root-a", "search"));
            Path lateSnapshot = writeStateArtifact(parameterRoot, stateDefinition, "training_cutoff_time_20000922T003000Z-snapshot", "snapshot", null, half, "3");
            client.register(state, lateSnapshot, "snapshot", half, null, false);
            int constructions = IncrementalStateFactory.snapshotConstructions();
            resolver.refreshNow();
            assertEquals("6", invokeState(resolver, "root-a", "search"));
            assertEquals(constructions, IncrementalStateFactory.snapshotConstructions());

            // An expired, unused transition must not block a newer complete bootstrap.
            Instant ninety = midnight.plusSeconds(5400);
            Instant bootstrapTime = midnight.plusSeconds(6300);
            Instant twoHours = midnight.plusSeconds(7200);
            Path expired = writeStateArtifact(parameterRoot, stateDefinition, "training_cutoff_time_20000922T013000Z-expired", "patch", hour.plusSeconds(900), ninety, "7");
            client.register(state, expired, "patch", ninety, hour.plusSeconds(900), false);
            Files.delete(expired);
            Path bootstrap = writeStateArtifact(parameterRoot, stateDefinition, "training_cutoff_time_20000922T014500Z-bootstrap", "snapshot", null, bootstrapTime, "7");
            client.register(state, bootstrap, "snapshot", bootstrapTime, null, false);
            Path target = writeStateArtifact(parameterRoot, stateDefinition, "training_cutoff_time_20000922T020000Z-target", "patch", bootstrapTime, twoHours, "8");
            client.register(state, target, "patch", twoHours, bootstrapTime, true);
            resolver.refreshNow();
            assertEquals("8", invokeState(resolver, "root-a", "search"));
        } finally {
            executor.shutdownNow();
            close(resolver, repository, client);
        }
    }

    @Test
    void pinsColdStartupAndRefreshToTheCapturedParameterInventory() throws Exception {
        Instant start = Instant.parse("2000-09-22T00:00:00Z");
        String stateDefinition = incrementalStateDefinition();
        Path parameters = tempDir.resolve("race-parameters");
        Path first = writeStateArtifact(parameters, stateDefinition, "training_cutoff_time_20000922T000000Z-first",
                "snapshot", null, start, "1");
        Path second = writeStateArtifact(parameters, stateDefinition, "training_cutoff_time_20000922T001500Z-second",
                "snapshot", null, start.plusSeconds(900), "2");
        Path third = writeStateArtifact(parameters, stateDefinition, "training_cutoff_time_20000922T003000Z-third",
                "snapshot", null, start.plusSeconds(1800), "3");
        AlgorithmMetadata root = metadata("race-root");
        AlgorithmMetadata state = new AlgorithmMetadata("state", "1", first.getParent().getFileName().toString(),
                "s3://test/state.jar", first.toUri().toString());
        var definitions = Map.of(
                root, Map.of("race-root-algorithm-definition.json", definition("race-root", IncrementalRootFactory.class,
                        "\"dependencies\":{\"state@1\":{\"scope\":\"shared\"}}")),
                state, Map.of("state-algorithm-definition.json", stateDefinition));
        MutableEmsClient client = new MutableEmsClient(Map.of("root", rootSlot(root)));
        client.register(state, first, "snapshot", start, null, true);
        try (var repository = repository(new DefinitionBackedDownloader(tempDir, definitions));
             var resolver = new LiveSlotGraphResolver(Map.of("root", servingSlot("root", "search")),
                     repository, client, Duration.ofMinutes(1))) {
            client.afterAlgorithmRead = () -> client.register(state, second, "snapshot", start.plusSeconds(900), null, true);
            resolver.refreshNow();
            assertEquals("1", invokeState(resolver, "root", "search"));

            client.afterAlgorithmRead = () -> client.register(state, third, "snapshot", start.plusSeconds(1800), null, true);
            resolver.refreshNow();
            assertEquals("2", invokeState(resolver, "root", "search"));
            resolver.refreshNow();
            assertEquals("3", invokeState(resolver, "root", "search"));
        } finally {
            client.close();
        }
    }

    @Test
    void rejectsSubMillisecondRefreshPeriodDuringConstruction() throws Exception {
        ArtifactFixture artifacts = artifacts();
        DefinitionBackedDownloader downloader = new DefinitionBackedDownloader(tempDir, artifacts.definitions());
        MutableEmsClient emsClient = multiRootEmsClient(artifacts);
        AlgorithmRepository repository = repository(downloader);

        try {
            IllegalArgumentException error = assertThrows(
                    IllegalArgumentException.class,
                    () -> new LiveSlotGraphResolver(
                            Map.of(
                                    "root-slot", servingSlot("root-slot", "search"),
                                    "other-root", servingSlot("other-root", "homepage")),
                            repository,
                            emsClient,
                            Duration.ofNanos(999_999)));

            assertEquals("refreshPeriod must be at least one millisecond", error.getMessage());
            assertTrue(emsClient.requestedSlots().isEmpty());
            assertEquals(0, downloader.graphLoadCount());
        } finally {
            try {
                repository.close();
            } finally {
                emsClient.close();
            }
        }
    }

    @Test
    void invokingUnpreparedResolverSignalsIllegalStateException() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = multiRootEmsClient(artifacts);
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = multiRootResolver(repository, emsClient);

        try {
            IllegalStateException error = assertThrows(
                    IllegalStateException.class,
                    () -> invokeRanker(resolver, "root-slot", "search", "customer-1"));

            assertEquals("Serving runtime is not ready or is closed", error.getMessage());
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void discoversNestedSlotsAndPublishesAllConfiguredRootsAsOneGeneration() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = multiRootEmsClient(artifacts);
        DefinitionBackedDownloader downloader = new DefinitionBackedDownloader(tempDir, artifacts.definitions());
        AlgorithmRepository repository = repository(downloader);
        LiveSlotGraphResolver resolver = multiRootResolver(repository, emsClient);

        try {
            resolver.refreshNow();

            ServingRuntimeStatus status = resolver.status();
            assertTrue(status.ready());
            assertEquals(1, status.generation());
            assertEquals(Set.of("other-root", "policy-slot", "root-slot"), status.assignments().keySet());
            assertTrue(status.assignments().get("root-slot").configuredRoot());
            assertTrue(status.assignments().get("other-root").configuredRoot());
            assertFalse(status.assignments().get("policy-slot").configuredRoot());
            assertEquals(Set.of("other-root", "root-slot", "policy-slot"), Set.copyOf(emsClient.requestedSlots()));

            int graphLoadCount = downloader.graphLoadCount();
            resolver.refreshNow();

            assertEquals(graphLoadCount, downloader.graphLoadCount());
            assertEquals(status.generation() + 1, resolver.status().generation());
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void failedNestedEmsReadRetainsThePreviousCompleteGeneration() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = multiRootEmsClient(artifacts);
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = multiRootResolver(repository, emsClient);

        try {
            resolver.refreshNow();
            ServingRuntimeStatus active = resolver.status();
            emsClient.failSlot("policy-slot");

            assertThrows(IOException.class, resolver::refreshNow);

            ServingRuntimeStatus rejected = resolver.status();
            assertEquals(active.generation(), rejected.generation());
            assertEquals(active.activatedAt(), rejected.activatedAt());
            assertEquals(active.assignments(), rejected.assignments());
            assertNotNull(rejected.lastFailure());
            assertEquals("EMS read failed", rejected.lastFailure().summary());
            assertTrue(invokeRanker(resolver, "root-slot", "search", "customer-1").result());
            assertTrue(invokeRanker(resolver, "other-root", "homepage", "customer-1").result());
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void failedGraphPreparationRetainsThePreviousCompleteGeneration() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = multiRootEmsClient(artifacts);
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = multiRootResolver(repository, emsClient);

        try {
            resolver.refreshNow();
            ServingRuntimeStatus active = resolver.status();
            emsClient.setSlot(
                    "root-slot",
                    rootSlot(metadata("missing-root")));

            assertThrows(RuntimeException.class, resolver::refreshNow);

            ServingRuntimeStatus rejected = resolver.status();
            assertEquals(active.generation(), rejected.generation());
            assertEquals(active.activatedAt(), rejected.activatedAt());
            assertEquals(active.assignments(), rejected.assignments());
            assertNotNull(rejected.lastFailure());
            assertEquals("Snapshot validation failed", rejected.lastFailure().summary());
            assertTrue(invokeRanker(resolver, "root-slot", "search", "customer-1").result());
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void contractMismatchRejectsRefreshAndRetainsThePreviousGeneration() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = new MutableEmsClient(Map.of(
                "root-slot", rootSlot(artifacts.root()),
                "policy-slot", policySlot(artifacts.childA())));
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")),
                repository,
                emsClient,
                Duration.ofMinutes(1));

        try {
            resolver.refreshNow();
            ServingRuntimeStatus active = resolver.status();
            emsClient.setSlot("root-slot", rootSlot(artifacts.badRoot()));

            IllegalArgumentException failure = assertThrows(
                    IllegalArgumentException.class,
                    resolver::refreshNow);

            assertTrue(failure.getMessage().contains("is incompatible with serving slot root-slot"));
            ServingRuntimeStatus rejected = resolver.status();
            assertEquals(active.generation(), rejected.generation());
            assertEquals(active.activatedAt(), rejected.activatedAt());
            assertEquals(active.assignments(), rejected.assignments());
            assertNotNull(rejected.lastFailure());
            assertEquals("Snapshot validation failed", rejected.lastFailure().summary());
            assertTrue(invokeRanker(resolver, "root-slot", "search", "customer-1").result());
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void allows64CompleteCompositionsForOneRoot() throws Exception {
        WideFixture fixture = wideFixture(1, 6);
        DefinitionBackedDownloader downloader = new DefinitionBackedDownloader(tempDir, fixture.definitions());
        MutableEmsClient emsClient = new MutableEmsClient(fixture.emsSlots());
        AlgorithmRepository repository = repository(downloader);
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                fixture.servingSlots(),
                repository,
                emsClient,
                Duration.ofMinutes(1));

        try {
            resolver.refreshNow();

            assertTrue(resolver.status().ready());
            assertTrue(invokeRanker(resolver, "root-0", "touchpoint-0", "customer-1").result());
            assertEquals(66, downloader.graphLoadCount());
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void rejectsMoreThan64CompleteCompositionsForOneRootBeforeGraphConstruction() throws Exception {
        WideFixture fixture = wideFixture(1, 7);
        DefinitionBackedDownloader downloader = new DefinitionBackedDownloader(tempDir, fixture.definitions());
        MutableEmsClient emsClient = new MutableEmsClient(fixture.emsSlots());
        AlgorithmRepository repository = repository(downloader);
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                fixture.servingSlots(),
                repository,
                emsClient,
                Duration.ofMinutes(1));

        try {
            IllegalArgumentException failure = assertThrows(IllegalArgumentException.class, resolver::refreshNow);

            assertTrue(failure.getMessage().contains("root-0 exceeds the limit of 64"));
            assertTrue(failure.getMessage().contains("at least 65 observed"));
            assertTrue(failure.getMessage().contains("policy-0=2"));
            assertEquals(0, downloader.graphLoadCount());
            assertFalse(resolver.status().ready());
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void rejectsMoreThan256RuntimeCompositionsBeforeGraphConstruction() throws Exception {
        WideFixture fixture = wideFixture(5, 6);
        DefinitionBackedDownloader downloader = new DefinitionBackedDownloader(tempDir, fixture.definitions());
        MutableEmsClient emsClient = new MutableEmsClient(fixture.emsSlots());
        AlgorithmRepository repository = repository(downloader);
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                fixture.servingSlots(),
                repository,
                emsClient,
                Duration.ofMinutes(1));

        try {
            IllegalArgumentException failure = assertThrows(IllegalArgumentException.class, resolver::refreshNow);

            assertTrue(failure.getMessage().contains("exceeds the limit of 256 complete root compositions"));
            assertTrue(failure.getMessage().contains("at least 320 observed"));
            assertTrue(failure.getMessage().contains("root-4=64"));
            assertEquals(0, downloader.graphLoadCount());
            assertFalse(resolver.status().ready());
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void manualRefreshReplacesTheCompleteGraphInOneGeneration() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = multiRootEmsClient(artifacts);
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = multiRootResolver(repository, emsClient);

        try {
            resolver.refreshNow();
            ServingRuntimeStatus first = resolver.status();
            emsClient.clearRequestedSlots();
            emsClient.setSlot("root-slot", rootSlot(2, artifacts.root()));

            resolver.refreshNow();

            ServingRuntimeStatus second = resolver.status();
            assertEquals(first.generation() + 1, second.generation());
            assertEquals("2", second.assignments().get("root-slot").defaultVariantId());
            assertEquals(Set.of("other-root", "root-slot", "policy-slot"), Set.copyOf(emsClient.requestedSlots()));
            assertEquals(
                    "2",
                    rootVariantId(invokeRanker(resolver, "root-slot", "search", "customer-1")));
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void refreshBuildDoesNotBlockInvocationAndPublishesOnlyTheCompleteCandidate() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = multiRootEmsClient(artifacts);
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = multiRootResolver(repository, emsClient);
        ExecutorService executor = Executors.newFixedThreadPool(2);

        try {
            resolver.refreshNow();
            emsClient.setSlot("root-slot", rootSlot(2, artifacts.root()));
            emsClient.blockNextRead("root-slot");

            Future<?> refresh = executor.submit(() -> {
                resolver.refreshNow();
                return null;
            });
            assertTrue(emsClient.awaitBlockedRead());

            Future<AlgorithmExecution<Boolean>> invocation = executor.submit(
                    () -> invokeRanker(resolver, "root-slot", "search", "customer-1"));
            try {
                assertEquals("1", rootVariantId(invocation.get(1, TimeUnit.SECONDS)));
            } finally {
                emsClient.releaseBlockedRead();
            }

            refresh.get(10, TimeUnit.SECONDS);
            assertEquals(
                    "2",
                    rootVariantId(invokeRanker(resolver, "root-slot", "search", "customer-1")));
        } finally {
            executor.shutdownNow();
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void concurrentRefreshFailsFastWithoutInterruptingTheActiveRefresh() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = multiRootEmsClient(artifacts);
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = multiRootResolver(repository, emsClient);
        ExecutorService executor = Executors.newSingleThreadExecutor();

        try {
            resolver.refreshNow();
            emsClient.blockNextRead("root-slot");
            Future<?> activeRefresh = executor.submit(() -> {
                resolver.refreshNow();
                return null;
            });
            assertTrue(emsClient.awaitBlockedRead());

            IllegalStateException failure = assertThrows(IllegalStateException.class, resolver::refreshNow);
            assertEquals("A live serving graph refresh is already in progress", failure.getMessage());

            emsClient.releaseBlockedRead();
            activeRefresh.get(10, TimeUnit.SECONDS);
            assertEquals(2, resolver.status().generation());
        } finally {
            emsClient.releaseBlockedRead();
            executor.shutdownNow();
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void refreshCannotPublishAfterShutdownStarts() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = multiRootEmsClient(artifacts);
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = multiRootResolver(repository, emsClient);
        ExecutorService executor = Executors.newFixedThreadPool(2);

        try {
            resolver.startAsync().awaitRunning();
            emsClient.setSlot("root-slot", rootSlot(2, artifacts.root()));
            emsClient.blockNextRead("root-slot");
            Future<?> refresh = executor.submit(() -> {
                resolver.refreshNow();
                return null;
            });
            assertTrue(emsClient.awaitBlockedRead());

            Future<?> shutdown = executor.submit(() -> {
                resolver.close();
                return null;
            });
            awaitNotReady(resolver);
            assertFalse(shutdown.isDone());

            emsClient.releaseBlockedRead();
            ExecutionException refreshFailure = assertThrows(
                    ExecutionException.class,
                    () -> refresh.get(10, TimeUnit.SECONDS));
            assertEquals("Live serving graph resolver is closed", refreshFailure.getCause().getMessage());
            shutdown.get(10, TimeUnit.SECONDS);
            assertFalse(resolver.status().ready());
            assertThrows(
                    IllegalStateException.class,
                    () -> invokeRanker(resolver, "root-slot", "search", "customer-1"));
        } finally {
            emsClient.releaseBlockedRead();
            executor.shutdownNow();
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void retiredGraphCleanupRunsOutsideRefreshAndRequestThreads() throws Exception {
        ArtifactFixture artifacts = artifacts();
        AlgorithmMetadata retiringRoot = metadata("retiring-root");
        Map<AlgorithmMetadata, Map<String, String>> definitions = new LinkedHashMap<>(artifacts.definitions());
        definitions.put(retiringRoot, Map.of(
                "retiring-root-algorithm-definition.json",
                definition("retiring-root", BlockingCloseRankerFactory.class, null)));
        MutableEmsClient emsClient = new MutableEmsClient(Map.of("root-slot", rootSlot(retiringRoot)));
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, Map.copyOf(definitions)));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")),
                repository,
                emsClient,
                Duration.ofMinutes(1));
        ExecutorService executor = Executors.newSingleThreadExecutor();

        try {
            BlockingCloseRanker.prepareClose();
            resolver.refreshNow();
            emsClient.setSlot("root-slot", rootSlot(2, artifacts.childA()));
            resolver.refreshNow();

            assertTrue(BlockingCloseRanker.awaitClose());

            Future<AlgorithmExecution<Boolean>> invocation = executor.submit(
                    () -> invokeRanker(resolver, "root-slot", "search", "customer-1"));
            try {
                assertEquals("2", rootVariantId(invocation.get(1, TimeUnit.SECONDS)));
                Future<?> shutdown = executor.submit(() -> {
                    resolver.close();
                    return null;
                });
                awaitNotReady(resolver);
                assertThrows(TimeoutException.class, () -> shutdown.get(100, TimeUnit.MILLISECONDS));
                BlockingCloseRanker.releaseClose();
                shutdown.get(10, TimeUnit.SECONDS);
            } finally {
                BlockingCloseRanker.releaseClose();
            }
        } finally {
            BlockingCloseRanker.releaseClose();
            executor.shutdownNow();
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void inFlightInvocationKeepsItsRetiredGenerationReachable() throws Exception {
        ArtifactFixture artifacts = artifacts();
        AlgorithmMetadata retiringRoot = metadata("retiring-root");
        Map<AlgorithmMetadata, Map<String, String>> definitions = new LinkedHashMap<>(artifacts.definitions());
        definitions.put(retiringRoot, Map.of(
                "retiring-root-algorithm-definition.json",
                definition("retiring-root", BlockingCloseRankerFactory.class, null)));
        MutableEmsClient emsClient = new MutableEmsClient(Map.of("root-slot", rootSlot(retiringRoot)));
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, Map.copyOf(definitions)));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")),
                repository,
                emsClient,
                Duration.ofMinutes(1));
        ExecutorService executor = Executors.newFixedThreadPool(2);
        CountDownLatch invocationStarted = new CountDownLatch(1);
        CountDownLatch invocationRelease = new CountDownLatch(1);

        try {
            BlockingCloseRanker.prepareClose();
            resolver.refreshNow();
            Future<AlgorithmExecution<Boolean>> invocation = executor.submit(() -> resolver.invoke(
                    servingSlot("root-slot", "search"),
                    "customer-1",
                    (Ranker<String, String> ranker) -> {
                        invocationStarted.countDown();
                        try {
                            if (!invocationRelease.await(10, TimeUnit.SECONDS)) {
                                throw new IllegalStateException("Timed out waiting to release invocation");
                            }
                        } catch (InterruptedException error) {
                            Thread.currentThread().interrupt();
                            throw new IllegalStateException("Interrupted while blocking invocation", error);
                        }
                        return true;
                    }));
            assertTrue(invocationStarted.await(10, TimeUnit.SECONDS));

            emsClient.setSlot("root-slot", rootSlot(2, artifacts.childA()));
            resolver.refreshNow();

            assertFalse(BlockingCloseRanker.awaitClose(200, TimeUnit.MILLISECONDS));
            Future<?> shutdown = executor.submit(() -> {
                resolver.close();
                return null;
            });
            awaitNotReady(resolver);
            assertThrows(TimeoutException.class, () -> shutdown.get(100, TimeUnit.MILLISECONDS));
            invocationRelease.countDown();
            assertTrue(invocation.get(10, TimeUnit.SECONDS).result());
            assertTrue(BlockingCloseRanker.awaitClose());
            assertThrows(TimeoutException.class, () -> shutdown.get(100, TimeUnit.MILLISECONDS));
            BlockingCloseRanker.releaseClose();
            shutdown.get(10, TimeUnit.SECONDS);
        } finally {
            invocationRelease.countDown();
            BlockingCloseRanker.releaseClose();
            executor.shutdownNow();
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void repositoryLockDoesNotBlockPredictionOrTheLastRetiredInvocation() throws Exception {
        ArtifactFixture artifacts = artifacts();
        AlgorithmMetadata retiringRoot = metadata("retiring-root");
        Map<AlgorithmMetadata, Map<String, String>> definitions = new LinkedHashMap<>(artifacts.definitions());
        definitions.put(retiringRoot, Map.of(
                "retiring-root-algorithm-definition.json",
                definition("retiring-root", BlockingCloseRankerFactory.class, null)));
        MutableEmsClient emsClient = new MutableEmsClient(Map.of("root-slot", rootSlot(retiringRoot)));
        AlgorithmRepository repository = repository(new DefinitionBackedDownloader(tempDir, definitions));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")),
                repository,
                emsClient,
                Duration.ofMinutes(1));
        ExecutorService executor = Executors.newFixedThreadPool(2);
        CountDownLatch invocationStarted = new CountDownLatch(1);
        CountDownLatch invocationRelease = new CountDownLatch(1);
        RankingRequest<String, String> request = RankingRequest.ofAvailableActions("test", "shared", List.of());

        try {
            BlockingCloseRanker.prepareClose();
            resolver.refreshNow();
            Future<AlgorithmExecution<RankingResponse<String>>> retiredInvocation = executor.submit(() -> resolver.invoke(
                    servingSlot("root-slot", "search"),
                    "customer-1",
                    (Ranker<String, String> ranker) -> {
                        invocationStarted.countDown();
                        try {
                            assertTrue(invocationRelease.await(10, TimeUnit.SECONDS));
                        } catch (InterruptedException error) {
                            Thread.currentThread().interrupt();
                            throw new IllegalStateException(error);
                        }
                        return ranker.rank(request);
                    }));
            assertTrue(invocationStarted.await(10, TimeUnit.SECONDS));

            emsClient.setSlot("root-slot", rootSlot(2, artifacts.childA()));
            resolver.refreshNow();

            var lockField = AlgorithmRepository.class.getDeclaredField("lifecycleLock");
            lockField.setAccessible(true);
            synchronized (lockField.get(repository)) {
                // Both request threads must finish while background ownership bookkeeping is blocked.
                invocationRelease.countDown();
                AlgorithmExecution<RankingResponse<String>> old = retiredInvocation.get(1, TimeUnit.SECONDS);
                assertEquals("1", rootVariantId(old));
                assertTrue(old.result().decisions().isEmpty());

                Future<AlgorithmExecution<RankingResponse<String>>> currentInvocation = executor.submit(
                        () -> resolver.invoke(
                                servingSlot("root-slot", "search"),
                                "customer-2",
                                (Ranker<String, String> ranker) -> ranker.rank(request)));
                AlgorithmExecution<RankingResponse<String>> current = currentInvocation.get(1, TimeUnit.SECONDS);
                assertEquals("2", rootVariantId(current));
                assertTrue(current.result().decisions().isEmpty());
                assertFalse(BlockingCloseRanker.awaitClose(100, TimeUnit.MILLISECONDS));
            }
            assertTrue(BlockingCloseRanker.awaitClose());
        } finally {
            invocationRelease.countDown();
            BlockingCloseRanker.releaseClose();
            executor.shutdownNow();
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void statusContainsOnlyOperationalMetadata() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = multiRootEmsClient(artifacts);
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = multiRootResolver(repository, emsClient);

        try {
            resolver.refreshNow();

            ServingRuntimeStatus status = resolver.status();
            Set<String> fields = Arrays.stream(ServingRuntimeStatus.class.getRecordComponents())
                    .map(component -> component.getName())
                    .collect(java.util.stream.Collectors.toSet());
            assertEquals(
                    Set.of(
                            "ready",
                            "generation",
                            "activatedAt",
                            "lastPreparationDuration",
                            "assignments",
                            "lastFailure"),
                    fields);
            assertFalse(status.toString().contains("classLoader"));
            assertFalse(status.toString().contains("artifactPath"));
            assertFalse(status.toString().contains("runtimeInstance"));
            assertFalse(status.toString().contains("dependency"));
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void pendingSuggestionsKeepTheirRetiredGenerationReachableUntilTheyComplete() throws Exception {
        ArtifactFixture artifacts = artifacts();
        AlgorithmMetadata retiringRoot = metadata("retiring-root");
        Map<AlgorithmMetadata, Map<String, String>> definitions = new LinkedHashMap<>(artifacts.definitions());
        definitions.put(retiringRoot, Map.of(
                "retiring-root-algorithm-definition.json",
                definition("retiring-root", BlockingCloseRankerFactory.class, null)));
        MutableEmsClient emsClient = new MutableEmsClient(Map.of("root-slot", rootSlot(retiringRoot)));
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, Map.copyOf(definitions)));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")),
                repository,
                emsClient,
                Duration.ofMinutes(1));
        CompletableFuture<SearchSuggestions> pending = new CompletableFuture<>();
        try {
            BlockingCloseRanker.prepareClose();
            resolver.refreshNow();
            resolver.invoke(
                    servingSlot("root-slot", "search"),
                    "customer-1",
                    (Ranker<String, String> ranker) -> InteractiveSearchResponse.<String>newResponse(
                            List.of(), 0, List.of(), pending, Map.of(), FeatureStoreResponseContainer.empty(), Map.of()));

            emsClient.setSlot("root-slot", rootSlot(2, artifacts.childA()));
            resolver.refreshNow();

            assertFalse(BlockingCloseRanker.awaitClose(200, TimeUnit.MILLISECONDS));
            pending.complete(new SearchSuggestions(List.of(), Map.of()));
            assertTrue(BlockingCloseRanker.awaitClose());
            BlockingCloseRanker.releaseClose();
        } finally {
            pending.complete(new SearchSuggestions(List.of(), Map.of()));
            BlockingCloseRanker.releaseClose();
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void failedInvocationDoesNotKeepARetiredCandidateReachable() throws Exception {
        ArtifactFixture artifacts = artifacts();
        AlgorithmMetadata retiringRoot = metadata("retiring-root");
        Map<AlgorithmMetadata, Map<String, String>> definitions = new LinkedHashMap<>(artifacts.definitions());
        definitions.put(retiringRoot, Map.of(
                "retiring-root-algorithm-definition.json",
                definition("retiring-root", BlockingCloseRankerFactory.class, null)));
        MutableEmsClient emsClient = new MutableEmsClient(Map.of("root-slot", rootSlot(retiringRoot)));
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, Map.copyOf(definitions)));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")),
                repository,
                emsClient,
                Duration.ofMinutes(1));
        try {
            BlockingCloseRanker.prepareClose();
            resolver.refreshNow();
            IllegalStateException invocationFailure = assertThrows(
                    IllegalStateException.class,
                    () -> resolver.invoke(
                            servingSlot("root-slot", "search"),
                            "customer-1",
                            (Ranker<String, String> ranker) -> {
                                throw new IllegalStateException("invocation failed");
                            }));
            assertEquals("invocation failed", invocationFailure.getMessage());

            emsClient.setSlot("root-slot", rootSlot(2, artifacts.childA()));
            resolver.refreshNow();
            assertTrue(BlockingCloseRanker.awaitClose());
            BlockingCloseRanker.releaseClose();
        } finally {
            BlockingCloseRanker.releaseClose();
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void cleanupFailureWithdrawsTheActiveGenerationAndSurfacesItsCause() throws Exception {
        ArtifactFixture artifacts = artifacts();
        AlgorithmMetadata failingRoot = metadata("failing-close-root");
        Map<AlgorithmMetadata, Map<String, String>> definitions = new LinkedHashMap<>(artifacts.definitions());
        definitions.put(failingRoot, Map.of(
                "failing-close-root-algorithm-definition.json",
                definition("failing-close-root", FailingCloseRankerFactory.class, null)));
        MutableEmsClient emsClient = new MutableEmsClient(Map.of("root-slot", rootSlot(failingRoot)));
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, Map.copyOf(definitions)));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")),
                repository,
                emsClient,
                Duration.ofMinutes(1));

        try {
            resolver.refreshNow();
            emsClient.setSlot("root-slot", rootSlot(2, artifacts.childA()));
            resolver.refreshNow();
            awaitNotReady(resolver);

            IllegalStateException failure = assertThrows(
                    IllegalStateException.class,
                    () -> invokeRanker(resolver, "root-slot", "search", "customer-1"));
            assertEquals("Serving runtime failed", failure.getMessage());
            assertEquals("test cleanup failed", failure.getCause().getMessage());
        } finally {
            IllegalStateException failure = assertThrows(
                    IllegalStateException.class, () -> close(resolver, repository, emsClient));
            assertEquals("test cleanup failed", failure.getMessage());
        }
    }

    @Test
    void resolvesNestedNamedSlotsAndKeepsTheInvokedGraphAliveAcrossRefreshes() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = new MutableEmsClient(Map.of(
                "root-slot", rootSlot(artifacts.root()),
                "policy-slot", policySlot(artifacts.childA())));
        DefinitionBackedDownloader downloader = new DefinitionBackedDownloader(tempDir, artifacts.definitions());
        AlgorithmRepository repository = repository(downloader);
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")),
                repository,
                emsClient,
                Duration.ofMinutes(1));

        try {
            BridgeFactory.observedMember.set(null);
            resolver.refreshNow();

            assertEquals(Set.of("root-slot", "policy-slot"), Set.copyOf(emsClient.requestedSlots()));
            assertEquals("child-a", BridgeFactory.observedMember.get());

            AlgorithmExecution<Boolean> execution = resolver.invoke(
                    servingSlot("root-slot", "search"),
                    "customer-1",
                    (Ranker<String, String> ranker) -> {
                        assertDoesNotThrow(resolver::refreshNow);
                        RankingRequest<String, String> request = RankingRequest.ofAvailableActions(
                                "request-1",
                                "shared",
                                List.of());
                        return ranker.rank(request).decisions().isEmpty();
                    });
            assertTrue(execution.result());
            assertEquals("root-slot", execution.selection().rootSlot());
            assertEquals("1", rootVariantId(execution));
            assertEquals(
                    Map.of(
                            "root-slot", new SlotAssignment(
                                    "1",
                                    parameterizedAlgorithm("root")),
                            "policy-slot", new SlotAssignment(
                                    "2",
                                    parameterizedAlgorithm("child-a"))),
                    execution.selection().assignments());

            emsClient.setSlot("root-slot", rootSlot(metadata("missing-root")));
            assertThrows(IllegalArgumentException.class, resolver::refreshNow);

            AlgorithmExecution<Boolean> retained = invokeRanker(
                    resolver,
                    "root-slot",
                    "search",
                    "customer-1");
            assertTrue(retained.result());
            assertEquals("1", rootVariantId(retained));
        } finally {
            try {
                resolver.close();
            } finally {
                try {
                    repository.close();
                } finally {
                    emsClient.close();
                }
            }
        }
    }

    @Test
    void isolatesSameSlotNamesAcrossProjectsWhileSharingSharedDependencies() throws Exception {
        AlgorithmMetadata root = metadata("proj-root");
        AlgorithmMetadata sharedBridge = metadata("bridge");
        AlgorithmMetadata childA = metadata("child-a");
        AlgorithmMetadata childB = metadata("child-b");
        Map<AlgorithmMetadata, Map<String, String>> definitions = Map.of(
                root, Map.of("proj-root-algorithm-definition.json", definition("proj-root", RootFactory.class,
                        "\"dependencies\":{\"policy-slot\":{\"scope\":\"slot\"},\"bridge@1\":{\"scope\":\"shared\"}}")),
                sharedBridge, Map.of("bridge-algorithm-definition.json", definition("bridge", ChildFactory.class, null)),
                childA, Map.of("child-a-algorithm-definition.json", definition("child-a", ChildFactory.class, null)),
                childB, Map.of("child-b-algorithm-definition.json", definition("child-b", ChildFactory.class, null)));

        ServingSlot baselineSlot = ServingSlot.builder("root-slot", new TypeToken<Ranker<String, String>>() {})
                .project("baseline")
                .touchpoints(Set.of("baseline:search"))
                .build();
        ServingSlot proposalSlot = ServingSlot.builder("root-slot", new TypeToken<Ranker<String, String>>() {})
                .project("proposal-001")
                .touchpoints(Set.of("proposal-001:search"))
                .build();

        MutableEmsClient emsClient = new MutableEmsClient(Map.of(
                "baseline/root-slot", rootSlot(1, root),
                "baseline/policy-slot", policySlot(childA),
                "proposal-001/root-slot", rootSlot(11, root),
                "proposal-001/policy-slot", policySlot(childB)));
        emsClient.algorithms.put(sharedBridge.algorithmId(), sharedBridge);
        DefinitionBackedDownloader downloader = new DefinitionBackedDownloader(tempDir, definitions);
        AlgorithmRepository repository = repository(downloader);
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of(
                        baselineSlot.slotKey(), baselineSlot,
                        proposalSlot.slotKey(), proposalSlot),
                repository,
                emsClient,
                Duration.ofMinutes(1));

        try {
            resolver.refreshNow();

            assertEquals(
                    Set.of(
                            "baseline/root-slot",
                            "baseline/policy-slot",
                            "proposal-001/root-slot",
                            "proposal-001/policy-slot"),
                    Set.copyOf(emsClient.requestedSlots()));
            // Shared dependency is looked up and reused across both projects in one repository.
            assertEquals(List.of(sharedBridge.algorithmId()), emsClient.requestedAlgorithms);

            AlgorithmExecution<Boolean> baselineExec = resolver.invoke(
                    baselineSlot,
                    "customer-1",
                    (Ranker<String, String> ranker) -> ranker.rank(
                            RankingRequest.ofAvailableActions("r1", "shared", List.of())).decisions().isEmpty());
            AlgorithmExecution<Boolean> proposalExec = resolver.invoke(
                    proposalSlot,
                    "customer-1",
                    (Ranker<String, String> ranker) -> ranker.rank(
                            RankingRequest.ofAvailableActions("r2", "shared", List.of())).decisions().isEmpty());

            assertTrue(baselineExec.result());
            assertTrue(proposalExec.result());
            assertEquals("baseline/root-slot", baselineExec.selection().rootSlot());
            assertEquals("proposal-001/root-slot", proposalExec.selection().rootSlot());
            assertEquals(
                    Map.of(
                            "baseline/root-slot", new SlotAssignment("1", parameterizedAlgorithm("proj-root")),
                            "baseline/policy-slot", new SlotAssignment("2", parameterizedAlgorithm("child-a"))),
                    baselineExec.selection().assignments());
            assertEquals(
                    Map.of(
                            "proposal-001/root-slot", new SlotAssignment("11", parameterizedAlgorithm("proj-root")),
                            "proposal-001/policy-slot", new SlotAssignment("2", parameterizedAlgorithm("child-b"))),
                    proposalExec.selection().assignments());
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void rejectedCandidateDoesNotDisturbTheActiveCandidate() throws Exception {
        ArtifactFixture artifacts = artifacts();
        AlgorithmMetadata failing = metadata("zz-failing");
        Map<AlgorithmMetadata, Map<String, String>> definitions = new LinkedHashMap<>(artifacts.definitions());
        definitions.put(failing, Map.of(
                "zz-failing-algorithm-definition.json",
                definition("zz-failing", FailingFactory.class, null)));
        MutableEmsClient emsClient = new MutableEmsClient(Map.of(
                "root-slot", rootSlot(artifacts.root()),
                "policy-slot", policySlot(artifacts.childA())));
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, Map.copyOf(definitions)));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")),
                repository,
                emsClient,
                Duration.ofMinutes(1));

        try {
            resolver.refreshNow();
            emsClient.setSlot("policy-slot", policySlot(failing));

            assertThrows(RuntimeException.class, resolver::refreshNow);

            assertTrue(invokeRanker(resolver, "root-slot", "search", "customer-1").result());
        } finally {
            try {
                resolver.close();
            } finally {
                try {
                    repository.close();
                } finally {
                    emsClient.close();
                }
            }
        }
    }

    @Test
    void assignsExperimentVariantsByVariantIdRatherThanTheirPayloadOrder() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = new MutableEmsClient(Map.of(
                "root-slot", unorderedExperimentSlot(artifacts.childA(), artifacts.childB())));
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")),
                repository,
                emsClient,
                Duration.ofMinutes(1));

        try {
            resolver.refreshNow();

            assertEquals(
                    "1",
                    rootVariantId(invokeRanker(
                            resolver,
                            "root-slot",
                            "search",
                            assignmentKeyForAllocationBucket("root-salt", 9, 0, 2))));
        } finally {
            try {
                resolver.close();
            } finally {
                try {
                    repository.close();
                } finally {
                    emsClient.close();
                }
            }
        }
    }

    @Test
    void requestRootOverrideKeepsEmsAssignmentsAndReportsTheSelectedGraph() throws Exception {
        ArtifactFixture artifacts = artifacts();
        Instant createdAt = Instant.parse("2000-01-01T00:00:00Z");
        Slot root = new Slot(
                "root-salt",
                100,
                new Variant(1, artifacts.root(), createdAt, false, true, 100),
                List.of(new Experiment(
                        9,
                        "targeted-test",
                        List.of(new Variant(7, artifacts.root(), createdAt, false, false, 100)),
                        100,
                        List.of())),
                List.of(new UserForcedAssignment("customer-1", 7)));
        Slot policy = new Slot(
                "policy-salt",
                100,
                new Variant(2, artifacts.childA(), createdAt, false, true, 100),
                List.of(new Experiment(
                        10,
                        "policy-test",
                        List.of(new Variant(3, artifacts.childA(), createdAt, false, false, 100)),
                        100,
                        List.of())),
                List.of(new UserForcedAssignment("customer-1", 3)));
        MutableEmsClient emsClient = new MutableEmsClient(Map.of(
                "root-slot", root,
                "policy-slot", policy));
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")),
                repository,
                emsClient,
                Duration.ofMinutes(1));

        try {
            resolver.refreshNow();

            AlgorithmExecution<Boolean> ordinary = invokeRanker(resolver, "root-slot", "search", "customer-2");
            AlgorithmExecution<Boolean> emsForced = invokeRanker(resolver, "root-slot", "search", "customer-1");
            AlgorithmExecution<Boolean> requestForced = resolver.invokeVariant(
                    servingSlot("root-slot", "search"),
                    "customer-1",
                    "1",
                    (Ranker<String, String> ranker) -> true);
            AlgorithmExecution<Boolean> treatment = resolver.invokeVariant(
                    servingSlot("root-slot", "search"),
                    "customer-2",
                    "7",
                    (Ranker<String, String> ranker) -> true);

            assertEquals("1", rootVariantId(ordinary));
            assertEquals("2", ordinary.selection().assignments().get("policy-slot").variantId());
            assertEquals("7", rootVariantId(emsForced));
            assertEquals("3", emsForced.selection().assignments().get("policy-slot").variantId());
            assertEquals("1", rootVariantId(requestForced));
            assertEquals(
                    Map.of(
                            "root-slot", new SlotAssignment("1", parameterizedAlgorithm("root")),
                            "policy-slot", new SlotAssignment("3", parameterizedAlgorithm("child-a"))),
                    requestForced.selection().assignments());
            assertEquals("7", rootVariantId(treatment));
            assertEquals("2", treatment.selection().assignments().get("policy-slot").variantId());
            assertEquals(emsForced.selection(), invokeRanker(
                    resolver, "root-slot", "search", "customer-1").selection());
            IllegalArgumentException error = assertThrows(
                    IllegalArgumentException.class,
                    () -> resolver.invokeVariant(
                            servingSlot("root-slot", "search"),
                            "customer-1",
                            "99",
                            (Ranker<String, String> ranker) -> true));
            assertEquals("Forced variant ID 99 is not active for root slot root-slot", error.getMessage());
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void missingProjectDependencyIsSkippedOnlyWhenOptional() throws Exception {
        ArtifactFixture artifacts = artifacts();
        ServingSlot root = ServingSlot.builder("root-slot", new TypeToken<Ranker<String, String>>() {})
                .project("proposal-1-0-0").touchpoints(Set.of("search")).build();
        MutableEmsClient emsClient = new MutableEmsClient(Map.of(
                root.slotKey(), rootSlot(11, artifacts.optionalRoot()),
                "policy-slot", policySlot(artifacts.childA())));
        AlgorithmRepository repository = repository(new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of(root.slotKey(), root), repository, emsClient, Duration.ofMinutes(1));
        try {
            resolver.refreshNow();
            var selected = resolver.invokeVariant(root, "customer-1", "11",
                    (Ranker<String, String> ranker) -> ((TestRanker) ranker).name());
            assertEquals("without-policy", selected.result());
            assertEquals(List.of(root.slotKey(), "proposal-1-0-0/policy-slot"), emsClient.requestedSlots());

            emsClient.setSlot(root.slotKey(), rootSlot(12, artifacts.root()));
            SlotNotFoundException missing = assertThrows(SlotNotFoundException.class, resolver::refreshNow);
            assertEquals("proposal-1-0-0/policy-slot", missing.slotName());
            assertEquals(1, resolver.status().generation());
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void sharedOptionalSlotHasOnePresencePerRefresh() throws Exception {
        ArtifactFixture artifacts = artifacts();
        AtomicInteger policyReads = new AtomicInteger();
        MutableEmsClient emsClient = new MutableEmsClient(Map.of(
                "root-slot", rootSlot(artifacts.optionalRoot()),
                "other-root", rootSlot(artifacts.optionalRoot()),
                "policy-slot", policySlot(artifacts.childA()))) {
            @Override
            public Slot getDefaultVariantAndActiveExperiments(String name) throws IOException {
                if (name.equals("policy-slot") && policyReads.incrementAndGet() == 1) {
                    throw new SlotNotFoundException(name, "created immediately after this read");
                }
                return super.getDefaultVariantAndActiveExperiments(name);
            }
        };
        AlgorithmRepository repository = repository(new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search"),
                        "other-root", servingSlot("other-root", "homepage")),
                repository, emsClient, Duration.ofMinutes(1));
        try {
            resolver.refreshNow();
            assertEquals("without-policy", invokeName(resolver, "root-slot"));
            assertEquals("without-policy", invokeName(resolver, "other-root"));
            assertEquals(1, policyReads.get());

            resolver.refreshNow();
            assertEquals("with-policy", invokeName(resolver, "root-slot"));
            assertEquals("with-policy", invokeName(resolver, "other-root"));
            assertEquals(2, policyReads.get());
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void optionalDependencySlotAbsentFromEmsLeavesTheRootRunningWithoutIt() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = new MutableEmsClient(Map.of("root-slot", rootSlot(artifacts.optionalRoot())));
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")),
                repository,
                emsClient,
                Duration.ofMinutes(1));

        try {
            resolver.refreshNow();

            assertEquals(Set.of("root-slot"), resolver.status().assignments().keySet());
            assertEquals(List.of("root-slot", "policy-slot"), emsClient.requestedSlots());
            assertEquals("without-policy", invokeName(resolver, "root-slot"));
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void optionalDependencySlotPresentInEmsIsLoadedAndInjected() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = new MutableEmsClient(Map.of(
                "root-slot", rootSlot(artifacts.optionalRoot()),
                "policy-slot", policySlot(artifacts.childA())));
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")),
                repository,
                emsClient,
                Duration.ofMinutes(1));

        try {
            resolver.refreshNow();

            assertEquals(Set.of("root-slot", "policy-slot"), resolver.status().assignments().keySet());
            assertEquals("with-policy", invokeName(resolver, "root-slot"));
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void absentSlotStillFailsWhenADependentDoesNotDeclareItOptional() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = new MutableEmsClient(Map.of("root-slot", rootSlot(artifacts.root())));
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")),
                repository,
                emsClient,
                Duration.ofMinutes(1));

        try {
            SlotNotFoundException failure = assertThrows(SlotNotFoundException.class, resolver::refreshNow);

            assertEquals("policy-slot", failure.slotName());
            assertFalse(resolver.status().ready());
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    @Test
    void absentConfiguredRootSlotAlwaysFails() throws Exception {
        ArtifactFixture artifacts = artifacts();
        MutableEmsClient emsClient = new MutableEmsClient(Map.of());
        AlgorithmRepository repository = repository(
                new DefinitionBackedDownloader(tempDir, artifacts.definitions()));
        LiveSlotGraphResolver resolver = new LiveSlotGraphResolver(
                Map.of("root-slot", servingSlot("root-slot", "search")),
                repository,
                emsClient,
                Duration.ofMinutes(1));

        try {
            SlotNotFoundException failure = assertThrows(SlotNotFoundException.class, resolver::refreshNow);

            assertEquals("root-slot", failure.slotName());
        } finally {
            close(resolver, repository, emsClient);
        }
    }

    private static String invokeName(LiveSlotGraphResolver resolver, String rootSlot) {
        return resolver.invoke(
                servingSlot(rootSlot, "search"),
                "customer-1",
                (Ranker<String, String> ranker) -> ((TestRanker) ranker).name()).result();
    }

    private MutableEmsClient multiRootEmsClient(ArtifactFixture artifacts) {
        return new MutableEmsClient(Map.of(
                "root-slot", rootSlot(artifacts.root()),
                "other-root", rootSlot(artifacts.childA()),
                "policy-slot", policySlot(artifacts.childA())));
    }

    private LiveSlotGraphResolver multiRootResolver(
            AlgorithmRepository repository,
            MutableEmsClient emsClient) {
        return new LiveSlotGraphResolver(
                Map.of(
                        "root-slot", servingSlot("root-slot", "search"),
                        "other-root", servingSlot("other-root", "homepage")),
                repository,
                emsClient,
                Duration.ofMinutes(1));
    }

    private static WideFixture wideFixture(int rootCount, int dependencySlotCount) {
        AlgorithmMetadata childA = metadata("wide-child-a");
        AlgorithmMetadata childB = metadata("wide-child-b");
        Map<AlgorithmMetadata, Map<String, String>> definitions = new LinkedHashMap<>();
        definitions.put(childA, Map.of(
                "wide-child-a-algorithm-definition.json",
                definition("wide-child-a", ChildFactory.class, null)));
        definitions.put(childB, Map.of(
                "wide-child-b-algorithm-definition.json",
                definition("wide-child-b", ChildFactory.class, null)));

        Map<String, Slot> emsSlots = new LinkedHashMap<>();
        for (int index = 0; index < dependencySlotCount; index++) {
            String slotName = "policy-" + index;
            emsSlots.put(slotName, binarySlot(slotName, index, childA, childB));
        }

        Map<String, ServingSlot> servingSlots = new LinkedHashMap<>();
        String dependencies = slotDependencies(dependencySlotCount);
        for (int index = 0; index < rootCount; index++) {
            String rootSlotName = "root-" + index;
            String algorithmName = "wide-root-" + index;
            AlgorithmMetadata root = metadata(algorithmName);
            definitions.put(root, Map.of(
                    algorithmName + "-algorithm-definition.json",
                    definition(algorithmName, WideRootFactory.class, dependencies)));
            emsSlots.put(rootSlotName, rootSlot(root));
            servingSlots.put(rootSlotName, servingSlot(rootSlotName, "touchpoint-" + index));
        }
        return new WideFixture(
                Map.copyOf(definitions),
                Map.copyOf(emsSlots),
                Map.copyOf(servingSlots));
    }

    private static Slot binarySlot(
            String slotName,
            int index,
            AlgorithmMetadata defaultAlgorithm,
            AlgorithmMetadata experimentAlgorithm) {
        Instant createdAt = Instant.parse("2000-01-01T00:00:00Z");
        return new Slot(
                slotName + "-salt",
                2,
                new Variant(1, defaultAlgorithm, createdAt, false, true, 1),
                List.of(new Experiment(
                        1000 + index,
                        slotName + "-experiment",
                        List.of(new Variant(2, experimentAlgorithm, createdAt, false, false, 1)),
                        100,
                        List.of(new Shard(1, createdAt)))),
                List.of());
    }

    private static String slotDependencies(int dependencySlotCount) {
        StringBuilder dependencies = new StringBuilder("\"dependencies\": {");
        for (int index = 0; index < dependencySlotCount; index++) {
            if (index > 0) {
                dependencies.append(',');
            }
            dependencies.append("\"policy-")
                    .append(index)
                    .append("\": {\"scope\": \"slot\"}");
        }
        return dependencies.append('}').toString();
    }

    private static AlgorithmExecution<Boolean> invokeRanker(
            LiveSlotGraphResolver resolver,
            String rootSlot,
            String touchpoint,
            String assignmentKey) {
        return resolver.invoke(
                servingSlot(rootSlot, touchpoint),
                assignmentKey,
                (Ranker<String, String> ranker) -> true);
    }

    private static String rootVariantId(AlgorithmExecution<?> execution) {
        AlgorithmSelection selection = execution.selection();
        return selection.assignments().get(selection.rootSlot()).variantId();
    }

    private static ServingSlot servingSlot(String name, String touchpoint) {
        return ServingSlot.builder(name, new TypeToken<Ranker<String, String>>() {})
                .touchpoints(Set.of(touchpoint))
                .build();
    }

    private AlgorithmRepository repository(AlgorithmDownloader downloader) {
        return new AlgorithmRepository(
                downloader,
                new ParameterArtifactMirror(tempDir.resolve("published-parameters")),
                null,
                AlgorithmDependencies.empty());
    }

    private static void close(
            LiveSlotGraphResolver resolver,
            AlgorithmRepository repository,
            MutableEmsClient emsClient) throws Exception {
        try {
            resolver.close();
        } finally {
            try {
                repository.close();
            } finally {
                emsClient.close();
            }
        }
    }

    private static void awaitNotReady(LiveSlotGraphResolver resolver) {
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(10);
        while (resolver.status().ready() && System.nanoTime() < deadline) {
            Thread.onSpinWait();
        }
        assertFalse(resolver.status().ready());
    }

    private ArtifactFixture artifacts() {
        AlgorithmMetadata root = metadata("root");
        AlgorithmMetadata childA = metadata("child-a");
        AlgorithmMetadata childB = metadata("child-b");
        AlgorithmMetadata unusedRoot = metadata("unused-root");
        AlgorithmMetadata badRoot = metadata("bad-root");
        AlgorithmMetadata optionalRoot = metadata("optional-root");
        Map<AlgorithmMetadata, Map<String, String>> definitions = new LinkedHashMap<>();
        definitions.put(root, Map.of(
                "root-algorithm-definition.json", definition(
                        "root",
                        RootFactory.class,
                        "\"dependencies\": [\"bridge\"]"),
                "bridge-algorithm-definition.json", definition(
                        "bridge",
                        BridgeFactory.class,
                        "\"dependencies\": {\"policy-slot\": {\"scope\": \"slot\"}}")));
        definitions.put(childA, Map.of(
                "child-a-algorithm-definition.json", definition("child-a", ChildFactory.class, null)));
        definitions.put(childB, Map.of(
                "child-b-algorithm-definition.json", definition("child-b", ChildFactory.class, null)));
        definitions.put(unusedRoot, Map.of(
                "unused-root-algorithm-definition.json", definition("unused-root", RootFactory.class, null)));
        definitions.put(badRoot, Map.of(
                "bad-root-algorithm-definition.json", definition("bad-root", BadRootFactory.class, null)));
        definitions.put(optionalRoot, Map.of(
                "optional-root-algorithm-definition.json", definition(
                        "optional-root",
                        OptionalPolicyRootFactory.class,
                        "\"dependencies\": {\"policy-slot\": {\"scope\": \"slot\", \"optional\": true}}")));
        return new ArtifactFixture(
                root, childA, childB, unusedRoot, badRoot, optionalRoot, Map.copyOf(definitions));
    }

    private static String definition(String name, Class<?> factoryClass, String dependencies) {
        String dependencyField = dependencies == null ? "" : ",\n  " + dependencies;
        return """
                {
                  "algorithm_name": "%s",
                  "algorithm_version": "1",
                  "algorithm_factory_classname": "%s"%s
                }
                """.formatted(name, factoryClass.getName(), dependencyField);
    }

    private static String incrementalStateDefinition() {
        return """
                {
                  "algorithm_name": "state",
                  "algorithm_version": "1",
                  "algorithm_factory_classname": "%s",
                  "source_data": {
                    "events": {
                      "window": "PT15M",
                      "lag": "PT0S",
                      "partition_duration": "PT15M",
                      "uri": "s3://bucket/events/"
                    }
                  },
                  "parameter_updates": {
                    "snapshot_interval": "P1D",
                    "patch_interval": "PT15M"
                  }
                }
                """.formatted(IncrementalStateFactory.class.getName());
    }

    private static Path writeStateArtifact(
            Path root,
            String definition,
            String id,
            String kind,
            Instant base,
            Instant target,
            String value) throws Exception {
        ObjectNode metadata = JSON.createObjectNode()
                .put("algorithm_name", "state")
                .put("algorithm_version", "1")
                .put("parameter_id", id)
                .put("artifact_type", kind)
                .put("training_cutoff_time", target.toString())
                .put("ran_at", target.plusSeconds(1).toString());
        if (base != null) {
            metadata.put("base_training_cutoff_time", base.toString());
        }
        metadata.set("algorithm_definition", JSON.readTree(definition));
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
            output.write(JSON.writeValueAsBytes(metadata));
            output.closeEntry();
            output.putNextEntry(new ZipEntry("state/value.txt"));
            output.write(value.getBytes(StandardCharsets.UTF_8));
            output.closeEntry();
        }
        return archive;
    }

    private static String invokeState(LiveSlotGraphResolver resolver, String slot, String touchpoint) {
        return resolver.invoke(
                        servingSlot(slot, touchpoint),
                        "customer",
                        (Ranker<String, String> ranker) -> stateValue(ranker))
                .result();
    }

    private static void assertNoDownloads(Path staging) throws IOException {
        try (var files = Files.list(staging)) {
            assertEquals(List.of(), files.toList());
        }
    }

    private static String stateValue(Ranker<String, String> ranker) {
        RankingRequest<String, String> request = RankingRequest.ofAvailableActions(
                "request",
                "shared",
                List.of());
        return (String) ranker.rank(request).additionalProperties().get("state");
    }

    private static ParameterizedAlgorithmId parameterizedAlgorithm(String name) {
        return new ParameterizedAlgorithmId(
                new HyperparameterizedAlgorithmId(new AlgorithmId(name, "1"), null),
                ParameterizedAlgorithmId.NO_PARAMETER_ID);
    }

    private static AlgorithmMetadata metadata(String name) {
        return new AlgorithmMetadata(
                name,
                "1",
                null,
                "s3://test/" + name + ".jar",
                null);
    }

    private static Slot rootSlot(AlgorithmMetadata root) {
        return rootSlot(1, root);
    }

    private static Slot rootSlot(int variantId, AlgorithmMetadata root) {
        return new Slot(
                "root-salt",
                100,
                new Variant(variantId, root, Instant.parse("2000-01-01T00:00:00Z"), false, true, 100),
                List.of(),
                List.of());
    }

    private static Slot policySlot(AlgorithmMetadata child) {
        return new Slot(
                "policy-salt",
                100,
                new Variant(
                        2,
                        child,
                        Instant.parse("2000-01-01T00:00:00Z"),
                        false,
                        true,
                        100),
                List.of(),
                List.of());
    }

    private static Slot unorderedExperimentSlot(AlgorithmMetadata childA, AlgorithmMetadata childB) {
        Instant createdAt = Instant.parse("2000-01-01T00:00:00Z");
        return new Slot(
                "root-salt",
                1,
                new Variant(3, childA, createdAt, false, true, 100),
                List.of(new Experiment(
                        9,
                        "payload-order-must-not-control-assignment",
                        List.of(
                                new Variant(2, childB, createdAt, false, false, 1),
                                new Variant(1, childA, createdAt, false, false, 1)),
                        100,
                        List.of(new Shard(1, createdAt)))),
                List.of());
    }

    @SuppressWarnings("deprecation")
    private static String assignmentKeyForAllocationBucket(
            String slotSalt,
            int experimentId,
            int expectedBucket,
            int totalAllocation) {
        for (int index = 0; ; index++) {
            String key = "customer-" + index;
            int hash = Hashing.md5().hashString(
                    slotSalt + experimentId + key,
                    StandardCharsets.UTF_8).asInt();
            if (Math.abs(hash) % totalAllocation == expectedBucket) {
                return key;
            }
        }
    }

    private record ArtifactFixture(
            AlgorithmMetadata root,
            AlgorithmMetadata childA,
            AlgorithmMetadata childB,
            AlgorithmMetadata unusedRoot,
            AlgorithmMetadata badRoot,
            AlgorithmMetadata optionalRoot,
            Map<AlgorithmMetadata, Map<String, String>> definitions) {
    }

    private record WideFixture(
            Map<AlgorithmMetadata, Map<String, String>> definitions,
            Map<String, Slot> emsSlots,
            Map<String, ServingSlot> servingSlots) {
    }

    private static class MutableEmsClient extends ExperimentManagementServiceClient {
        private final Map<AlgorithmId, AlgorithmMetadata> algorithms = new LinkedHashMap<>();
        private final Map<String, ParameterRevision> revisions = new LinkedHashMap<>();
        private Runnable afterAlgorithmRead;
        private boolean s3Parameters;

        private void register(AlgorithmMetadata code, Path archive, String type, Instant cutoff, Instant base, boolean select) {
            String id = archive.getParent().getFileName().toString();
            String uri = s3Parameters ? "s3://test" + archive.toAbsolutePath() : archive.toUri().toString();
            revisions.put(id, new ParameterRevision(id, cutoff, type, base, uri));
            if (select) algorithms.put(code.algorithmId(), new AlgorithmMetadata(code.algorithmName(), code.algorithmVersion(),
                    id, code.absoluteS3AlgorithmJarPath(), uri));
        }

        @Override
        public ParameterRevision getParameterRevision(String id) {
            return revisions.get(id);
        }

        @Override
        public ParameterRevision getLatestSnapshot(AlgorithmId id, Instant through) {
            return revisions.values().stream().filter(revision -> revision.artifactType().equals("snapshot")
                            && !revision.trainingCutoffTime().isAfter(through))
                    .max(java.util.Comparator.comparing(ParameterRevision::trainingCutoffTime)
                            .thenComparing(ParameterRevision::parameterId)).orElseThrow();
        }

        @Override
        public List<ParameterRevision> getParameterRevisions(AlgorithmId id, Instant from, Instant through) {
            return revisions.values().stream().filter(revision -> revision.trainingCutoffTime().isAfter(from)
                    && !revision.trainingCutoffTime().isAfter(through)).toList();
        }

        private final List<AlgorithmId> requestedAlgorithms = new java.util.ArrayList<>();
        private final Map<String, Slot> slots = new LinkedHashMap<>();
        private final List<String> requestedSlots = new java.util.ArrayList<>();
        private final Set<String> failingSlots = new HashSet<>();
        private volatile String blockedSlot;
        private CountDownLatch blockedReadStarted;
        private CountDownLatch blockedReadRelease;

        private MutableEmsClient(Map<String, Slot> slots) {
            super(
                    URI.create("http://ems.invalid/"),
                    Duration.ofSeconds(1),
                    Duration.ofSeconds(1),
                    () -> null);
            this.slots.putAll(slots);
        }

        @Override
        public AlgorithmWithRevisions getAlgorithm(AlgorithmId id) throws IOException {
            requestedAlgorithms.add(id);
            AlgorithmMetadata metadata = algorithms.get(id);
            if (metadata == null) {
                throw new IOException("Unknown independently registered algorithm " + id);
            }
            ParameterRevision target = revisions.get(metadata.latestAlgorithmParameter());
            List<ParameterRevision> selected = List.of();
            if (target != null) {
                selected = List.of(target);
                if (target.artifactType().equals("patch")) {
                    var bootstrap = getLatestSnapshot(id, target.baseTrainingCutoffTime());
                    selected = java.util.stream.Stream.concat(java.util.stream.Stream.of(bootstrap),
                            getParameterRevisions(id, bootstrap.trainingCutoffTime(), target.trainingCutoffTime()).stream())
                            .toList();
                }
            }
            var result = new AlgorithmWithRevisions(metadata, selected);
            if (afterAlgorithmRead != null) {
                var action = afterAlgorithmRead;
                afterAlgorithmRead = null;
                action.run();
            }
            return result;
        }

        @Override
        public Slot getDefaultVariantAndActiveExperiments(String project, String slotName) throws IOException {
            return getDefaultVariantAndActiveExperiments(ServingSlot.qualify(project, slotName));
        }

        @Override
        public Slot getDefaultVariantAndActiveExperiments(String slotName) throws IOException {
            requestedSlots.add(slotName);
            if (slotName.equals(blockedSlot)) {
                blockedSlot = null;
                blockedReadStarted.countDown();
                try {
                    if (!blockedReadRelease.await(10, TimeUnit.SECONDS)) {
                        throw new IOException("Timed out waiting to release EMS read for " + slotName);
                    }
                } catch (InterruptedException error) {
                    Thread.currentThread().interrupt();
                    throw new IOException("Interrupted while blocking EMS read for " + slotName, error);
                }
            }
            if (failingSlots.contains(slotName)) {
                throw new IOException("EMS read rejected for " + slotName);
            }
            Slot slot = slots.get(slotName);
            if (slot == null) {
                throw new SlotNotFoundException(slotName, "not configured in the test");
            }
            return slot;
        }

        private void setSlot(String name, Slot slot) {
            slots.put(name, slot);
        }

        private void failSlot(String slotName) {
            failingSlots.add(slotName);
        }

        private void clearRequestedSlots() {
            requestedSlots.clear();
        }

        private void blockNextRead(String slotName) {
            blockedReadStarted = new CountDownLatch(1);
            blockedReadRelease = new CountDownLatch(1);
            blockedSlot = slotName;
        }

        private boolean awaitBlockedRead() throws InterruptedException {
            return blockedReadStarted.await(10, TimeUnit.SECONDS);
        }

        private void releaseBlockedRead() {
            blockedReadRelease.countDown();
        }

        private List<String> requestedSlots() {
            return List.copyOf(requestedSlots);
        }
    }

    private static final class DefinitionBackedDownloader extends AlgorithmDownloader {
        private final Path scratchDirectory;
        private final Map<AlgorithmMetadata, Map<String, String>> definitions;
        private int artifactCount;
        private int graphLoadCount;

        private DefinitionBackedDownloader(
                Path scratchDirectory,
                Map<AlgorithmMetadata, Map<String, String>> definitions) {
            super(
                    null,
                    scratchDirectory,
                    LiveSlotGraphResolverTest.class.getClassLoader(),
                    new AlgorithmDownloader.Options(
                            InputSemantic.ONLINE,
                            false,
                            false,
                            Optional.empty()));
            this.scratchDirectory = scratchDirectory;
            this.definitions = definitions;
        }

        @Override
        public DownloadedAlgorithmArtifact downloadAlgorithmArtifact(AlgorithmMetadata metadata) {
            Map<String, String> artifactDefinitions = definitions.entrySet().stream()
                    .filter(entry -> entry.getKey().algorithmId().equals(metadata.algorithmId()))
                    .map(Map.Entry::getValue).findFirst().orElse(null);
            if (artifactDefinitions == null) {
                throw new IllegalArgumentException("No test artifact for " + metadata.algorithmId());
            }
            try {
                Files.createDirectories(scratchDirectory);
                Path jar = scratchDirectory.resolve("artifact-" + (++artifactCount) + ".jar");
                try (JarOutputStream output = new JarOutputStream(Files.newOutputStream(jar))) {
                    for (Map.Entry<String, String> definition : artifactDefinitions.entrySet()) {
                        output.putNextEntry(new JarEntry(definition.getKey()));
                        output.write(definition.getValue().getBytes(StandardCharsets.UTF_8));
                        output.closeEntry();
                    }
                }
                return DownloadedAlgorithmArtifacts.create(
                        new AlgorithmInstanceFactory(
                                jar.toFile(),
                                LiveSlotGraphResolverTest.class.getClassLoader(),
                                new AlgorithmInstanceFactory.Options(
                                        InputSemantic.ONLINE,
                                        false,
                                        false,
                                        Optional.empty())),
                        jar);
            } catch (IOException error) {
                throw new RuntimeException(error);
            }
        }

        @Override
        public AlgorithmGraph<?> loadAlgorithmGraph(
                AlgorithmMetadata metadata,
                AlgorithmDefinition algorithmDefinition,
                DownloadedAlgorithmArtifact artifact,
                File parameterFile,
                AlgorithmDependencies hostBindings,
                AlgorithmGraphDependencies slotBindings,
                String rootProviderIdentity,
                Map<AlgorithmId, AlgorithmArtifactProvider> sharedProviders,
                SharedNodeInterner sharedNodeInterner,
                ExecutionContext executionContext) {
            graphLoadCount++;
            return super.loadAlgorithmGraph(
                    metadata,
                    algorithmDefinition,
                    artifact,
                    parameterFile,
                    hostBindings,
                    slotBindings,
                    rootProviderIdentity,
                    sharedProviders,
                    sharedNodeInterner,
                    executionContext);
        }

        private int graphLoadCount() {
            return graphLoadCount;
        }
    }

    public static final class RootFactory implements CompositeAlgorithmFactory<Ranker<String, String>> {
        @Override
        public Ranker<String, String> create(
                ExecutionContext executionContext,
                Optional<LocalStateStorage> localStateStorage,
                Optional<JsonNode> hyperparameters,
                Map<String, java.io.InputStream> parameters,
                AlgorithmDependencies dependencies) {
            dependencies.only("bridge", new TypeToken<Ranker<String, String>>() {});
            return new TestRanker("root");
        }
    }

    public static final class OptionalPolicyRootFactory implements CompositeAlgorithmFactory<Ranker<String, String>> {
        @Override
        public Ranker<String, String> create(
                ExecutionContext executionContext,
                Optional<LocalStateStorage> localStateStorage,
                Optional<JsonNode> hyperparameters,
                Map<String, java.io.InputStream> parameters,
                AlgorithmDependencies dependencies) {
            boolean bound = dependencies.optional("policy-slot", new TypeToken<Ranker<String, String>>() {})
                    .isPresent();
            return new TestRanker(bound ? "with-policy" : "without-policy");
        }
    }

    public static final class IncrementalRootFactory implements CompositeAlgorithmFactory<Ranker<String, String>> {
        @Override
        public Ranker<String, String> create(
                ExecutionContext executionContext,
                Optional<LocalStateStorage> localStateStorage,
                Optional<JsonNode> hyperparameters,
                Map<String, InputStream> parameters,
                AlgorithmDependencies dependencies) {
            return new DelegatingStateRanker(
                    dependencies.only("state", new TypeToken<ReplayableFeatureState<StateValue>>() {}));
        }
    }

    public static final class IncrementalStateFactory
            implements ReplayableFeatureStateFactory<StateValue> {
        private static final AtomicInteger SNAPSHOTS = new AtomicInteger();
        private static final AtomicInteger PATCHES = new AtomicInteger();

        @Override
        public StateValue create(
                AlgorithmParameterMetadata snapshotMetadata,
                ExecutionContext context,
                Optional<LocalStateStorage> storage,
                Map<String, InputStream> snapshotInputs,
                Optional<JsonNode> hyperparameters) {
            String state = readState(snapshotInputs);
            SNAPSHOTS.incrementAndGet();
            return new StateValue(state);
        }

        @Override
        public StateValue createPatched(
                StateValue previous,
                AlgorithmParameterMetadata previousMetadata,
                AlgorithmParameterMetadata targetMetadata,
                ExecutionContext executionContext,
                Optional<LocalStateStorage> localStateStorage,
                Map<String, InputStream> patchInputs,
                Optional<JsonNode> hyperparameters) {
            String state = readState(patchInputs);
            PATCHES.incrementAndGet();
            return new StateValue(state);
        }

        private static void reset() {
            SNAPSHOTS.set(0);
            PATCHES.set(0);
        }

        private static int snapshotConstructions() {
            return SNAPSHOTS.get();
        }

        private static int patchApplications() {
            return PATCHES.get();
        }

        private static String readState(Map<String, InputStream> parameters) {
            try {
                String value = new String(parameters.get("value.txt").readAllBytes(), StandardCharsets.UTF_8);
                return Integer.toString(Integer.parseInt(value));
            } catch (IOException error) {
                throw new RuntimeException(error);
            }
        }
    }

    private static final class StateValue implements AutoCloseable {
        private final String value;
        private boolean closed;

        private StateValue(String value) {
            this.value = value;
        }

        public String value() {
            if (closed) {
                throw new IllegalStateException("Incremental state was closed while still in use");
            }
            return value;
        }

        @Override
        public void close() {
            closed = true;
        }
    }

    private record DelegatingStateRanker(ReplayableFeatureState<StateValue> state) implements Ranker<String, String> {
        @Override
        public RankingResponse<String> rank(RankingRequest<String, String> request) {
            return RankingResponse.newResponse(List.of(), Map.of("state", state.forRequest(request).value()));
        }
    }

    public static final class WideRootFactory implements CompositeAlgorithmFactory<Ranker<String, String>> {
        @Override
        public Ranker<String, String> create(
                ExecutionContext executionContext,
                Optional<LocalStateStorage> localStateStorage,
                Optional<JsonNode> hyperparameters,
                Map<String, java.io.InputStream> parameters,
                AlgorithmDependencies dependencies) {
            return new TestRanker("wide-root");
        }
    }

    public static final class BridgeFactory implements CompositeAlgorithmFactory<Ranker<String, String>> {
        private static final AtomicReference<String> observedMember = new AtomicReference<>();

        @Override
        public Ranker<String, String> create(
                ExecutionContext executionContext,
                Optional<LocalStateStorage> localStateStorage,
                Optional<JsonNode> hyperparameters,
                Map<String, java.io.InputStream> parameters,
                AlgorithmDependencies dependencies) {
            String member = dependencies.asMap().get("policy-slot")
                    .algorithmDefinition()
                    .algorithmId()
                    .algorithmName();
            if (!member.equals("child-a")) {
                throw new IllegalStateException("Unexpected policy member " + member);
            }
            observedMember.set(member);
            return new TestRanker("bridge");
        }
    }

    public static final class ChildFactory implements SimpleRankerFactory<String, String> {
        @Override
        @SuppressWarnings("removal")
        public Ranker<String, String> apply(Optional<JsonNode> hyperparameters) {
            return new TestRanker("child");
        }
    }

    public static final class BlockingCloseRankerFactory implements SimpleRankerFactory<String, String> {
        @Override
        @SuppressWarnings("removal")
        public Ranker<String, String> apply(Optional<JsonNode> hyperparameters) {
            return new BlockingCloseRanker();
        }
    }

    public static final class BadRootFactory implements SimpleTopKFactory<String, String> {
        @Override
        @SuppressWarnings("removal")
        public TopK<String, String> apply(Optional<JsonNode> hyperparameters) {
            return new ClosingTopK();
        }
    }

    public static final class FailingFactory implements SimpleRankerFactory<String, String> {
        @Override
        @SuppressWarnings("removal")
        public Ranker<String, String> apply(Optional<JsonNode> hyperparameters) {
            throw new IllegalStateException("Rejected test candidate");
        }
    }

    public static final class FailingCloseRankerFactory implements SimpleRankerFactory<String, String> {
        @Override
        @SuppressWarnings("removal")
        public Ranker<String, String> apply(Optional<JsonNode> hyperparameters) {
            return new FailingCloseRanker();
        }
    }

    private record TestRanker(String name) implements Ranker<String, String> {
        @Override
        public RankingResponse<String> rank(RankingRequest<String, String> request) {
            return RankingResponse.newResponse(List.of());
        }
    }

    private static final class FailingCloseRanker implements Ranker<String, String> {
        @Override
        public RankingResponse<String> rank(RankingRequest<String, String> request) {
            return RankingResponse.newResponse(List.of());
        }

        @Override
        public void close() {
            throw new IllegalStateException("test cleanup failed");
        }
    }

    private static final class BlockingCloseRanker implements Ranker<String, String> {
        private static final AtomicReference<CloseControl> currentControl = new AtomicReference<>();
        private final CloseControl closeControl = currentControl.get();

        private static void prepareClose() {
            currentControl.set(new CloseControl(new CountDownLatch(1), new CountDownLatch(1)));
        }

        private static boolean awaitClose() throws InterruptedException {
            return currentControl.get().started().await(10, TimeUnit.SECONDS);
        }

        private static boolean awaitClose(long timeout, TimeUnit unit) throws InterruptedException {
            return currentControl.get().started().await(timeout, unit);
        }

        private static void releaseClose() {
            CloseControl control = currentControl.get();
            if (control != null) {
                control.release().countDown();
            }
        }

        @Override
        public RankingResponse<String> rank(RankingRequest<String, String> request) {
            return RankingResponse.newResponse(List.of());
        }

        @Override
        public void close() {
            closeControl.started().countDown();
            try {
                if (!closeControl.release().await(10, TimeUnit.SECONDS)) {
                    throw new IllegalStateException("Timed out waiting to release algorithm close");
                }
            } catch (InterruptedException error) {
                Thread.currentThread().interrupt();
                throw new IllegalStateException("Interrupted while blocking algorithm close", error);
            }
        }

        private record CloseControl(CountDownLatch started, CountDownLatch release) {
        }
    }

    private static final class ClosingTopK implements TopK<String, String> {
        private static final AtomicInteger closeCalls = new AtomicInteger();

        @Override
        public TopKResponse<String> apply(TopKRequest<String> request) {
            return TopKResponse.newResponse(List.of());
        }

        @Override
        public void close() {
            closeCalls.incrementAndGet();
        }
    }
}
