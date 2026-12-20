package com.hotvect.onlineutils.serving;

import static org.junit.jupiter.api.Assertions.assertDoesNotThrow;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertInstanceOf;
import static org.junit.jupiter.api.Assertions.assertNotSame;
import static org.junit.jupiter.api.Assertions.assertNotNull;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmInstance;
import com.hotvect.api.algodefinition.common.CompositeAlgorithmFactory;
import com.hotvect.api.algodefinition.common.SimpleAlgorithmFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algorithms.Algorithm;
import com.hotvect.api.algorithms.Ranker;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.ranking.RankingResponse;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.execution.InputSemantic;
import com.hotvect.onlineutils.experimentmanagement.algodownload.AlgorithmDownloadClient;
import com.hotvect.onlineutils.experimentmanagement.algodownload.AlgorithmDownloader;
import com.hotvect.onlineutils.experimentmanagement.algodownload.DownloadedAlgorithmArtifact;
import com.hotvect.onlineutils.experimentmanagement.algodownload.DownloadedAlgorithmArtifacts;
import com.hotvect.onlineutils.experimentmanagement.algodownload.DownloadedAlgorithmParameters;
import com.hotvect.onlineutils.experimentmanagement.algodownload.ParameterArtifactMirror;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmMetadata;
import com.hotvect.onlineutils.hotdeploy.AlgorithmArtifactProvider;
import com.hotvect.onlineutils.hotdeploy.AlgorithmGraph;
import com.hotvect.onlineutils.hotdeploy.AlgorithmGraphDependencies;
import com.hotvect.onlineutils.hotdeploy.AlgorithmInstanceFactory;
import com.hotvect.onlineutils.hotdeploy.SharedNodeInterner;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import java.io.File;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Executors;
import java.util.concurrent.Future;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;
import java.util.function.BooleanSupplier;
import java.util.function.Function;
import java.util.zip.ZipEntry;
import java.util.zip.ZipOutputStream;
import java.util.jar.JarEntry;
import java.util.jar.JarOutputStream;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

class AlgorithmRepositoryTest {
    private static final ExecutionContext ONLINE = ExecutionContext.realtime(InputSemantic.ONLINE);

    @TempDir
    Path tempDir;

    @Test
    void reusesTheGraphWhileACandidateCanStillReachIt() {
        CountingAlgorithmDownloader downloader = new CountingAlgorithmDownloader(tempDir);

        try (AlgorithmRepository repository = repository(downloader);
                AlgorithmRepository.CachedAlgorithmGraph first = acquire(repository, algorithmMetadata("parameter-1"));
                AlgorithmRepository.CachedAlgorithmGraph second = acquire(repository, algorithmMetadata("parameter-1"))) {

            assertNotSame(first, second);
            assertSame(first.instance(), second.instance());
            assertEquals(1, downloader.jarDownloadCount());
            assertEquals(1, downloader.algorithmLoadCount());
            assertFalse(assertInstanceOf(TestAlgorithm.class, first.instance().algorithm()).isClosed());
        }
    }

    @Test
    void reusesPublishedIdentityAcrossDifferentArtifactLocations() {
        CountingAlgorithmDownloader downloader = new CountingAlgorithmDownloader(tempDir);
        AlgorithmMetadata firstLocation = algorithmMetadata(
                "parameter-1",
                "s3://first/test-algorithm.jar",
                "s3://first/parameter-1.zip");
        AlgorithmMetadata secondLocation = algorithmMetadata(
                "parameter-1",
                "s3://second/test-algorithm.jar",
                "s3://second/parameter-1.zip");

        try (AlgorithmRepository repository = repository(downloader);
                AlgorithmRepository.CachedAlgorithmGraph first = acquire(repository, firstLocation);
                AlgorithmRepository.CachedAlgorithmGraph second = acquire(repository, secondLocation)) {

            assertNotSame(first, second);
            assertSame(first.instance(), second.instance());
            assertEquals(1, downloader.jarDownloadCount());
            assertEquals(1, downloader.algorithmLoadCount());
        }
    }

    @Test
    void suppliesContainerBindingsOnlyToGraphsThatDeclareThem() {
        AlgorithmMetadata rootMetadata = parameterlessMetadata("root", "s3://bucket/root.jar");
        AlgorithmMetadata policyMetadata = parameterlessMetadata("policy", "s3://bucket/policy.jar");
        SharedProviderDownloader downloader = new SharedProviderDownloader(
                tempDir,
                Map.of(
                        rootMetadata.algorithmId(), applicationBoundArtifactDefinitions(rootMetadata),
                        policyMetadata.algorithmId(), Map.of(
                                "policy-algorithm-definition.json",
                                """
                                        {
                                          "algorithm_name": "policy",
                                          "algorithm_version": "1",
                                          "algorithm_factory_classname": "%s"
                                        }
                                        """.formatted(TestAlgorithmFactory.class.getName()))));
        AlgorithmInstance<TestAlgorithm> containerEncoder =
                AlgorithmInstance.externalAlgorithm("encoder", TestAlgorithm.class, new TestAlgorithm());

        try (AlgorithmRepository repository = new AlgorithmRepository(
                        downloader,
                        new ParameterArtifactMirror(tempDir.resolve("published-parameters")),
                        null,
                        new AlgorithmDependencies(Map.of("encoder", containerEncoder)));
                AlgorithmRepository.AlgorithmArtifactInspection rootInspection =
                        repository.inspectAlgorithm(rootMetadata);
                AlgorithmRepository.AlgorithmArtifactInspection policyInspection =
                        repository.inspectAlgorithm(policyMetadata);
                AlgorithmRepository.SharedArtifactCatalog sharedArtifacts = repository.sharedArtifactCatalog(
                        List.of(rootInspection, policyInspection), ONLINE, null, Map.of());
                AlgorithmRepository.CachedAlgorithmGraph policy = repository.acquireComposedAlgorithm(
                        policyInspection,
                        Map.of(),
                        sharedArtifacts,
                        ExecutionContext.realtime(InputSemantic.ONLINE));
                AlgorithmRepository.CachedAlgorithmGraph root = repository.acquireComposedAlgorithm(
                        rootInspection,
                        Map.of(),
                        sharedArtifacts,
                        ExecutionContext.realtime(InputSemantic.ONLINE))) {

            assertTrue(dependencies(policy.instance()).isEmpty());
            assertSame(
                    containerEncoder,
                    dependencies(root.instance()).asMap().get("encoder"));
        }
    }

    @Test
    void rejectsSharedProvidersFoundOnlyInsideParentArtifacts() {
        AlgorithmMetadata root = parameterlessMetadata("root", "s3://bucket/root.jar");
        SharedProviderDownloader downloader = new SharedProviderDownloader(tempDir,
                Map.of(root.algorithmId(), artifactDefinitions(root, CanonicalSharedFactory.class)));
        try (AlgorithmRepository repository = repository(downloader);
                var inspection = repository.inspectAlgorithm(root)) {
            assertEquals(java.util.Set.of(new AlgorithmId("shared", "1")), inspection.sharedDependencies());
            var failure = assertThrows(IllegalArgumentException.class,
                    () -> repository.sharedArtifactCatalog(List.of(inspection), ONLINE, null, Map.of()));
            assertTrue(failure.getMessage().contains("independently selected artifact"));
        }
    }

    @Test
    void refreshesStandaloneSharedParametersAcrossUnchangedParents() {
        SimpleMeterRegistry meterRegistry = new SimpleMeterRegistry();
        AlgorithmMetadata first = new AlgorithmMetadata("first", "1", "training_cutoff_time_20000815T000000Z-parent-p1",
                "s3://bucket/first.jar", "s3://bucket/parent-p1.zip");
        AlgorithmMetadata second = parameterlessMetadata("second", "s3://bucket/second.jar");
        AlgorithmMetadata shared1 = new AlgorithmMetadata("shared", "1", "training_cutoff_time_20000815T000000Z-shared-p1",
                "s3://bucket/shared.jar", "s3://bucket/shared-p1.zip");
        AlgorithmMetadata shared2 = new AlgorithmMetadata("shared", "1", "training_cutoff_time_20000815T000000Z-shared-p2",
                "s3://bucket/shared.jar", "s3://bucket/shared-p2.zip");
        Map<AlgorithmId, Map<String, String>> definitions = Map.of(
                first.algorithmId(), artifactDefinitions(first, OtherSharedFactory.class),
                second.algorithmId(), artifactDefinitions(second, OtherSharedFactory.class),
                shared1.algorithmId(), standaloneDefinition("shared", "1", ParameterizedCanonicalSharedFactory.class, "{}"));
        SharedProviderDownloader downloader = new SharedProviderDownloader(tempDir, definitions, metadata ->
                metadata.algorithmName().equals("shared")
                        ? Map.of("shared/algorithm-parameters.json", parameterMetadata("shared", "1", metadata.latestAlgorithmParameter()),
                                "shared/model.parameter", metadata.latestAlgorithmParameter())
                        : Map.of("first/algorithm-parameters.json", parameterMetadata("first", "1", "training_cutoff_time_20000815T000000Z-parent-p1"),
                                "shared/algorithm-parameters.json", parameterMetadata("shared", "1", "training_cutoff_time_20000815T000000Z-not-a-provider"),
                                "shared/model.parameter", "must-not-be-selected"));
        try (AlgorithmRepository repository = new AlgorithmRepository(
                        downloader,
                        new ParameterArtifactMirror(tempDir.resolve("published-parameters")),
                        meterRegistry,
                        AlgorithmDependencies.empty());
                var a = repository.inspectAlgorithm(first);
                var b = repository.inspectAlgorithm(second);
                var c1 = repository.inspectAlgorithm(shared1);
                var oldCatalog = repository.sharedArtifactCatalog(List.of(a, b, c1), ONLINE, null, Map.of());
                var oldA = repository.acquireComposedAlgorithm(a, Map.of(), oldCatalog, ExecutionContext.realtime(InputSemantic.ONLINE));
                var oldB = repository.acquireComposedAlgorithm(b, Map.of(), oldCatalog, ExecutionContext.realtime(InputSemantic.ONLINE));
                var c2 = repository.inspectAlgorithm(shared2);
                var newCatalog = repository.sharedArtifactCatalog(List.of(a, b, c2), ONLINE, null, Map.of());
                var newA = repository.acquireComposedAlgorithm(a, Map.of(), newCatalog, ExecutionContext.realtime(InputSemantic.ONLINE));
                var newB = repository.acquireComposedAlgorithm(b, Map.of(), newCatalog, ExecutionContext.realtime(InputSemantic.ONLINE))) {
            var oldShared = dependencies(oldA.instance()).asMap().get("shared");
            var newShared = dependencies(newA.instance()).asMap().get("shared");
            assertSame(oldShared, dependencies(oldB.instance()).asMap().get("shared"));
            assertSame(newShared, dependencies(newB.instance()).asMap().get("shared"));
            assertNotSame(oldShared, newShared);
            assertNotSame(oldA.instance(), newA.instance());
            assertNotSame(oldB.instance(), newB.instance());
            assertSame(oldA.rootArtifactClassLoader(), newA.rootArtifactClassLoader());
            assertEquals("training_cutoff_time_20000815T000000Z-parent-p1", newA.instance().algorithmParameterMetadata().parameterId());
            assertEquals("training_cutoff_time_20000815T000000Z-shared-p1", ((ParameterizedSharedAlgorithm) oldShared.algorithm()).parameter());
            assertEquals("training_cutoff_time_20000815T000000Z-shared-p2", ((ParameterizedSharedAlgorithm) newShared.algorithm()).parameter());
            assertNotNull(parameterAgeGauge(meterRegistry, "shared@1", "training_cutoff_time_20000815T000000Z-shared-p1"));
            assertNotNull(parameterAgeGauge(meterRegistry, "shared@1", "training_cutoff_time_20000815T000000Z-shared-p2"));
            assertEquals(3, downloader.parameterDownloadCount());
            int downloads = downloader.parameterDownloadCount();
            try (var unchanged = repository.sharedArtifactCatalog(List.of(a, b, c2), ONLINE, null, Map.of());
                    var retained = repository.acquireComposedAlgorithm(a, Map.of(), unchanged, ExecutionContext.realtime(InputSemantic.ONLINE))) {
                assertSame(newA.instance(), retained.instance());
                assertEquals(downloads, downloader.parameterDownloadCount());
            }
        }
        assertNull(meterRegistry.find("ems.algorithm_parameter.age").gauge());
        assertTrue(downloader.stagedJars().stream().noneMatch(Files::exists));
        assertTrue(downloader.parameterFiles.values().stream().flatMap(List::stream).noneMatch(Files::exists));
    }

    @Test
    void retainsParameterArchivesAfterPreparationUntilTheLastGraphReleasesThem() {
        AlgorithmMetadata parent = sharedParentMetadata("training_cutoff_time_20000815T000000Z-parent-p1", "s3://bucket/parent-p1.zip");
        AlgorithmMetadata shared1 = sharedMetadata("training_cutoff_time_20000815T000000Z-shared-p1");
        AlgorithmMetadata shared2 = sharedMetadata("training_cutoff_time_20000815T000000Z-shared-p2");
        SharedProviderDownloader downloader = archiveRefreshDownloader(parent, shared1);
        try (AlgorithmRepository repository = repository(downloader);
                var old = acquireSharedParent(repository, parent, shared1);
                var current = acquireSharedParent(repository, parent, shared2);
                var held = old.retain()) {
            assertNotSame(old.instance(), current.instance());
            assertEquals(1, downloader.parameterFiles.get(parent).size());
            Path archive = downloader.parameterFiles.get(parent).getFirst();
            assertTrue(Files.exists(archive));
            old.close();
            current.close();
            assertTrue(Files.exists(archive));
            assertFalse(Files.exists(downloader.parameterFiles.get(shared2).getFirst()));
            held.close();
            assertFalse(Files.exists(archive));
            assertFalse(Files.exists(downloader.parameterFiles.get(shared1).getFirst()));
            assertNoRegisteredOwners(repository);
        }
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void downloadsASeparateArchiveWhenParentIdentityOrSourceChanges(boolean changeIdentity) {
        AlgorithmMetadata parent = sharedParentMetadata("training_cutoff_time_20000815T000000Z-parent-p1", "s3://bucket/parent-p1.zip");
        AlgorithmMetadata replacement = sharedParentMetadata(
                changeIdentity ? "training_cutoff_time_20000815T000000Z-parent-p2" : "training_cutoff_time_20000815T000000Z-parent-p1", "s3://other/parent.zip");
        AlgorithmMetadata shared1 = sharedMetadata("training_cutoff_time_20000815T000000Z-shared-p1");
        AlgorithmMetadata shared2 = sharedMetadata("training_cutoff_time_20000815T000000Z-shared-p2");
        SharedProviderDownloader downloader = archiveRefreshDownloader(parent, shared1);
        try (AlgorithmRepository repository = repository(downloader);
                var old = acquireSharedParent(repository, parent, shared1);
                var current = acquireSharedParent(repository, replacement, shared2)) {
            assertEquals(replacement.latestAlgorithmParameter(),
                    current.instance().algorithmParameterMetadata().parameterId());
            assertEquals(1, downloader.parameterFiles.get(parent).size());
            assertEquals(1, downloader.parameterFiles.get(replacement).size());
            old.close();
            assertFalse(Files.exists(downloader.parameterFiles.get(parent).getFirst()));
            assertTrue(Files.exists(downloader.parameterFiles.get(replacement).getFirst()));
        }
        assertTrue(downloader.parameterFiles.values().stream().flatMap(List::stream).noneMatch(Files::exists));
    }

    @Test
    void failedPreparationReleasesItsArchivesWithoutDeletingTheActiveParentsArchive() {
        AlgorithmMetadata parent = sharedParentMetadata("training_cutoff_time_20000815T000000Z-parent-p1", "s3://bucket/parent-p1.zip");
        AlgorithmMetadata shared = sharedMetadata("training_cutoff_time_20000815T000000Z-shared-p1");
        AlgorithmMetadata broken = sharedMetadata("training_cutoff_time_20000815T000000Z-broken");
        SharedProviderDownloader downloader = archiveRefreshDownloader(parent, shared);
        try (AlgorithmRepository repository = repository(downloader);
                var active = acquireSharedParent(repository, parent, shared)) {
            assertThrows(RuntimeException.class, () -> acquireSharedParent(repository, parent, broken));
            assertEquals(1, downloader.parameterFiles.get(parent).size());
            assertTrue(Files.exists(downloader.parameterFiles.get(parent).getFirst()));
            assertFalse(Files.exists(downloader.parameterFiles.get(broken).getFirst()));
            assertEquals("training_cutoff_time_20000815T000000Z-shared-p1", ((ParameterizedSharedAlgorithm)
                    dependencies(active.instance()).asMap().get("shared").algorithm()).parameter());
        }
        assertTrue(downloader.parameterFiles.values().stream().flatMap(List::stream).noneMatch(Files::exists));
    }

    private static AlgorithmMetadata sharedParentMetadata(String parameterId, String source) {
        return new AlgorithmMetadata("first", "1", parameterId, "s3://bucket/first.jar", source);
    }

    private static AlgorithmMetadata sharedMetadata(String parameterId) {
        return new AlgorithmMetadata("shared", "1", parameterId,
                "s3://bucket/shared.jar", "s3://bucket/" + parameterId + ".zip");
    }

    private SharedProviderDownloader archiveRefreshDownloader(AlgorithmMetadata parent, AlgorithmMetadata shared) {
        return new SharedProviderDownloader(tempDir, Map.of(
                parent.algorithmId(), artifactDefinitions(parent, OtherSharedFactory.class),
                shared.algorithmId(), standaloneDefinition("shared", "1", ParameterizedCanonicalSharedFactory.class, "{}")),
                metadata -> {
                    String name = metadata.algorithmName();
                    var entries = new LinkedHashMap<String, String>();
                    entries.put(name + "/algorithm-parameters.json",
                            parameterMetadata(name, "1", metadata.latestAlgorithmParameter()));
                    if (!metadata.latestAlgorithmParameter().equals("training_cutoff_time_20000815T000000Z-broken")) {
                        entries.put(name + "/model.parameter", metadata.latestAlgorithmParameter());
                    }
                    return entries;
                });
    }

    private static AlgorithmRepository.CachedAlgorithmGraph acquireSharedParent(
            AlgorithmRepository repository, AlgorithmMetadata parent, AlgorithmMetadata shared) {
        try (var root = repository.inspectAlgorithm(parent);
                var child = repository.inspectAlgorithm(shared);
                var catalog = repository.sharedArtifactCatalog(List.of(root, child), ONLINE, null, Map.of())) {
            return repository.acquireComposedAlgorithm(root, Map.of(), catalog, ONLINE);
        }
    }

    @Test
    void independentlyRegisteredSharedInstanceLivesUntilItsLastParentReleasesIt() throws Exception {
        CanonicalSharedFactory.reset();
        AlgorithmMetadata first = parameterlessMetadata("first", "s3://bucket/first.jar");
        AlgorithmMetadata second = parameterlessMetadata("second", "s3://bucket/second.jar");
        AlgorithmMetadata shared = parameterlessMetadata("shared", "s3://bucket/shared.jar");
        SharedProviderDownloader downloader = new SharedProviderDownloader(tempDir, Map.of(
                first.algorithmId(), artifactDefinitions(first, OtherSharedFactory.class),
                second.algorithmId(), artifactDefinitions(second, OtherSharedFactory.class),
                shared.algorithmId(), standaloneDefinition("shared", "1", CanonicalSharedFactory.class, "{}")));
        try (AlgorithmRepository repository = repository(downloader)) {
            AlgorithmRepository.CachedAlgorithmGraph a;
            AlgorithmRepository.CachedAlgorithmGraph b;
            CanonicalSharedAlgorithm instance;
            try (var ai = repository.inspectAlgorithm(first);
                    var bi = repository.inspectAlgorithm(second);
                    var ci = repository.inspectAlgorithm(shared);
                    var catalog = repository.sharedArtifactCatalog(List.of(ai, bi, ci), ONLINE, null, Map.of())) {
                a = repository.acquireComposedAlgorithm(ai, Map.of(), catalog, ExecutionContext.realtime(InputSemantic.ONLINE));
                b = repository.acquireComposedAlgorithm(bi, Map.of(), catalog, ExecutionContext.realtime(InputSemantic.ONLINE));
                instance = (CanonicalSharedAlgorithm) dependencies(a.instance()).asMap().get("shared").algorithm();
                assertSame(instance, dependencies(b.instance()).asMap().get("shared").algorithm());
                assertEquals(1, CanonicalSharedFactory.constructionCount());
            }
            a.close();
            assertFalse(instance.isClosed());
            List<AlgorithmRepository.CachedAlgorithmGraph> leases = new ArrayList<>();
            leases.add(b);
            for (int index = 0; index < 31; index++) {
                leases.add(b.retain());
            }
            closeConcurrently(leases);
            assertEquals(1, instance.closeCallCount());
            assertNoRegisteredOwners(repository);
        }
    }

    @Test
    void rejectsSlotsInsideIndependentlySelectedSharedAlgorithms() {
        AlgorithmMetadata root = parameterlessMetadata("root", "s3://bucket/root.jar");
        AlgorithmMetadata shared = parameterlessMetadata("shared", "s3://bucket/shared.jar");
        SharedProviderDownloader downloader = new SharedProviderDownloader(tempDir, Map.of(
                root.algorithmId(), artifactDefinitions(root, CanonicalSharedFactory.class),
                shared.algorithmId(), standaloneDefinition("shared", "1", NestedSharedFactory.class,
                        "{\"injected\":{\"scope\":\"slot\"}}")));
        try (AlgorithmRepository repository = repository(downloader);
                var r = repository.inspectAlgorithm(root);
                var s = repository.inspectAlgorithm(shared)) {
            var failure = assertThrows(IllegalArgumentException.class,
                    () -> repository.sharedArtifactCatalog(List.of(r, s), ONLINE, null, Map.of()));
            assertTrue(failure.getMessage().contains("cannot contain slot dependency"));
        }
    }

    @Test
    void independentDiamondRetainsItsLeafUntilBothParentsReleaseIt() {
        CanonicalSharedFactory.reset();
        AlgorithmMetadata first = parameterlessMetadata("first", "s3://bucket/first.jar");
        AlgorithmMetadata second = parameterlessMetadata("second", "s3://bucket/second.jar");
        AlgorithmMetadata left = parameterlessMetadata("left", "s3://bucket/left.jar");
        AlgorithmMetadata right = parameterlessMetadata("right", "s3://bucket/right.jar");
        AlgorithmMetadata leaf = parameterlessMetadata("leaf", "s3://bucket/leaf.jar");
        SharedProviderDownloader downloader = new SharedProviderDownloader(tempDir, Map.of(
                first.algorithmId(), standaloneDefinition("first", "1", NestedSharedFactory.class,
                        "{\"left@1\":{\"scope\":\"shared\"},\"right@1\":{\"scope\":\"shared\"}}"),
                second.algorithmId(), standaloneDefinition("second", "1", NestedSharedFactory.class,
                        "{\"right@1\":{\"scope\":\"shared\"}}"),
                left.algorithmId(), standaloneDefinition("left", "1", NestedSharedFactory.class,
                        "{\"leaf@1\":{\"scope\":\"shared\"}}"),
                right.algorithmId(), standaloneDefinition("right", "1", NestedSharedFactory.class,
                        "{\"leaf@1\":{\"scope\":\"shared\"}}"),
                leaf.algorithmId(), standaloneDefinition("leaf", "1", CanonicalSharedFactory.class, "{}")));
        try (AlgorithmRepository repository = repository(downloader)) {
            AlgorithmRepository.CachedAlgorithmGraph a;
            AlgorithmRepository.CachedAlgorithmGraph b;
            CanonicalSharedAlgorithm instance;
            try (var ai = repository.inspectAlgorithm(first);
                 var bi = repository.inspectAlgorithm(second);
                 var li = repository.inspectAlgorithm(left);
                 var ri = repository.inspectAlgorithm(right);
                 var fi = repository.inspectAlgorithm(leaf);
                 var catalog = repository.sharedArtifactCatalog(List.of(ai, bi, li, ri, fi), ExecutionContext.realtime(InputSemantic.ONLINE), null, Map.of())) {
                a = repository.acquireComposedAlgorithm(ai, Map.of(), catalog, ExecutionContext.realtime(InputSemantic.ONLINE));
                b = repository.acquireComposedAlgorithm(bi, Map.of(), catalog, ExecutionContext.realtime(InputSemantic.ONLINE));
                var leftNode = dependencies(a.instance()).asMap().get("left");
                var rightNode = dependencies(a.instance()).asMap().get("right");
                assertSame(rightNode, dependencies(b.instance()).asMap().get("right"));
                assertSame(dependencies(leftNode).asMap().get("leaf"), dependencies(rightNode).asMap().get("leaf"));
                instance = (CanonicalSharedAlgorithm) dependencies(leftNode).asMap().get("leaf").algorithm();
                assertEquals(1, CanonicalSharedFactory.constructionCount());
            }
            a.close();
            assertFalse(instance.isClosed());
            b.close();
            assertEquals(1, instance.closeCallCount());
            assertNoRegisteredOwners(repository);
            assertTrue(downloader.stagedJars().stream().noneMatch(Files::exists));
        }
    }

    @Test
    void independentSharedClosureReceivesItsDeclaredApplicationBinding() {
        AlgorithmMetadata root = parameterlessMetadata("root", "s3://bucket/root.jar");
        AlgorithmMetadata shared = parameterlessMetadata("shared", "s3://bucket/shared.jar");
        SharedProviderDownloader downloader = new SharedProviderDownloader(tempDir, Map.of(
                root.algorithmId(), standaloneDefinition("root", "1", NestedSharedFactory.class,
                        "{\"shared@1\":{\"scope\":\"shared\"}}"),
                shared.algorithmId(), standaloneDefinition("shared", "1", NestedSharedFactory.class,
                        "{\"encoder\":{}}")));
        AlgorithmInstance<TestAlgorithm> encoder =
                AlgorithmInstance.externalAlgorithm("encoder", TestAlgorithm.class, new TestAlgorithm());
        try (AlgorithmRepository repository = new AlgorithmRepository(
                    downloader, new ParameterArtifactMirror(tempDir.resolve("published-parameters")),
                    null, new AlgorithmDependencies(Map.of("encoder", encoder)));
             var ri = repository.inspectAlgorithm(root);
             var si = repository.inspectAlgorithm(shared);
             var catalog = repository.sharedArtifactCatalog(List.of(ri, si), ExecutionContext.realtime(InputSemantic.ONLINE), null, Map.of());
             var graph = repository.acquireComposedAlgorithm(ri, Map.of(), catalog, ExecutionContext.realtime(InputSemantic.ONLINE))) {
            var sharedNode = dependencies(graph.instance()).asMap().get("shared");
            assertSame(encoder, dependencies(sharedNode).asMap().get("encoder"));
            assertSame(encoder, dependencies(graph.instance()).asMap().get("encoder"));
        }
        assertFalse(encoder.algorithm().isClosed());
        assertTrue(downloader.stagedJars().stream().noneMatch(Files::exists));
    }

    @Test
    void independentVersionsKeepSeparateArtifactLoadersAcrossRepeatedChanges() {
        Map<AlgorithmId, Map<String, String>> definitions = new LinkedHashMap<>();
        for (int version = 1; version <= 8; version++) {
            String value = Integer.toString(version);
            definitions.put(new AlgorithmId("shared", value),
                    standaloneDefinition("shared", value, CanonicalSharedFactory.class, "{}"));
        }
        SharedProviderDownloader downloader = new SharedProviderDownloader(tempDir, definitions);
        try (AlgorithmRepository repository = repository(downloader)) {
            for (int version = 1; version < 8; version++) {
                AlgorithmMetadata first = new AlgorithmMetadata("shared", Integer.toString(version), null,
                        "s3://bucket/shared-" + version + ".jar", null);
                AlgorithmMetadata second = new AlgorithmMetadata("shared", Integer.toString(version + 1), null,
                        "s3://bucket/shared-" + (version + 1) + ".jar", null);
                CanonicalSharedAlgorithm a;
                CanonicalSharedAlgorithm b;
                try (var ai = repository.inspectAlgorithm(first);
                     var bi = repository.inspectAlgorithm(second);
                     var catalog = repository.sharedArtifactCatalog(List.of(ai, bi), ExecutionContext.realtime(InputSemantic.ONLINE), null, Map.of());
                     var ag = repository.acquireComposedAlgorithm(ai, Map.of(), catalog, ExecutionContext.realtime(InputSemantic.ONLINE));
                     var bg = repository.acquireComposedAlgorithm(bi, Map.of(), catalog, ExecutionContext.realtime(InputSemantic.ONLINE))) {
                    assertNotSame(ag.rootArtifactClassLoader(), bg.rootArtifactClassLoader());
                    a = (CanonicalSharedAlgorithm) ag.instance().algorithm();
                    b = (CanonicalSharedAlgorithm) bg.instance().algorithm();
                    assertNotSame(a, b);
                }
                assertEquals(1, a.closeCallCount());
                assertEquals(1, b.closeCallCount());
                assertNoRegisteredOwners(repository);
                assertTrue(downloader.stagedJars().stream().noneMatch(Files::exists));
            }
        }
    }

    @Test
    void rejectsConflictingIndependentSelectionsForOneSharedIdentity() {
        AlgorithmMetadata root = parameterlessMetadata("root", "s3://bucket/root.jar");
        AlgorithmMetadata shared = parameterlessMetadata("shared", "s3://bucket/shared.jar");
        SharedProviderDownloader downloader = new SharedProviderDownloader(tempDir, Map.of(
                root.algorithmId(), artifactDefinitions(root, CanonicalSharedFactory.class),
                shared.algorithmId(), standaloneDefinition("shared", "1", CanonicalSharedFactory.class, "{}")));
        try (AlgorithmRepository repository = repository(downloader);
                var r = repository.inspectAlgorithm(root);
                var s = repository.inspectAlgorithm(shared)) {
            assertThrows(
                    IllegalArgumentException.class,
                    () -> repository.sharedArtifactCatalog(List.of(r, s, s), ONLINE, null, Map.of()));
        }
    }

    private static Map<String, String> standaloneDefinition(String name, String version, Class<?> factory, String dependencies) {
        return Map.of(name + "-algorithm-definition.json", """
                {"algorithm_name":"%s","algorithm_version":"%s","algorithm_factory_classname":"%s","dependencies":%s}
                """.formatted(name, version, factory.getName(), dependencies));
    }

    @Test
    void refreshesTransitiveSharedDependenciesWithoutChangingAncestorPublications() {
        AlgorithmMetadata root = parameterlessMetadata("root", "s3://bucket/root.jar");
        AlgorithmMetadata middle = new AlgorithmMetadata("middle", "1", "training_cutoff_time_20000815T000000Z-middle-p1",
                "s3://bucket/middle.jar", "s3://bucket/middle-p1.zip");
        AlgorithmMetadata leaf1 = new AlgorithmMetadata("leaf", "1", "training_cutoff_time_20000815T000000Z-p1", "s3://bucket/leaf.jar", "s3://bucket/p1.zip");
        AlgorithmMetadata leaf2 = new AlgorithmMetadata("leaf", "1", "training_cutoff_time_20000815T000000Z-p2", "s3://bucket/leaf.jar", "s3://bucket/p2.zip");
        SharedProviderDownloader downloader = new SharedProviderDownloader(tempDir, Map.of(
                root.algorithmId(), standaloneDefinition("root", "1", NestedSharedFactory.class,
                        "{\"middle@1\":{\"scope\":\"shared\"}}"),
                middle.algorithmId(), standaloneDefinition("middle", "1", NestedSharedFactory.class,
                        "{\"leaf@1\":{\"scope\":\"shared\"}}"),
                leaf1.algorithmId(), standaloneDefinition("leaf", "1", ParameterizedCanonicalSharedFactory.class, "{}")),
                selected -> Map.of(selected.algorithmName() + "/algorithm-parameters.json",
                        parameterMetadata(selected.algorithmName(), "1", selected.latestAlgorithmParameter()),
                        selected.algorithmName() + "/model.parameter", selected.latestAlgorithmParameter()));
        try (AlgorithmRepository repository = repository(downloader);
             var r = repository.inspectAlgorithm(root);
             var m = repository.inspectAlgorithm(middle);
             var l1 = repository.inspectAlgorithm(leaf1);
             var firstCatalog = repository.sharedArtifactCatalog(List.of(r, m, l1), ONLINE, null, Map.of());
             var first = repository.acquireComposedAlgorithm(r, Map.of(), firstCatalog, ONLINE)) {
            firstCatalog.close();
            try (var l2 = repository.inspectAlgorithm(leaf2);
                 var secondCatalog = repository.sharedArtifactCatalog(List.of(r, m, l2), ONLINE, null, Map.of());
                 var second = repository.acquireComposedAlgorithm(r, Map.of(), secondCatalog, ONLINE)) {
                var firstMiddle = dependencies(first.instance()).asMap().get("middle");
                var secondMiddle = dependencies(second.instance()).asMap().get("middle");
                assertNotSame(first.instance(), second.instance());
                assertNotSame(firstMiddle, secondMiddle);
                assertEquals("training_cutoff_time_20000815T000000Z-p1", dependencies(firstMiddle).asMap().get("leaf").algorithmParameterMetadata().parameterId());
                assertEquals("training_cutoff_time_20000815T000000Z-p2", dependencies(secondMiddle).asMap().get("leaf").algorithmParameterMetadata().parameterId());
                assertEquals(1, downloader.parameterFiles.get(middle).size());
                assertEquals(3, downloader.parameterDownloadCount());
            }
        }
        assertTrue(downloader.stagedJars().stream().noneMatch(Files::exists));
        assertTrue(downloader.parameterFiles.values().stream().flatMap(List::stream).noneMatch(Files::exists));
    }

    @Test
    void loadsAndReusesParameterlessAlgorithmGraphs() {
        CountingAlgorithmDownloader downloader = new CountingAlgorithmDownloader(tempDir);
        SimpleMeterRegistry meterRegistry = new SimpleMeterRegistry();

        try (AlgorithmRepository repository = new AlgorithmRepository(
                        downloader,
                        new ParameterArtifactMirror(tempDir.resolve("published-parameters")),
                        meterRegistry,
                        AlgorithmDependencies.empty());
                AlgorithmRepository.CachedAlgorithmGraph first = acquire(repository, parameterlessAlgorithmMetadata());
                AlgorithmRepository.CachedAlgorithmGraph second = acquire(repository, parameterlessAlgorithmMetadata())) {

            assertNotSame(first, second);
            assertSame(first.instance(), second.instance());
            assertEquals(1, downloader.jarDownloadCount());
            assertEquals(1, downloader.algorithmLoadCount());
            assertTrue(meterRegistry.getMeters().isEmpty());
        }
    }

    @Test
    void keepsOneParameterAgeGaugeUntilEveryGraphLeaseIsReleased() {
        SimpleMeterRegistry meterRegistry = new SimpleMeterRegistry();
        AlgorithmRepository.AlgorithmAgeMetrics metrics =
                new AlgorithmRepository.AlgorithmAgeMetrics(meterRegistry, new Object());
        Instant ranAt = Instant.now().minusSeconds(60);

        AlgorithmRepository.AlgorithmAgeMetricLease first =
                metrics.acquire("test-algorithm@1.0.0", "parameter-1", ranAt);
        AlgorithmRepository.AlgorithmAgeMetricLease second =
                metrics.acquire("test-algorithm@1.0.0", "parameter-1", ranAt);

        assertEquals(1, meterRegistry.getMeters().size());
        assertTrue(Double.isFinite(parameterAgeGauge(meterRegistry).value()));

        first.close();

        assertNotNull(parameterAgeGauge(meterRegistry));
        assertTrue(Double.isFinite(parameterAgeGauge(meterRegistry).value()));

        second.close();

        assertNull(meterRegistry.find("ems.algorithm_parameter.age").gauge());
        metrics.close();
    }

    @Test
    void rejectsParameterizedGraphsWithoutParameterMetadata() {
        CountingAlgorithmDownloader downloader = new CountingAlgorithmDownloader(tempDir, true);

        try (AlgorithmRepository repository = repository(downloader)) {
            IllegalStateException error = assertThrows(
                    IllegalStateException.class,
                    () -> acquire(repository, algorithmMetadata("parameter-1")));

            assertEquals(
                    "Parameterized algorithm loaded without parameter metadata for test-algorithm@1.0.0",
                    error.getMessage());
        }
    }

    @Test
    void closesTheGraphAndArtifactWhenTheirLastLeaseIsReleased() {
        CountingAlgorithmDownloader downloader = new CountingAlgorithmDownloader(tempDir);

        try (AlgorithmRepository repository = repository(downloader)) {
            GraphObservation observation = observeGraph(repository, "parameter-1");
            Path stagedJar = downloader.stagedJars().getFirst();

            observation.graph().close();

            assertTrue(observation.algorithm().isClosed());
            assertFalse(Files.exists(stagedJar));
            assertEquals(1, observation.algorithm().closeCallCount());
            assertNoRegisteredOwners(repository);
        }
    }

    @Test
    void concurrentLeaseReleaseClosesTheGraphAndArtifactExactlyOnce() throws Exception {
        CountingAlgorithmDownloader downloader = new CountingAlgorithmDownloader(tempDir);
        try (AlgorithmRepository repository = repository(downloader)) {
            GraphObservation observation = observeGraph(repository, "parameter-1");
            List<AlgorithmRepository.CachedAlgorithmGraph> leases = new ArrayList<>();
            leases.add(observation.graph());
            for (int index = 0; index < 31; index++) {
                leases.add(observation.graph().retain());
            }

            closeConcurrently(leases);

            assertTrue(observation.algorithm().isClosed());
            assertEquals(1, observation.algorithm().closeCallCount());
            assertNoRegisteredOwners(repository);
            assertTrue(downloader.stagedJars().stream().noneMatch(Files::exists));
            assertThrows(IllegalStateException.class, observation.graph()::retain);
        }
    }

    @Test
    void sharesOneArtifactAcrossRetainedParameterGraphs() {
        CountingAlgorithmDownloader downloader = new CountingAlgorithmDownloader(tempDir);

        try (AlgorithmRepository repository = repository(downloader)) {
            SharedGraphObservation observation = observeSharedGraphs(repository);
            Path stagedJar = downloader.stagedJars().getFirst();

            assertEquals(1, downloader.jarDownloadCount());
            assertEquals(2, downloader.algorithmLoadCount());
            assertTrue(Files.exists(stagedJar));

            observation.firstGraph().close();

            assertTrue(observation.firstAlgorithm().isClosed());
            assertFalse(observation.secondAlgorithm().isClosed());
            assertTrue(Files.exists(stagedJar));

            observation.secondGraph().close();
            assertTrue(observation.secondAlgorithm().isClosed());
            assertFalse(Files.exists(stagedJar));
        }
    }

    @Test
    void independentlyReleasedGraphsCanCleanUpConcurrently() throws Exception {
        CountingAlgorithmDownloader downloader = new CountingAlgorithmDownloader(tempDir);

        try (AlgorithmRepository repository = repository(downloader)) {
            BlockedCleanupObservation observation = observeBlockedCleanup(repository);
            Path blockedJar = downloader.stagedJars().getFirst();
            Thread blockedCleanup = Thread.ofVirtual().start(observation.blockedGraph()::close);
            try {
                await(observation.blockedAlgorithm()::closeStarted);

                observation.otherGraph().close();

                assertTrue(observation.otherAlgorithm().isClosed());
                assertFalse(observation.blockedAlgorithm().isClosed());
                assertTrue(Files.exists(blockedJar));
            } finally {
                observation.blockedAlgorithm().releaseClose();
                blockedCleanup.join();
            }
            assertTrue(observation.blockedAlgorithm().isClosed());
            assertFalse(Files.exists(blockedJar));
        }
    }

    @Test
    void releasesManyDistinctParameterGraphsDeterministically() {
        CountingAlgorithmDownloader downloader = new CountingAlgorithmDownloader(tempDir);
        int parameterCount = 25;

        try (AlgorithmRepository repository = repository(downloader)) {
            List<AlgorithmRepository.CachedAlgorithmGraph> owners = new ArrayList<>();
            for (int index = 0; index < parameterCount; index++) {
                owners.add(acquire(repository, algorithmMetadata("parameter-" + index)));
            }
            assertEquals(1, downloader.jarDownloadCount());
            owners.forEach(AlgorithmRepository.CachedAlgorithmGraph::close);

            assertTrue(downloader.constructedAlgorithms().stream().allMatch(TestAlgorithm::isClosed));
            assertTrue(downloader.stagedJars().stream().noneMatch(Files::exists));
            assertNoRegisteredOwners(repository);
        }

        assertEquals(parameterCount, downloader.algorithmLoadCount());
        assertEquals(parameterCount, downloader.constructedAlgorithms().size());
    }

    @Test
    void replacesARetiredGraphWhileItsCleanupIsBlocked() throws Exception {
        CountingAlgorithmDownloader downloader = new CountingAlgorithmDownloader(tempDir);
        try (AlgorithmRepository repository = repository(downloader)) {
            GraphObservation old = observeGraph(repository, "parameter-1");
            old.algorithm().blockClose();
            Thread cleanup = Thread.ofVirtual().start(old.graph()::close);
            try {
                await(old.algorithm()::closeStarted);
                try (AlgorithmRepository.CachedAlgorithmGraph replacement =
                        acquire(repository, algorithmMetadata("parameter-1"))) {
                    assertNotSame(old.algorithm(), replacement.instance().algorithm());
                    assertEquals(1, downloader.jarDownloadCount());
                    old.algorithm().releaseClose();
                    cleanup.join();

                    try (AlgorithmRepository.CachedAlgorithmGraph reused =
                            acquire(repository, algorithmMetadata("parameter-1"))) {
                        assertSame(replacement.instance(), reused.instance());
                        assertEquals(2, downloader.algorithmLoadCount());
                    }
                }
            } finally {
                old.algorithm().releaseClose();
                cleanup.join();
            }
            assertNoRegisteredOwners(repository);
            assertTrue(downloader.stagedJars().stream().noneMatch(Files::exists));
        }
    }

    @Test
    void evictsOwnersEvenWhenArtifactCleanupFails() throws Exception {
        CountingAlgorithmDownloader downloader = new CountingAlgorithmDownloader(tempDir);
        try (AlgorithmRepository repository = repository(downloader)) {
            GraphObservation old = observeGraph(repository, "parameter-1");
            Path stagedJar = downloader.stagedJars().getFirst();
            // The test downloader uses a placeholder JAR. Make its deletion fail deterministically.
            Files.delete(stagedJar);
            Files.createDirectory(stagedJar);
            Files.createFile(stagedJar.resolve("prevent-deletion"));

            RuntimeException failure = assertThrows(RuntimeException.class, old.graph()::close);
            assertInstanceOf(java.nio.file.DirectoryNotEmptyException.class, failure.getCause());
            assertTrue(old.algorithm().isClosed());
            assertNoRegisteredOwners(repository);

            try (AlgorithmRepository.CachedAlgorithmGraph replacement =
                    acquire(repository, algorithmMetadata("parameter-1"))) {
                assertNotSame(old.algorithm(), replacement.instance().algorithm());
                assertEquals(2, downloader.jarDownloadCount());
            }
            assertNoRegisteredOwners(repository);
        }
    }

    private static void assertNoRegisteredOwners(AlgorithmRepository repository) {
        // Resource closure alone would not detect retained graph/classloader references after churn.
        for (String name : List.of("liveGraphs", "liveSharedNodes", "artifactHolders", "parameterArchives")) {
            assertDoesNotThrow(() -> {
                var field = AlgorithmRepository.class.getDeclaredField(name);
                field.setAccessible(true);
                assertTrue(((Map<?, ?>) field.get(repository)).isEmpty(), name);
            });
        }
    }

    private static void closeConcurrently(List<AlgorithmRepository.CachedAlgorithmGraph> leases) throws Exception {
        CountDownLatch start = new CountDownLatch(1);
        var executor = Executors.newVirtualThreadPerTaskExecutor();
        try {
            List<Future<?>> releases = new ArrayList<>();
            for (AlgorithmRepository.CachedAlgorithmGraph lease : leases) {
                // Race both distinct leases and duplicate closes of the same lease.
                for (int index = 0; index < 2; index++) {
                    releases.add(executor.submit(() -> {
                        assertTrue(start.await(10, TimeUnit.SECONDS));
                        lease.close();
                        return null;
                    }));
                }
            }
            start.countDown();
            for (Future<?> release : releases) {
                release.get(10, TimeUnit.SECONDS);
            }
        } finally {
            start.countDown();
            executor.shutdownNow();
        }
    }

    @Test
    void rejectsPreparationAfterTheRepositoryCloses() {
        CountingAlgorithmDownloader downloader = new CountingAlgorithmDownloader(tempDir);
        AlgorithmRepository repository = repository(downloader);

        repository.close();

        assertThrows(
                IllegalStateException.class,
                () -> acquire(repository, algorithmMetadata("parameter-1")));
    }

    @ParameterizedTest
    @ValueSource(booleans = {true, false})
    void closeDuringDownloadOrConstructionCleansUnpublishedResources(boolean blockDownload) throws Exception {
        CountDownLatch loadStarted = new CountDownLatch(1);
        CountDownLatch loadRelease = new CountDownLatch(1);
        CountingAlgorithmDownloader downloader = new CountingAlgorithmDownloader(tempDir) {
            @Override
            public DownloadedAlgorithmArtifact downloadAlgorithmArtifact(AlgorithmMetadata metadata) {
                DownloadedAlgorithmArtifact artifact = super.downloadAlgorithmArtifact(metadata);
                if (blockDownload) {
                    awaitRelease();
                }
                return artifact;
            }

            @Override
            public AlgorithmGraph<?> loadAlgorithmGraph(
                    AlgorithmMetadata metadata,
                    AlgorithmDefinition algorithmDefinition,
                    DownloadedAlgorithmArtifact artifact,
                    File parameterFile,
                    AlgorithmDependencies bindings,
                    AlgorithmGraphDependencies slots,
                    String rootProviderIdentity,
                    Map<AlgorithmId, AlgorithmArtifactProvider> providers,
                    SharedNodeInterner interner,
                    ExecutionContext context) {
                AlgorithmGraph<?> graph = super.loadAlgorithmGraph(
                        metadata, algorithmDefinition, artifact, parameterFile, bindings, slots, rootProviderIdentity,
                        providers, interner, context);
                if (!blockDownload) {
                    awaitRelease();
                }
                return graph;
            }

            private void awaitRelease() {
                loadStarted.countDown();
                try {
                    assertTrue(loadRelease.await(10, TimeUnit.SECONDS));
                } catch (InterruptedException error) {
                    Thread.currentThread().interrupt();
                    throw new IllegalStateException(error);
                }
            }
        };
        AlgorithmRepository repository = repository(downloader);
        var executor = Executors.newFixedThreadPool(2);
        try {
            Future<?> loading = executor.submit(() -> {
                try (var graph = acquire(repository, algorithmMetadata("parameter-1"))) {
                    graph.instance();
                }
            });
            assertTrue(loadStarted.await(10, TimeUnit.SECONDS));

            // Slow I/O and construction cannot hold the bookkeeping lock needed by close().
            executor.submit(repository::close).get(1, TimeUnit.SECONDS);
            loadRelease.countDown();

            ExecutionException failure = assertThrows(ExecutionException.class, () -> loading.get(10, TimeUnit.SECONDS));
            assertEquals("Algorithm repository is closed", failure.getCause().getMessage());
            assertNoRegisteredOwners(repository);
            assertTrue(downloader.stagedJars().stream().noneMatch(Files::exists));
            assertEquals(blockDownload ? 0 : 1, downloader.constructedAlgorithms().size());
            downloader.constructedAlgorithms().forEach(algorithm -> assertEquals(1, algorithm.closeCallCount()));
        } finally {
            loadRelease.countDown();
            executor.shutdownNow();
            repository.close();
        }
    }

    private static GraphObservation observeGraph(AlgorithmRepository repository, String parameterId) {
        AlgorithmRepository.CachedAlgorithmGraph graph = acquire(repository, algorithmMetadata(parameterId));
        return new GraphObservation(
                graph,
                assertInstanceOf(TestAlgorithm.class, graph.instance().algorithm()));
    }

    private static SharedGraphObservation observeSharedGraphs(AlgorithmRepository repository) {
        AlgorithmRepository.CachedAlgorithmGraph first = acquire(repository, algorithmMetadata("parameter-1"));
        AlgorithmRepository.CachedAlgorithmGraph second = acquire(repository, algorithmMetadata("parameter-2"));
        return new SharedGraphObservation(
                first,
                assertInstanceOf(TestAlgorithm.class, first.instance().algorithm()),
                second,
                assertInstanceOf(TestAlgorithm.class, second.instance().algorithm()));
    }

    private static BlockedCleanupObservation observeBlockedCleanup(AlgorithmRepository repository) {
        AlgorithmRepository.CachedAlgorithmGraph blocked = acquire(repository, algorithmMetadata("parameter-1"));
        TestAlgorithm blockedAlgorithm = assertInstanceOf(TestAlgorithm.class, blocked.instance().algorithm());
        blockedAlgorithm.blockClose();
        AlgorithmRepository.CachedAlgorithmGraph other = acquire(repository, algorithmMetadata("parameter-2"));
        return new BlockedCleanupObservation(
                blocked,
                blockedAlgorithm,
                other,
                assertInstanceOf(TestAlgorithm.class, other.instance().algorithm()));
    }

    private static void await(BooleanSupplier condition) throws InterruptedException {
        long deadline = System.nanoTime() + TimeUnit.SECONDS.toNanos(10);
        while (!condition.getAsBoolean() && System.nanoTime() < deadline) {
            Thread.sleep(10);
        }
        assertTrue(condition.getAsBoolean(), "Timed out waiting for graph cleanup");
    }

    private record GraphObservation(
            AlgorithmRepository.CachedAlgorithmGraph graph,
            TestAlgorithm algorithm) {
    }

    private record SharedGraphObservation(
            AlgorithmRepository.CachedAlgorithmGraph firstGraph,
            TestAlgorithm firstAlgorithm,
            AlgorithmRepository.CachedAlgorithmGraph secondGraph,
            TestAlgorithm secondAlgorithm) {
    }

    private record BlockedCleanupObservation(
            AlgorithmRepository.CachedAlgorithmGraph blockedGraph,
            TestAlgorithm blockedAlgorithm,
            AlgorithmRepository.CachedAlgorithmGraph otherGraph,
            TestAlgorithm otherAlgorithm) {
    }

    private static AlgorithmMetadata algorithmMetadata(final String parameterId) {
        return algorithmMetadata(parameterId, "s3://bucket/test-algorithm.jar");
    }

    private static AlgorithmMetadata algorithmMetadata(final String parameterId, final String jarPath) {
        return algorithmMetadata(parameterId, jarPath, "s3://bucket/" + parameterId + ".zip");
    }

    private static AlgorithmMetadata algorithmMetadata(
            final String parameterId,
            final String jarPath,
            final String parameterPath) {
        return new AlgorithmMetadata(
                "test-algorithm",
                "1.0.0",
                parameterId,
                jarPath,
                parameterPath);
    }

    private static AlgorithmMetadata parameterlessAlgorithmMetadata() {
        return new AlgorithmMetadata(
                "test-algorithm",
                "1.0.0",
                null,
                "s3://bucket/test-algorithm.jar",
                null);
    }

    private static AlgorithmMetadata parameterlessMetadata(String algorithmName, String jarPath) {
        return new AlgorithmMetadata(algorithmName, "1", null, jarPath, null);
    }

    private static String parameterMetadata(String algorithmName, String algorithmVersion, String parameterId) {
        return parameterMetadataAt(
                algorithmName,
                algorithmVersion,
                parameterId,
                "2000-08-15T00:00:00Z",
                "2000-08-15T00:00:00Z");
    }

    private static String parameterMetadataAt(
            String algorithmName,
            String algorithmVersion,
            String parameterId,
            String trainingCutoffTime,
            String ranAt) {
        return """
                {
                  "algorithm_name": "%s",
                  "algorithm_version": "%s",
                  "parameter_id": "%s",
                  "ran_at": "%s",
                  "training_cutoff_time": "%s"
                }
                """.formatted(algorithmName, algorithmVersion, parameterId, ranAt, trainingCutoffTime);
    }

    private static Map<String, String> artifactDefinitions(
            AlgorithmMetadata root,
            Class<?> sharedFactory) {
        return artifactDefinitions(root, "1", sharedFactory);
    }

    private static Map<String, String> artifactDefinitions(
            AlgorithmMetadata root,
            String sharedVersion,
            Class<?> sharedFactory) {
        return Map.of(
                root.algorithmName() + "-algorithm-definition.json",
                """
                        {
                          "algorithm_name": "%s",
                          "algorithm_version": "%s",
                          "algorithm_factory_classname": "%s",
                          "dependencies": {"shared@%s": {"scope": "shared"}}
                        }
                        """.formatted(
                                root.algorithmName(),
                                root.algorithmVersion(),
                                SharedConsumerFactory.class.getName(),
                                sharedVersion),
                "shared-algorithm-definition.json",
                """
                        {
                          "algorithm_name": "shared",
                          "algorithm_version": "%s",
                          "algorithm_factory_classname": "%s"
                        }
                        """.formatted(sharedVersion, sharedFactory.getName()));
    }

    private static Map<String, String> applicationBoundArtifactDefinitions(AlgorithmMetadata root) {
        return Map.of(
                root.algorithmName() + "-algorithm-definition.json",
                """
                        {
                          "algorithm_name": "%s",
                          "algorithm_version": "%s",
                          "algorithm_factory_classname": "%s",
                          "dependencies": {"encoder": {}}
                        }
                        """.formatted(
                                root.algorithmName(),
                                root.algorithmVersion(),
                                SharedConsumerFactory.class.getName()));
    }

    private AlgorithmRepository repository(AlgorithmDownloader downloader) {
        return new AlgorithmRepository(
                downloader,
                new ParameterArtifactMirror(tempDir.resolve("published-parameters")),
                null,
                AlgorithmDependencies.empty());
    }

    private static io.micrometer.core.instrument.Gauge parameterAgeGauge(SimpleMeterRegistry meterRegistry) {
        return parameterAgeGauge(meterRegistry, "test-algorithm@1.0.0", "parameter-1");
    }

    private static io.micrometer.core.instrument.Gauge parameterAgeGauge(
            SimpleMeterRegistry meterRegistry,
            String algorithm,
            String parameter) {
        return meterRegistry.find("ems.algorithm_parameter.age")
                .tags("AlgorithmName", algorithm, "AlgorithmParameterId", parameter)
                .gauge();
    }

    private static AlgorithmRepository.CachedAlgorithmGraph acquire(
            AlgorithmRepository repository,
            AlgorithmMetadata metadata) {
        try (AlgorithmRepository.AlgorithmArtifactInspection inspection =
                        repository.inspectAlgorithm(metadata);
                AlgorithmRepository.SharedArtifactCatalog sharedArtifacts =
                        repository.sharedArtifactCatalog(List.of(inspection), ONLINE, null, Map.of())) {
            return repository.acquireComposedAlgorithm(
                    inspection,
                    Map.of(),
                    sharedArtifacts,
                    ExecutionContext.realtime(InputSemantic.ONLINE));
        }
    }

    private static AlgorithmDependencies dependencies(AlgorithmInstance<?> instance) {
        Algorithm algorithm = instance.algorithm();
        if (algorithm instanceof TestAlgorithm testAlgorithm) {
            return testAlgorithm.dependencies();
        }
        if (algorithm instanceof NestedSharedAlgorithm nestedSharedAlgorithm) {
            return nestedSharedAlgorithm.dependencies();
        }
        throw new IllegalArgumentException(
                "Test algorithm does not retain constructed dependencies: " + algorithm.getClass().getName());
    }

    private static AlgorithmDefinition definition(final AlgorithmMetadata metadata) {
        return new AlgorithmDefinition(
                JsonNodeFactory.instance.objectNode(),
                metadata.algorithmId(),
                Map.of(),
                null,
                null,
                null,
                null,
                null,
                null,
                TestAlgorithmFactory.class.getName(),
                Optional.empty(),
                Optional.empty(),
                Optional.empty(),
                Optional.empty(),
                Optional.empty());
    }

    private static final class SharedProviderDownloader extends AlgorithmDownloader {
        private final Path artifactDirectory;
        private final Map<AlgorithmId, Map<String, String>> definitions;
        private final List<Path> stagedJars = new ArrayList<>();
        private final AtomicInteger parameterDownloads = new AtomicInteger();
        private final Map<AlgorithmMetadata, List<Path>> parameterFiles = new LinkedHashMap<>();
        private int artifactCount;

        private SharedProviderDownloader(
                Path artifactDirectory,
                Map<AlgorithmId, Map<String, String>> definitions) {
            this(artifactDirectory, definitions, Map.of());
        }

        private SharedProviderDownloader(
                Path artifactDirectory,
                Map<AlgorithmId, Map<String, String>> definitions,
                Map<AlgorithmId, Map<String, String>> parameterEntries) {
            this(
                    artifactDirectory,
                    definitions,
                    algorithm -> parameterEntries.get(algorithm.algorithmId()));
        }

        private SharedProviderDownloader(
                Path artifactDirectory,
                Map<AlgorithmId, Map<String, String>> definitions,
                Function<AlgorithmMetadata, Map<String, String>> parameterEntries) {
            super(
                    parameterDownloadClient(parameterEntries),
                    artifactDirectory,
                    AlgorithmRepositoryTest.class.getClassLoader(),
                    new AlgorithmDownloader.Options(
                            InputSemantic.ONLINE,
                            false,
                            false,
                            Optional.empty()));
            this.artifactDirectory = artifactDirectory;
            this.definitions = Map.copyOf(definitions);
        }

        @Override
        public DownloadedAlgorithmArtifact downloadAlgorithmArtifact(AlgorithmMetadata metadata) {
            Map<String, String> artifactDefinitions = definitions.get(metadata.algorithmId());
            if (artifactDefinitions == null) {
                throw new IllegalArgumentException("No test artifact for " + metadata.algorithmId());
            }
            try {
                Files.createDirectories(artifactDirectory);
                Path jar = artifactDirectory.resolve("shared-provider-" + (++artifactCount) + ".jar");
                try (JarOutputStream output = new JarOutputStream(Files.newOutputStream(jar))) {
                    for (Map.Entry<String, String> definition : artifactDefinitions.entrySet()) {
                        output.putNextEntry(new JarEntry(definition.getKey()));
                        output.write(definition.getValue().getBytes(StandardCharsets.UTF_8));
                        output.closeEntry();
                    }
                }
                stagedJars.add(jar);
                return DownloadedAlgorithmArtifacts.create(
                        new AlgorithmInstanceFactory(
                                jar.toFile(),
                                AlgorithmRepositoryTest.class.getClassLoader(),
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
        public DownloadedAlgorithmParameters downloadAlgorithmParameters(AlgorithmMetadata metadata) {
            parameterDownloads.incrementAndGet();
            DownloadedAlgorithmParameters parameters = super.downloadAlgorithmParameters(metadata);
            parameterFiles.computeIfAbsent(metadata, ignored -> new ArrayList<>()).add(parameters.file().toPath());
            return parameters;
        }

        private int parameterDownloadCount() {
            return parameterDownloads.get();
        }

        private List<Path> stagedJars() {
            return List.copyOf(stagedJars);
        }

        private static AlgorithmDownloadClient parameterDownloadClient(
                Function<AlgorithmMetadata, Map<String, String>> parameterEntries) {
            return new AlgorithmDownloadClient() {
                @Override
                public void downloadAlgorithmJar(AlgorithmMetadata algorithm, Path destination) {
                    throw new AssertionError("Artifact download is overridden by the test downloader");
                }

                @Override
                public void downloadAlgorithmParameter(AlgorithmMetadata algorithm, Path destination) {
                    Map<String, String> archiveEntries = parameterEntries.apply(algorithm);
                    if (archiveEntries == null) {
                        throw new AssertionError("No test parameter archive for " + algorithm.algorithmId());
                    }
                    try (ZipOutputStream output = new ZipOutputStream(Files.newOutputStream(destination))) {
                        for (var entry : archiveEntries.entrySet()) {
                            output.putNextEntry(new ZipEntry(entry.getKey()));
                            output.write(entry.getValue().getBytes(StandardCharsets.UTF_8));
                            output.closeEntry();
                        }
                    } catch (IOException error) {
                        throw new RuntimeException(error);
                    }
                }

                @Override
                public void close() {
                }
            };
        }
    }

    private static class CountingAlgorithmDownloader extends AlgorithmDownloader {
        private final Path artifactDirectory;
        private final boolean omitParameterMetadata;
        private final AtomicInteger jarDownloads = new AtomicInteger();
        private final AtomicInteger algorithmLoads = new AtomicInteger();
        private final List<Path> stagedJars = new ArrayList<>();
        private final List<TestAlgorithm> constructedAlgorithms = new ArrayList<>();

        private CountingAlgorithmDownloader(final Path artifactDirectory) {
            this(artifactDirectory, false);
        }

        private CountingAlgorithmDownloader(
                final Path artifactDirectory,
                final boolean omitParameterMetadata) {
            super(
                    parameterDownloadClient(),
                    artifactDirectory,
                    AlgorithmRepositoryTest.class.getClassLoader(),
                    new AlgorithmDownloader.Options(
                            InputSemantic.ONLINE,
                            false,
                            false,
                            Optional.empty()));
            this.artifactDirectory = artifactDirectory;
            this.omitParameterMetadata = omitParameterMetadata;
        }

        @Override
        public AlgorithmDefinition readAlgorithmDefinition(
                DownloadedAlgorithmArtifact artifact,
                String algorithmName) {
            return definition(parameterlessAlgorithmMetadata());
        }

        @Override
        public DownloadedAlgorithmArtifact downloadAlgorithmArtifact(final AlgorithmMetadata algorithmMetadata) {
            int downloadNumber = jarDownloads.incrementAndGet();
            Path stagedJar = artifactDirectory.resolve("algorithm-" + downloadNumber + ".jar");
            try {
                Files.writeString(stagedJar, "jar");
            } catch (IOException error) {
                throw new RuntimeException(error);
            }
            stagedJars.add(stagedJar);
            return DownloadedAlgorithmArtifacts.create(
                    new AlgorithmInstanceFactory(
                            AlgorithmRepositoryTest.class.getClassLoader(),
                            new AlgorithmInstanceFactory.Options(
                                    InputSemantic.ONLINE,
                                    false,
                                    false,
                                    Optional.empty())),
                    stagedJar);
        }

        @Override
        public AlgorithmGraph<?> loadAlgorithmGraph(
                final AlgorithmMetadata algorithmMetadata,
                final AlgorithmDefinition algorithmDefinition,
                final DownloadedAlgorithmArtifact artifact,
                final File parameterFile,
                final AlgorithmDependencies dependencyOverrides,
                final AlgorithmGraphDependencies slotBindings,
                final String rootProviderIdentity,
                final Map<com.hotvect.api.algodefinition.AlgorithmId, AlgorithmArtifactProvider> sharedProviders,
                final SharedNodeInterner sharedNodeInterner,
                ExecutionContext executionContext) {
            algorithmLoads.incrementAndGet();
            AlgorithmGraph<?> graph = omitParameterMetadata
                    ? new AlgorithmInstanceFactory(
                            AlgorithmRepositoryTest.class.getClassLoader(),
                            new AlgorithmInstanceFactory.Options(
                                    InputSemantic.ONLINE,
                                    false,
                                    false,
                                    Optional.empty()))
                            .loadGraph(
                                    definition(algorithmMetadata),
                                    null,
                                    dependencyOverrides,
                                    ExecutionContext.realtime(InputSemantic.ONLINE))
                    : super.loadAlgorithmGraph(
                            algorithmMetadata,
                            algorithmDefinition,
                            artifact,
                            parameterFile,
                            dependencyOverrides,
                            slotBindings,
                            rootProviderIdentity,
                            sharedProviders,
                            sharedNodeInterner,
                            executionContext);
            constructedAlgorithms.add(assertInstanceOf(TestAlgorithm.class, graph.algorithm()));
            return graph;
        }

        private static AlgorithmDownloadClient parameterDownloadClient() {
            return new AlgorithmDownloadClient() {
                @Override
                public void downloadAlgorithmJar(AlgorithmMetadata algorithm, Path destination) {
                    throw new AssertionError("Artifact download is overridden by the test downloader");
                }

                @Override
                public void downloadAlgorithmParameter(AlgorithmMetadata algorithm, Path destination) {
                    String metadata = """
                            {"algorithm_name":"%s","algorithm_version":"%s",\
                            "parameter_id":"%s","ran_at":"2000-01-01T00:00:00Z"}
                            """.formatted(
                                    algorithm.algorithmName(),
                                    algorithm.algorithmVersion(),
                                    algorithm.latestAlgorithmParameter());
                    try (ZipOutputStream output = new ZipOutputStream(Files.newOutputStream(destination))) {
                        output.putNextEntry(new ZipEntry(algorithm.algorithmName() + "/algorithm-parameters.json"));
                        output.write(metadata.getBytes(StandardCharsets.UTF_8));
                        output.closeEntry();
                    } catch (IOException error) {
                        throw new RuntimeException(error);
                    }
                }

                @Override
                public void close() {
                }
            };
        }

        private int jarDownloadCount() {
            return jarDownloads.get();
        }

        private int algorithmLoadCount() {
            return algorithmLoads.get();
        }

        private List<Path> stagedJars() {
            return List.copyOf(stagedJars);
        }

        private List<TestAlgorithm> constructedAlgorithms() {
            return List.copyOf(constructedAlgorithms);
        }
    }

    public static final class TestAlgorithmFactory implements SimpleAlgorithmFactory<TestAlgorithm> {
        @Override
        public TestAlgorithm apply(final Optional<JsonNode> hyperparameter) {
            return new TestAlgorithm();
        }
    }

    public static final class SharedConsumerFactory implements CompositeAlgorithmFactory<TestAlgorithm> {
        @Override
        public TestAlgorithm create(
                ExecutionContext executionContext,
                Optional<LocalStateStorage> localStateStorage,
                Optional<JsonNode> hyperparameters,
                Map<String, java.io.InputStream> parameters,
                AlgorithmDependencies dependencies) {
            return new TestAlgorithm(dependencies);
        }
    }

    public static final class NestedSharedFactory implements CompositeAlgorithmFactory<Ranker<String, String>> {
        private static final AtomicInteger CONSTRUCTIONS = new AtomicInteger();

        @Override
        public Ranker<String, String> create(
                ExecutionContext executionContext,
                Optional<LocalStateStorage> localStateStorage,
                Optional<JsonNode> hyperparameters,
                Map<String, java.io.InputStream> parameters,
                AlgorithmDependencies dependencies) {
            CONSTRUCTIONS.incrementAndGet();
            return new NestedSharedAlgorithm(dependencies);
        }

        private static void reset() {
            CONSTRUCTIONS.set(0);
        }

        private static int constructionCount() {
            return CONSTRUCTIONS.get();
        }
    }

    public static final class NestedSharedAlgorithm implements Ranker<String, String> {
        private final AlgorithmDependencies dependencies;

        private NestedSharedAlgorithm(AlgorithmDependencies dependencies) {
            this.dependencies = Objects.requireNonNull(dependencies, "dependencies must not be null");
        }

        private AlgorithmDependencies dependencies() {
            return dependencies;
        }

        @Override
        public RankingResponse<String> rank(RankingRequest<String, String> rankingRequest) {
            return null;
        }
    }

    public static final class CanonicalSharedFactory implements SimpleAlgorithmFactory<Ranker<String, String>> {
        private static final AtomicInteger CONSTRUCTIONS = new AtomicInteger();

        @Override
        public Ranker<String, String> apply(Optional<JsonNode> hyperparameter) {
            CONSTRUCTIONS.incrementAndGet();
            return new CanonicalSharedAlgorithm();
        }

        private static void reset() {
            CONSTRUCTIONS.set(0);
        }

        private static int constructionCount() {
            return CONSTRUCTIONS.get();
        }
    }

    public static final class ParameterizedCanonicalSharedFactory
            implements CompositeAlgorithmFactory<ParameterizedSharedAlgorithm> {
        @Override
        public ParameterizedSharedAlgorithm create(
                ExecutionContext executionContext,
                Optional<LocalStateStorage> localStateStorage,
                Optional<JsonNode> hyperparameters,
                Map<String, java.io.InputStream> parameters,
                AlgorithmDependencies dependencies) {
            try {
                return new ParameterizedSharedAlgorithm(new String(
                        parameters.get("model.parameter").readAllBytes(),
                        StandardCharsets.UTF_8));
            } catch (IOException error) {
                throw new RuntimeException(error);
            }
        }
    }

    public record ParameterizedSharedAlgorithm(String parameter) implements Algorithm {
    }

    public static final class OtherSharedFactory implements SimpleAlgorithmFactory<Ranker<String, String>> {
        @Override
        public Ranker<String, String> apply(Optional<JsonNode> hyperparameter) {
            return new OtherSharedAlgorithm();
        }
    }

    public static final class CanonicalSharedAlgorithm implements Ranker<String, String> {
        private final AtomicInteger closeCalls = new AtomicInteger();

        @Override
        public RankingResponse<String> rank(RankingRequest<String, String> rankingRequest) {
            return null;
        }

        @Override
        public void close() {
            closeCalls.incrementAndGet();
        }

        private boolean isClosed() {
            return closeCalls.get() > 0;
        }

        private int closeCallCount() {
            return closeCalls.get();
        }
    }

    public static final class OtherSharedAlgorithm implements Ranker<String, String> {
        @Override
        public RankingResponse<String> rank(RankingRequest<String, String> rankingRequest) {
            return null;
        }
    }

    private static final class TestAlgorithm implements Algorithm {
        private final AlgorithmDependencies dependencies;
        private final AtomicInteger closeCalls = new AtomicInteger();
        private final CountDownLatch closeStarted = new CountDownLatch(1);
        private final AtomicReference<CountDownLatch> closeBlocker = new AtomicReference<>();
        private final CountDownLatch closeFinished = new CountDownLatch(1);

        private TestAlgorithm() {
            this(AlgorithmDependencies.empty());
        }

        private TestAlgorithm(AlgorithmDependencies dependencies) {
            this.dependencies = Objects.requireNonNull(dependencies, "dependencies must not be null");
        }

        private AlgorithmDependencies dependencies() {
            return dependencies;
        }

        @Override
        public void close() {
            closeCalls.incrementAndGet();
            closeStarted.countDown();
            CountDownLatch blocker = closeBlocker.get();
            if (blocker != null) {
                try {
                    blocker.await();
                } catch (InterruptedException error) {
                    Thread.currentThread().interrupt();
                    throw new RuntimeException(error);
                }
            }
            closeFinished.countDown();
        }

        private void blockClose() {
            closeBlocker.set(new CountDownLatch(1));
        }

        private void releaseClose() {
            closeBlocker.get().countDown();
        }

        private boolean closeStarted() {
            return closeStarted.getCount() == 0;
        }

        private boolean isClosed() {
            return closeFinished.getCount() == 0;
        }

        private int closeCallCount() {
            return closeCalls.get();
        }
    }
}
