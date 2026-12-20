package com.hotvect.onlineutils.serving;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmInstance;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;
import com.hotvect.api.algorithms.Algorithm;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.execution.InputSemantic;
import com.hotvect.api.execution.WorkloadMode;
import com.hotvect.onlineutils.experimentmanagement.algodownload.AlgorithmDownloader;
import com.hotvect.onlineutils.experimentmanagement.algodownload.DownloadedAlgorithmArtifact;
import com.hotvect.onlineutils.experimentmanagement.algodownload.DownloadedAlgorithmParameters;
import com.hotvect.onlineutils.experimentmanagement.algodownload.ParameterArtifactMirror;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmMetadata;
import com.hotvect.onlineutils.experimentmanagement.models.ParameterRevision;
import com.hotvect.onlineutils.experimentmanagement.httpclient.FileExperimentManagementStateSource;
import com.hotvect.onlineutils.experimentmanagement.ExperimentManagementStateSource;
import com.hotvect.onlineutils.hotdeploy.AlgorithmArtifactProvider;
import com.hotvect.onlineutils.hotdeploy.AlgorithmGraph;
import com.hotvect.onlineutils.hotdeploy.AlgorithmGraphDependencies;
import com.hotvect.onlineutils.hotdeploy.AlgorithmGraphInspection;
import com.hotvect.onlineutils.hotdeploy.SharedNodeInterner;
import com.hotvect.onlineutils.hotdeploy.PreparedFeatureExtraction;
import com.hotvect.onlineutils.hotdeploy.ParameterArtifactType;
import com.hotvect.onlineutils.hotdeploy.ParameterStateLoader;
import com.hotvect.onlineutils.hotdeploy.ParameterStore;
import com.hotvect.onlineutils.hotdeploy.ParameterRevisionIndex;
import com.hotvect.onlineutils.hotdeploy.util.AlgorithmUtils;
import com.hotvect.onlineutils.hotdeploy.util.MalformedAlgorithmException;
import com.hotvect.onlineutils.util.Closeables;
import io.micrometer.core.instrument.Gauge;
import io.micrometer.core.instrument.MeterRegistry;
import io.micrometer.core.instrument.Tags;
import java.io.File;
import java.io.IOException;
import java.net.URI;
import java.nio.file.Path;
import java.time.Instant;
import java.time.Duration;
import java.util.ArrayList;
import java.util.Collection;
import java.util.Collections;
import java.util.Comparator;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;
import java.util.Set;
import java.util.concurrent.TimeUnit;
import java.util.function.Function;
import java.util.function.BiFunction;
import java.util.function.Supplier;
import java.util.zip.ZipFile;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

/**
 * Shares algorithm resources between serving generations.
 *
 * <p>Callers serialize preparation. The lifecycle lock guards registry membership, owner reference
 * counts and lease release together; retired owners are removed before closing their resources
 * outside the lock. Downloads and graph construction also run outside the lock.
 *
 * <p>Prediction reads already prepared graph leases without taking this lock. The serving generation
 * keeps those leases open until its last invocation finishes, then releases them on a cleanup thread.
 */
final class AlgorithmRepository implements AutoCloseable {
    private static final Logger LOG = LoggerFactory.getLogger(AlgorithmRepository.class);
    private static final String ALGORITHM_NAME_KEY = "AlgorithmName";
    private static final String PARAMETER_ID_KEY = "AlgorithmParameterId";
    private static final String ALGORITHM_METRICS_NAME = "ems.algorithm_parameter.age";

    private final Object lifecycleLock = new Object();
    // Registry entries do not count as leases. Only owners with a positive count are discoverable.
    private final Map<GraphKey, GraphOwner> liveGraphs = new HashMap<>();
    private final Map<SharedNodeRevision, GraphOwner> liveSharedNodes = new HashMap<>();
    private final Map<AlgorithmId, ArtifactHolder> artifactHolders = new HashMap<>();
    private final Map<ParameterArchiveKey, ParameterArchiveOwner> parameterArchives = new HashMap<>();
    private final Map<AlgorithmId, IncrementalStateOwner> incrementalStates = new HashMap<>();
    private final Map<AlgorithmId, HistoricalStateOwner> historicalStates = new HashMap<>();
    private final SharedParameterMetadataCache sharedParameterMetadata = new SharedParameterMetadataCache();
    private final AlgorithmDownloader algorithmDownloader;
    private final ParameterArtifactMirror parameterArtifactMirror;
    private final AlgorithmDependencies applicationBindings;
    private final AlgorithmAgeMetrics algorithmAgeMetrics;
    private boolean closed;

    AlgorithmRepository(
            AlgorithmDownloader algorithmDownloader,
            ParameterArtifactMirror parameterArtifactMirror,
            MeterRegistry meterRegistry,
            AlgorithmDependencies applicationBindings) {
        this.algorithmDownloader = Objects.requireNonNull(algorithmDownloader, "algorithmDownloader must not be null");
        this.parameterArtifactMirror = Objects.requireNonNull(
                parameterArtifactMirror,
                "parameterArtifactMirror must not be null");
        this.applicationBindings = Objects.requireNonNull(
                applicationBindings,
                "applicationBindings must not be null");
        this.algorithmAgeMetrics = meterRegistry == null ? null : new AlgorithmAgeMetrics(meterRegistry, lifecycleLock);
    }

    /** Inspects one staged artifact while retaining it for the caller's preparation scope. */
    AlgorithmArtifactInspection inspectAlgorithm(AlgorithmMetadata algorithmMetadata) {
        return inspectEffectiveAlgorithm(algorithmMetadata, null);
    }

    /** Inspects an offline root with its explicit effective definition. */
    AlgorithmArtifactInspection inspectEffectiveAlgorithm(
            AlgorithmMetadata algorithmMetadata, AlgorithmDefinition effectiveDefinition) {
        Objects.requireNonNull(algorithmMetadata, "algorithmMetadata must not be null");
        requireOpen();
        ArtifactLease artifact = acquireArtifact(algorithmMetadata);
        try {
            AlgorithmDefinition definition = algorithmDownloader.readAlgorithmDefinition(
                    artifact.artifact(),
                    algorithmMetadata.algorithmName());
            if (!definition.algorithmId().equals(algorithmMetadata.algorithmId())) {
                throw new IllegalStateException(
                        "Algorithm JAR contains " + definition.algorithmId()
                                + " but the configured selection is " + algorithmMetadata.algorithmId());
            }
            if (effectiveDefinition != null) {
                if (!effectiveDefinition.algorithmId().equals(definition.algorithmId())) {
                    throw new IllegalArgumentException(
                            "Effective definition must describe packaged algorithm " + definition.algorithmId());
                }
                definition = effectiveDefinition;
            }
            AlgorithmGraphInspection inspection = artifact.artifact().inspectGraph(
                    definition,
                    applicationBindings);
            return new AlgorithmArtifactInspection(
                    algorithmMetadata,
                    artifact,
                    inspection.rootDefinition(),
                    inspection.reachableSlotNames(),
                    inspection.optionalSlotNames(),
                    inspection.packagedDefinitions(),
                    inspection.sharedDependencies());
        } catch (RuntimeException | Error failure) {
            Closeables.closeAfterFailure(failure, artifact);
            throw failure;
        }
    }

    /** Builds the exact canonical shared-provider catalog for one complete resolved graph set. */
    SharedArtifactCatalog sharedArtifactCatalog(
            Collection<AlgorithmArtifactInspection> inspections,
            ExecutionContext executionContext,
            ExperimentManagementStateSource stateSource,
            Map<AlgorithmId, List<ParameterRevision>> parameterRevisions) {
        Objects.requireNonNull(inspections, "inspections must not be null");
        requireOpen();
        Map<AlgorithmId, IncrementalSharedSelection> incremental;
        try {
            incremental = resolveIncrementalSharedStates(inspections, executionContext, stateSource, parameterRevisions);
        } catch (RuntimeException | Error failure) {
            Closeables.closeAfterFailure(failure, parameterArtifactMirror::clearDownloads);
            throw failure;
        }
        parameterArtifactMirror.clearDownloads();
        SharedArtifactCatalog catalog = SharedArtifactCatalog.create(
                inspections,
                this::acquireParameterArchive,
                sharedParameterMetadata,
                this::acquireSharedNode,
                this::acquireIncrementalSharedNode,
                incremental,
                applicationBindings);
        retireUnselectedIncrementalStates(incremental.keySet());
        return catalog;
    }

    /** Returns a new lease on the effective graph, reusing an unchanged retained graph. */
    CachedAlgorithmGraph acquireComposedAlgorithm(
            AlgorithmArtifactInspection inspection,
            Map<String, CachedAlgorithmGraph> selectedDependencies,
            SharedArtifactCatalog snapshotSharedArtifacts,
            ExecutionContext executionContext) {
        Objects.requireNonNull(inspection, "inspection must not be null");
        Objects.requireNonNull(executionContext, "executionContext must not be null");
        Objects.requireNonNull(selectedDependencies, "selectedDependencies must not be null");
        Objects.requireNonNull(snapshotSharedArtifacts, "snapshotSharedArtifacts must not be null");
        requireOpen();
        SelectedSharedArtifacts sharedArtifacts = snapshotSharedArtifacts.requiredBy(inspection);
        ParameterArchiveLease resolvedParameters = inspection.metadata.hasParameter()
                        && inspection.metadata.latestAlgorithmParameter() == null
                ? snapshotSharedArtifacts.stagedParameters(inspection)
                : null;
        AlgorithmMetadata resolvedMetadata = resolveParameterIdentity(inspection, resolvedParameters);
        GraphKey graphKey = graphKey(
                resolvedMetadata,
                inspection.definition,
                selectedDependencies,
                sharedArtifacts.providerSelections());
        synchronized (lifecycleLock) {
            requireOpen();
            GraphOwner cached = liveGraphs.get(graphKey);
            if (cached != null) {
                cached.references++;
                return new CachedAlgorithmGraph(cached);
            }
        }
        CachedAlgorithmGraph loaded = new CachedAlgorithmGraph(loadGraph(
                graphKey,
                inspection,
                resolvedMetadata,
                resolvedParameters == null
                        ? snapshotSharedArtifacts.stagedParameters(inspection)
                        : resolvedParameters,
                selectedDependencies,
                sharedArtifacts,
                executionContext));
        try {
            synchronized (lifecycleLock) {
                requireOpen();
                liveGraphs.put(graphKey, loaded.owner);
            }
            return loaded;
        } catch (RuntimeException | Error failure) {
            Closeables.closeAfterFailure(failure, loaded);
            throw failure;
        }
    }

    /** Stops new preparation; outstanding leases remain responsible for their resources. */
    @Override
    public void close() {
        List<IncrementalStateOwner> stateOwners;
        List<HistoricalStateOwner> historyOwners;
        synchronized (lifecycleLock) {
            if (closed) {
                return;
            }
            closed = true;
            liveGraphs.clear();
            liveSharedNodes.clear();
            artifactHolders.clear();
            parameterArchives.clear();
            sharedParameterMetadata.clear();
            stateOwners = List.copyOf(incrementalStates.values());
            incrementalStates.clear();
            historyOwners = List.copyOf(historicalStates.values());
            historicalStates.clear();
        }
        if (algorithmAgeMetrics != null) {
            algorithmAgeMetrics.close();
        }
        ArrayList<AutoCloseable> resources = new ArrayList<>(stateOwners);
        resources.addAll(historyOwners);
        resources.add(parameterArtifactMirror);
        Closeables.closeAll(
                "Failed to close incremental parameter states",
                resources.toArray(AutoCloseable[]::new));
    }

    private GraphOwner loadGraph(
            GraphKey graphKey,
            AlgorithmArtifactInspection inspection,
            AlgorithmMetadata algorithmMetadata,
            ParameterArchiveLease stagedRootParameters,
            Map<String, CachedAlgorithmGraph> selectedDependencies,
            SelectedSharedArtifacts sharedArtifacts,
            ExecutionContext executionContext) {
        AlgorithmId algorithmId = algorithmMetadata.algorithmId();
        String algorithmParameterId = algorithmMetadata.latestAlgorithmParameter();

        ArtifactLease rootArtifact = inspection.artifact;
        List<ArtifactLease> retainedArtifacts = List.of();
        List<CachedAlgorithmGraph> retainedDependencies = List.of();
        ParameterArchiveLease retainedParameters = null;
        AlgorithmGraph<?> graph = null;
        AlgorithmAgeMetricLease ageMetricLease = AlgorithmAgeMetricLease.NOOP;
        try {
            retainedArtifacts = retainArtifacts(rootArtifact, sharedArtifacts);
            retainedDependencies = retainGraphs(selectedDependencies);
            retainedParameters = stagedRootParameters == null ? null : stagedRootParameters.retain();
            long loadStartNanos = System.nanoTime();
            graph = algorithmDownloader.loadAlgorithmGraph(
                    algorithmMetadata,
                    inspection.definition,
                    rootArtifact.artifact(),
                    stagedRootParameters == null ? null : stagedRootParameters.file(),
                    applicationBindings,
                    algorithmGraphs(selectedDependencies),
                    rootArtifact.source(),
                    sharedArtifacts.providers(),
                    new RuntimeSharedNodeInterner(sharedArtifacts),
                    executionContext);
            validateLoadedGraph(graph, algorithmMetadata);
            if (algorithmMetadata.hasParameter()) {
                ageMetricLease = registerAgeMetric(graph.root());
            }

            long loadDurationMillis = TimeUnit.NANOSECONDS.toMillis(System.nanoTime() - loadStartNanos);
            if (algorithmMetadata.hasParameter()) {
                LOG.info(
                        "Loaded algorithm {} parameter {} in {} ms",
                        algorithmId.value(),
                        algorithmParameterId,
                        loadDurationMillis);
            } else {
                LOG.info("Loaded parameterless algorithm {} in {} ms", algorithmId.value(), loadDurationMillis);
            }
            return new GraphOwner(
                    lifecycleLock,
                    liveGraphs,
                    graphKey,
                    graph,
                    retainedDependencies,
                    retainedArtifacts,
                    retainedParameters,
                    ageMetricLease);
        } catch (RuntimeException | Error failure) {
            if (graph != null) {
                try {
                    graph.close();
                } catch (Throwable closeFailure) {
                    failure.addSuppressed(closeFailure);
                }
            }
            Closeables.closeAfterFailure(
                    failure,
                    ageMetricLease,
                    retainedParameters);
            closeAfterFailure(retainedDependencies, failure);
            closeAfterFailure(retainedArtifacts, failure);
            throw failure;
        }
    }

    ComposedFeatures prepareComposedFeatures(
            AlgorithmArtifactInspection inspection,
            Map<String, CachedAlgorithmGraph> selectedDependencies,
            SharedArtifactCatalog snapshotSharedArtifacts,
            ExecutionContext executionContext) {
        SelectedSharedArtifacts shared = snapshotSharedArtifacts.requiredBy(inspection);
        List<ArtifactLease> artifacts = List.of();
        List<CachedAlgorithmGraph> dependencies = List.of();
        ParameterArchiveLease retainedParameters = null;
        PreparedFeatureExtraction<?> features = null;
        try {
            artifacts = retainArtifacts(inspection.artifact, shared);
            dependencies = retainGraphs(selectedDependencies);
            ParameterArchiveLease parameters = snapshotSharedArtifacts.stagedParameters(inspection);
            retainedParameters = parameters == null ? null : parameters.retain();
            AlgorithmArtifactProvider provider = inspection.artifact.artifact().asProvider(
                    inspection.artifact.source(), parameters == null ? null : parameters.file());
            features = provider.factory().loadFeatureExtractionFromArtifactSet(
                    inspection.definition, provider.parameterFile(), applicationBindings,
                    algorithmGraphs(selectedDependencies), provider.source(), shared.providers(),
                    new RuntimeSharedNodeInterner(shared), executionContext);
            ArrayList<AutoCloseable> owners = new ArrayList<>(dependencies);
            owners.addAll(artifacts);
            if (retainedParameters != null) {
                owners.add(retainedParameters);
            }
            return new ComposedFeatures(inspection.definition, features, List.copyOf(owners));
        } catch (RuntimeException | Error failure) {
            Closeables.closeAfterFailure(failure, features, retainedParameters);
            closeAfterFailure(dependencies, failure);
            closeAfterFailure(artifacts, failure);
            throw failure;
        }
    }

    record ComposedFeatures(
            AlgorithmDefinition definition, PreparedFeatureExtraction<?> features,
            List<AutoCloseable> owners) implements AutoCloseable {
        @Override
        public void close() {
            ArrayList<AutoCloseable> resources = new ArrayList<>();
            resources.add(features);
            resources.addAll(owners);
            Closeables.closeAll("Could not close composed encoding features", resources.toArray(AutoCloseable[]::new));
        }
    }

    private static AlgorithmMetadata resolveParameterIdentity(
            AlgorithmArtifactInspection inspection,
            ParameterArchiveLease stagedParameters) {
        AlgorithmMetadata configured = inspection.metadata;
        if (!configured.hasParameter() || configured.latestAlgorithmParameter() != null) {
            return configured;
        }
        AlgorithmParameterMetadata embedded = AlgorithmUtils.readAlgorithmParameterMetadata(
                configured.algorithmId(),
                Objects.requireNonNull(stagedParameters, "stagedParameters must not be null").file(),
                true);
        return configured.withParameterId(embedded.parameterId());
    }

    private ParameterArchiveLease acquireParameterArchive(AlgorithmMetadata metadata) {
        ParameterArchiveKey key = ParameterArchiveKey.from(metadata);
        synchronized (lifecycleLock) {
            requireOpen();
            ParameterArchiveOwner cached = parameterArchives.get(key);
            if (cached != null) {
                cached.references++;
                return new ParameterArchiveLease(cached);
            }
        }
        ParameterArchiveLease loaded = new ParameterArchiveLease(new ParameterArchiveOwner(
                key, algorithmDownloader.downloadAlgorithmParameters(metadata)));
        try {
            synchronized (lifecycleLock) {
                requireOpen();
                parameterArchives.put(key, loaded.owner);
            }
            return loaded;
        } catch (RuntimeException | Error failure) {
            Closeables.closeAfterFailure(failure, loaded);
            throw failure;
        }
    }

    private ArtifactLease acquireArtifact(AlgorithmMetadata algorithmMetadata) {
        AlgorithmId algorithmId = algorithmMetadata.algorithmId();
        synchronized (lifecycleLock) {
            requireOpen();
            ArtifactHolder cached = artifactHolders.get(algorithmId);
            if (cached != null) {
                cached.references++;
                return new ArtifactLease(cached);
            }
        }
        LOG.info("Downloading algorithm jar for {}", algorithmId);
        DownloadedAlgorithmArtifact artifact = algorithmDownloader.downloadAlgorithmArtifact(algorithmMetadata);
        ArtifactLease loaded;
        try {
            loaded = new ArtifactLease(new ArtifactHolder(
                    lifecycleLock,
                    artifactHolders,
                    algorithmMetadata,
                    algorithmMetadata.absoluteS3AlgorithmJarPath(),
                    artifact));
        } catch (RuntimeException | Error failure) {
            Closeables.closeAfterFailure(failure, artifact);
            throw failure;
        }
        try {
            synchronized (lifecycleLock) {
                requireOpen();
                artifactHolders.put(algorithmId, loaded.owner);
            }
            return loaded;
        } catch (RuntimeException | Error failure) {
            Closeables.closeAfterFailure(failure, loaded);
            throw failure;
        }
    }

    private static void validateLoadedGraph(AlgorithmGraph<?> graph, AlgorithmMetadata algorithmMetadata) {
        AlgorithmInstance<?> algorithmInstance = graph.root();
        AlgorithmId expectedAlgorithmId = algorithmMetadata.algorithmId();
        if (!algorithmInstance.algorithmDefinition().algorithmId().equals(expectedAlgorithmId)) {
            throw new IllegalStateException("Loaded algorithm graph has wrong algorithm ID");
        }
        if (algorithmMetadata.hasParameter()) {
            if (algorithmInstance.algorithmParameterMetadata() == null) {
                throw new IllegalStateException(
                        "Parameterized algorithm loaded without parameter metadata for " + expectedAlgorithmId);
            }
            if (!algorithmInstance.algorithmParameterMetadata().parameterId()
                    .equals(algorithmMetadata.latestAlgorithmParameter())) {
                throw new IllegalStateException(
                        "Downloaded algorithm parameter has wrong version. Expected: "
                                + algorithmMetadata.latestAlgorithmParameter()
                                + " but file contained "
                                + algorithmInstance.algorithmParameterMetadata().parameterId());
            }
        } else if (algorithmInstance.algorithmParameterMetadata() != null) {
            throw new IllegalStateException(
                    "Parameterless algorithm unexpectedly loaded parameter metadata for " + expectedAlgorithmId);
        }
    }

    private AlgorithmAgeMetricLease registerAgeMetric(AlgorithmInstance<?> algorithmInstance) {
        if (algorithmAgeMetrics == null) {
            return AlgorithmAgeMetricLease.NOOP;
        }
        AlgorithmParameterMetadata parameter = algorithmInstance.algorithmParameterMetadata();
        if (parameter == null) {
            return AlgorithmAgeMetricLease.NOOP;
        }
        String fullAlgorithmName = String.format(
                "%s@%s",
                algorithmInstance.algorithmDefinition().algorithmId().algorithmName(),
                algorithmInstance.algorithmDefinition().algorithmId().algorithmVersion());
        return algorithmAgeMetrics.acquire(
                fullAlgorithmName,
                parameter.parameterId(),
                parameter.ranAt());
    }

    private static GraphKey graphKey(
            AlgorithmMetadata algorithmMetadata,
            AlgorithmDefinition algorithmDefinition,
            Map<String, CachedAlgorithmGraph> selectedDependencies,
            Map<AlgorithmId, ProviderSelection> sharedArtifacts) {
        if (!algorithmDefinition.algorithmId().equals(algorithmMetadata.algorithmId())) {
            throw new IllegalArgumentException(
                    "Algorithm definition " + algorithmDefinition.algorithmId()
                            + " does not match configured selection " + algorithmMetadata.algorithmId());
        }
        String parameterId = algorithmMetadata.hasParameter()
                ? algorithmMetadata.latestAlgorithmParameter()
                : ParameterizedAlgorithmId.NO_PARAMETER_ID;
        return new GraphKey(
                new ParameterizedAlgorithmId(
                        algorithmDefinition.hyperparameterizedAlgorithmId(),
                        parameterId),
                graphKeys(selectedDependencies),
                sharedArtifacts);
    }

    private static AlgorithmGraphDependencies algorithmGraphs(
            Map<String, CachedAlgorithmGraph> selectedDependencies) {
        if (selectedDependencies.isEmpty()) {
            return AlgorithmGraphDependencies.empty();
        }
        Map<String, AlgorithmGraph<?>> graphs = new java.util.TreeMap<>();
        selectedDependencies.forEach((dependencyName, graph) -> graphs.put(dependencyName, graph.graph()));
        return new AlgorithmGraphDependencies(graphs);
    }

    private static List<CachedAlgorithmGraph> retainGraphs(
            Map<String, CachedAlgorithmGraph> selectedDependencies) {
        LinkedHashMap<GraphOwner, CachedAlgorithmGraph> retained = new LinkedHashMap<>();
        try {
            for (CachedAlgorithmGraph dependency : selectedDependencies.values()) {
                retained.computeIfAbsent(dependency.owner, ignored -> dependency.retain());
            }
            return List.copyOf(retained.values());
        } catch (RuntimeException | Error failure) {
            closeAfterFailure(retained.values(), failure);
            throw failure;
        }
    }

    private static List<ArtifactLease> retainArtifacts(
            ArtifactLease rootArtifact,
            SelectedSharedArtifacts sharedArtifacts) {
        LinkedHashMap<ArtifactHolder, ArtifactLease> retained = new LinkedHashMap<>();
        try {
            retainArtifact(rootArtifact, retained);
            for (ArtifactLease artifact : sharedArtifacts.artifacts().values()) {
                retainArtifact(artifact, retained);
            }
            return List.copyOf(retained.values());
        } catch (RuntimeException | Error failure) {
            closeAfterFailure(retained.values(), failure);
            throw failure;
        }
    }

    private static void retainArtifact(
            ArtifactLease artifact,
            Map<ArtifactHolder, ArtifactLease> retained) {
        retained.computeIfAbsent(artifact.owner, ignored -> artifact.retain());
    }

    private static void closeAfterFailure(
            Collection<? extends AutoCloseable> resources,
            Throwable failure) {
        Closeables.closeAfterFailure(
                failure,
                resources.toArray(AutoCloseable[]::new));
    }

    private static Map<String, GraphKey> graphKeys(
            Map<String, CachedAlgorithmGraph> selectedDependencies) {
        Map<String, GraphKey> keys = new java.util.TreeMap<>();
        selectedDependencies.forEach((dependencyName, graph) -> keys.put(dependencyName, graph.graphKey()));
        return keys;
    }

    private static Map<AlgorithmId, ProviderSelection> immutableProviderSelections(
            Map<AlgorithmId, ProviderSelection> selections) {
        Objects.requireNonNull(selections, "provider selections must not be null");
        java.util.TreeMap<AlgorithmId, ProviderSelection> sorted = new java.util.TreeMap<>(
                Comparator.comparing(AlgorithmId::algorithmName)
                        .thenComparing(AlgorithmId::algorithmVersion));
        sorted.putAll(selections);
        return Collections.unmodifiableMap(sorted);
    }

    private void requireOpen() {
        synchronized (lifecycleLock) {
            if (closed) {
                throw new IllegalStateException("Algorithm repository is closed");
            }
        }
    }

    private Map<AlgorithmId, IncrementalSharedSelection> resolveIncrementalSharedStates(
            Collection<AlgorithmArtifactInspection> inspections,
            ExecutionContext executionContext,
            ExperimentManagementStateSource stateSource,
            Map<AlgorithmId, List<ParameterRevision>> parameterRevisions) {
        boolean offline = executionContext.workloadMode() == WorkloadMode.BATCH
                && executionContext.inputSemantic() == InputSemantic.OFFLINE;
        Set<AlgorithmId> required = new LinkedHashSet<>();
        inspections.forEach(inspection -> required.addAll(inspection.sharedDependencies));
        LinkedHashMap<AlgorithmId, IncrementalSharedSelection> selections = new LinkedHashMap<>();
        for (AlgorithmArtifactInspection inspection : inspections) {
            AlgorithmId algorithmId = inspection.definition.algorithmId();
            if (!required.contains(algorithmId) || !usesParameterPatches(inspection.definition)) {
                continue;
            }
            if (selections.containsKey(algorithmId)) {
                throw new IllegalArgumentException(
                        "Incremental shared dependency has more than one selected artifact: " + algorithmId);
            }
            selections.put(algorithmId, offline
                    ? resolveHistoricalSharedState(inspection, executionContext, stateSource, parameterRevisions.get(algorithmId))
                    : resolveIncrementalSharedState(inspection, executionContext, parameterRevisions.get(algorithmId), stateSource == null));
        }
        return Map.copyOf(selections);
    }

    private IncrementalSharedSelection resolveIncrementalSharedState(
            AlgorithmArtifactInspection inspection,
            ExecutionContext executionContext,
            List<ParameterRevision> parameterRevisions, boolean explicitHistory) {
        AlgorithmMetadata metadata = inspection.metadata;
        if (explicitHistory && parameterRevisions != null) {
            var latest = ParameterRevision.latest(parameterRevisions);
            metadata = new AlgorithmMetadata(metadata.algorithmName(), metadata.algorithmVersion(), latest.parameterId(),
                    metadata.absoluteS3AlgorithmJarPath(), latest.uri());
        }
        AlgorithmDefinition definition = inspection.definition;
        try {
            StateKey key = StateKey.from(metadata);
            IncrementalStateOwner current = incrementalStates.get(definition.algorithmId());
            if (current != null && current.key.sameCode(key)
                    && current.loaded.metadata().parameter().parameterId().equals(metadata.latestAlgorithmParameter())) {
                return new IncrementalSharedSelection(current.loaded.metadata().parameter(), metadata, current.loaded::graph);
            }
            if (parameterRevisions == null) {
                // A fixed composition pins its archive explicitly; local directories may supply its predecessors.
                String path = metadata.absoluteS3AlgorithmParameterPath();
                var pinned = ParameterStore.inspect(parameterArtifactMirror.materialize(path), definition);
                ParameterStore store = "file".equals(URI.create(path).getScheme())
                        ? mountedStore(metadata, definition)
                        : new ParameterStore(List.of(pinned));
                String parameterId = metadata.latestAlgorithmParameter() == null
                        ? pinned.parameterId()
                        : metadata.latestAlgorithmParameter();
                var replacement = loadIncrementalState(inspection, executionContext, key, store.resolve(parameterId));
                incrementalStates.put(definition.algorithmId(), replacement);
                Closeables.closeAll("Failed to retire replaced incremental state", current);
                return new IncrementalSharedSelection(replacement.loaded.metadata().parameter(), metadata, replacement.loaded::graph);
            }
            var index = new ParameterRevisionIndex(parameterRevisions);
            ParameterRevision target = index.artifact(metadata.latestAlgorithmParameter());
            List<ParameterRevision> changes = null;
            if (current != null && current.key.sameCode(key)
                    && target.trainingCutoffTime().isAfter(current.loaded.metadata().trainingCutoffTime())) {
                changes = index.updatesTo(current.loaded.metadata().trainingCutoffTime(), target.parameterId()).orElse(null);
            }
            if (changes != null) {
                advanceIncrementalState(current, materializeRevisions(definition, changes));
            } else {
                var selected = index.resolve(target.parameterId());
                var chain = materializeRevisions(definition, selected);
                IncrementalStateOwner replacement = loadIncrementalState(inspection, executionContext, key, chain);
                incrementalStates.put(definition.algorithmId(), replacement);
                Closeables.closeAll("Failed to retire replaced incremental state", current);
                current = replacement;
            }
            return new IncrementalSharedSelection(
                    current.loaded.metadata().parameter(),
                    metadata,
                    current.loaded::graph);
        } catch (RuntimeException | Error failure) {
            throw failure;
        } catch (Exception failure) {
            throw new IllegalStateException(
                    "Could not resolve incremental shared state " + definition.algorithmId(),
                    failure);
        }
    }

    private IncrementalSharedSelection resolveHistoricalSharedState(
            AlgorithmArtifactInspection inspection,
            ExecutionContext executionContext,
            ExperimentManagementStateSource stateSource,
            List<ParameterRevision> suppliedRevisions) {
        AlgorithmMetadata metadata = resolveExactSnapshotIdentity(inspection.metadata);
        AlgorithmDefinition definition = inspection.definition;
        try {
            StateKey key = StateKey.from(metadata);
            HistoricalStateOwner current = historicalStates.get(definition.algorithmId());
            if (current == null) {
                List<ParameterStore.HistoryStep> timeline = historicalTimeline(metadata, definition, stateSource, suppliedRevisions);
                current = loadHistoricalState(
                        inspection,
                        executionContext,
                        key,
                        timeline,
                        patchInterval(definition),
                        assumedDelay(definition), (stateSource != null || suppliedRevisions == null)
                                && !(stateSource instanceof FileExperimentManagementStateSource file
                                    && file.overridesParameters(definition.algorithmId())));
                historicalStates.put(definition.algorithmId(), current);
            } else if (!current.key().equals(key)) {
                throw new IllegalArgumentException(
                        "One offline runtime cannot select two histories for " + definition.algorithmId());
            }
            return new IncrementalSharedSelection(
                    current.metadata(),
                    metadata,
                    current.loaded()::graph);
        } catch (RuntimeException | Error failure) {
            throw failure;
        } catch (Exception failure) {
            throw new IllegalStateException(
                    "Could not resolve historical shared state " + definition.algorithmId(),
                    failure);
        }
    }

    /** Offline compositions may identify the exact archive by URI without repeating its ID. */
    private static AlgorithmMetadata resolveExactSnapshotIdentity(AlgorithmMetadata metadata) {
        if (!metadata.hasParameter() || metadata.latestAlgorithmParameter() != null) return metadata;
        String filename = Path.of(URI.create(metadata.absoluteS3AlgorithmParameterPath()).getPath())
                .getFileName().toString();
        String suffix = ParameterArtifactType.SNAPSHOT.suffix();
        if (!filename.endsWith(suffix)) {
            throw new IllegalArgumentException("Historical selection must name a complete parameter snapshot: "
                    + metadata.absoluteS3AlgorithmParameterPath());
        }
        return metadata.withParameterId(filename.substring(0, filename.length() - suffix.length()));
    }

    private static ParameterStore mountedStore(AlgorithmMetadata metadata, AlgorithmDefinition definition) throws IOException {
        return ParameterStore.discoverContaining(Path.of(URI.create(metadata.absoluteS3AlgorithmParameterPath())), definition);
    }

    private List<ParameterStore.HistoryStep> historicalTimeline(AlgorithmMetadata metadata, AlgorithmDefinition definition,
            ExperimentManagementStateSource stateSource, List<ParameterRevision> suppliedRevisions) throws Exception {
        if (stateSource == null && suppliedRevisions != null) {
            var index = new ParameterRevisionIndex(suppliedRevisions);
            var result = new ArrayList<ParameterStore.HistoryStep>();
            for (var step : index.historyFrom(metadata.latestAlgorithmParameter())) {
                result.add(new ParameterStore.HistoryStep(materializeRevision(definition, step.artifact()), step.parameterIds()));
            }
            return List.copyOf(result);
        }
        if (stateSource == null) {
            return mountedStore(metadata, definition).historyFrom(metadata.latestAlgorithmParameter());
        }
        ParameterRevision first = stateSource.getParameterRevision(metadata.latestAlgorithmParameter());
        if (first.artifactType().equals("patch")) {
            // The binding preserves the selected target; replay starts from its bootstrap.
            first = stateSource.getLatestSnapshot(definition.algorithmId(), first.baseTrainingCutoffTime());
            if (first == null) {
                throw new IllegalArgumentException("No bootstrap snapshot for " + definition.algorithmId()
                        + " at or before the base of " + metadata.latestAlgorithmParameter());
            }
        }
        var revisions = new ArrayList<ParameterRevision>();
        revisions.add(first);
        Instant historyThrough = Instant.now();
        revisions.addAll(stateSource.getParameterRevisions(
                definition.algorithmId(), first.trainingCutoffTime(), historyThrough));
        var result = new ArrayList<ParameterStore.HistoryStep>();
        for (var step : new ParameterRevisionIndex(revisions).historyFrom(first.parameterId())) {
            result.add(new ParameterStore.HistoryStep(materializeRevision(definition, step.artifact()), step.parameterIds()));
        }
        return List.copyOf(result);
    }

    private List<ParameterStore.Artifact> materializeRevisions(AlgorithmDefinition definition, List<ParameterRevision> revisions)
            throws IOException {
        var artifacts = new ArrayList<ParameterStore.Artifact>();
        for (ParameterRevision revision : revisions) artifacts.add(materializeRevision(definition, revision));
        return List.copyOf(artifacts);
    }

    private ParameterStore.Artifact materializeRevision(AlgorithmDefinition definition, ParameterRevision revision) throws IOException {
        return ParameterStore.inspect(parameterArtifactMirror.materialize(revision.uri()), definition);
    }

    private HistoricalStateOwner loadHistoricalState(
            AlgorithmArtifactInspection inspection,
            ExecutionContext executionContext,
            StateKey key,
            List<ParameterStore.HistoryStep> timeline,
            Duration updateInterval,
            Duration assumedDelay, boolean useRecordedParameters) throws Exception {
        ArtifactLease artifact = inspection.artifact.retain();
        try {
            ParameterStateLoader<Object> loader = artifact.artifact()
                    .asProvider(artifact.source(), null)
                    .factory()
                    .parameterStateLoader(inspection.definition, executionContext);
            ParameterStateLoader.LoadedHistory<Object> loaded = loader.loadHistory(
                    timeline, updateInterval, assumedDelay, useRecordedParameters);
            return new HistoricalStateOwner(
                    key,
                    artifact,
                    timeline.getLast().artifact().metadata().parameter(),
                    loaded);
        } catch (Exception | Error failure) {
            Closeables.closeAfterFailure(failure, artifact);
            throw failure;
        }
    }

    private static Duration patchInterval(AlgorithmDefinition definition) {
        var value = definition.rawAlgorithmDefinition().required("parameter_updates").required("patch_interval");
        if (!value.isTextual()) {
            throw new IllegalArgumentException("parameter_updates.patch_interval must be an ISO-8601 duration");
        }
        try {
            Duration interval = Duration.parse(value.textValue());
            if (interval.isNegative() || interval.isZero()) throw new IllegalArgumentException();
            return interval;
        } catch (RuntimeException error) {
            throw new IllegalArgumentException(
                    "parameter_updates.patch_interval must be a positive ISO-8601 duration", error);
        }
    }

    private static Duration assumedDelay(AlgorithmDefinition definition) {
        var updates = definition.rawAlgorithmDefinition().required("parameter_updates");
        var value = updates.get("assumed_delay");
        if (value == null) return Duration.ofMinutes(5);
        if (!value.isTextual()) {
            throw new IllegalArgumentException("parameter_updates.assumed_delay must be an ISO-8601 duration");
        }
        try {
            Duration delay = Duration.parse(value.textValue());
            if (delay.isNegative()) throw new IllegalArgumentException();
            return delay;
        } catch (RuntimeException error) {
            throw new IllegalArgumentException(
                    "parameter_updates.assumed_delay must be a non-negative ISO-8601 duration", error);
        }
    }

    private static boolean usesParameterPatches(AlgorithmDefinition definition) {
        var updates = definition.rawAlgorithmDefinition().get("parameter_updates");
        return updates != null && updates.isObject() && updates.has("patch_interval");
    }

    private IncrementalStateOwner loadIncrementalState(
            AlgorithmArtifactInspection inspection,
            ExecutionContext executionContext,
            StateKey key,
            List<ParameterStore.Artifact> chain) throws Exception {
        ArtifactLease artifact = inspection.artifact.retain();
        try {
            ParameterStateLoader<Object> loader = artifact.artifact()
                    .asProvider(artifact.source(), null)
                    .factory()
                    .parameterStateLoader(inspection.definition, executionContext);
            ParameterStateLoader.LoadedState<Object> loaded = loader.load(chain);
            return new IncrementalStateOwner(key, artifact, loader, loaded);
        } catch (Exception | Error failure) {
            Closeables.closeAfterFailure(failure, artifact);
            throw failure;
        }
    }

    private static void advanceIncrementalState(
            IncrementalStateOwner current, List<ParameterStore.Artifact> changes) throws Exception {
        ParameterStateLoader.LoadedState<Object> candidate = current.loaded;
        try {
            for (ParameterStore.Artifact change : changes) {
                var next = change.metadata().artifactType() == ParameterArtifactType.SNAPSHOT
                        ? current.loader.snapshot(change) : current.loader.apply(candidate, change);
                if (candidate != current.loaded) candidate.close();
                candidate = next;
            }
        } catch (Exception | Error failure) {
            if (candidate != current.loaded) Closeables.closeAfterFailure(failure, candidate);
            throw failure;
        }
        var previous = current.loaded;
        current.loaded = candidate;
        previous.close();
    }

    private void retireUnselectedIncrementalStates(Set<AlgorithmId> selected) {
        ArrayList<IncrementalStateOwner> retired = new ArrayList<>();
        incrementalStates.entrySet().removeIf(entry -> {
            if (selected.contains(entry.getKey())) return false;
            retired.add(entry.getValue());
            return true;
        });
        Closeables.closeAll(
                "Failed to retire unselected incremental states",
                retired.toArray(AutoCloseable[]::new));
    }

    private CachedSharedNode acquireSharedNode(SharedNodeRevision revision) {
        synchronized (lifecycleLock) {
            requireOpen();
            GraphOwner cached = liveSharedNodes.get(revision);
            if (cached == null) {
                return null;
            }
            cached.references++;
            return new CachedSharedNode(cached);
        }
    }

    private CachedSharedNode acquireIncrementalSharedNode(
            SharedNodeRevision revision,
            Supplier<AlgorithmGraph<?>> graphFactory) {
        CachedSharedNode cached = acquireSharedNode(revision);
        if (cached != null) {
            return cached;
        }
        CachedSharedNode loaded = new CachedSharedNode(createSharedNode(revision, graphFactory, null));
        try {
            synchronized (lifecycleLock) {
                requireOpen();
                liveSharedNodes.put(revision, loaded.owner);
            }
            return loaded;
        } catch (RuntimeException | Error failure) {
            Closeables.closeAfterFailure(failure, loaded);
            throw failure;
        }
    }

    private record GraphKey(
            ParameterizedAlgorithmId algorithm,
            Map<String, GraphKey> dependencies,
            Map<AlgorithmId, ProviderSelection> sharedArtifacts) {
        private GraphKey {
            algorithm = Objects.requireNonNull(algorithm, "algorithm must not be null");
            dependencies = immutableGraphKeys(dependencies);
            sharedArtifacts = immutableProviderSelections(sharedArtifacts);
        }

        private static Map<String, GraphKey> immutableGraphKeys(
                Map<String, ? extends GraphKey> dependencies) {
            return Collections.unmodifiableMap(new java.util.TreeMap<>(
                    Objects.requireNonNull(dependencies, "dependencies must not be null")));
        }
    }

    /** One artifact inspection retained while a serving snapshot is prepared. */
    static final class AlgorithmArtifactInspection implements AutoCloseable {
        private final AlgorithmMetadata metadata;
        private final ArtifactLease artifact;
        private final AlgorithmDefinition definition;
        private final Set<String> reachableSlotNames;
        private final Set<String> optionalSlotNames;
        private final Map<AlgorithmId, AlgorithmDefinition> packagedDefinitions;
        private final Set<AlgorithmId> sharedDependencies;

        private AlgorithmArtifactInspection(
                AlgorithmMetadata metadata,
                ArtifactLease artifact,
                AlgorithmDefinition definition,
                Set<String> reachableSlotNames,
                Set<String> optionalSlotNames,
                Map<AlgorithmId, AlgorithmDefinition> packagedDefinitions,
                Set<AlgorithmId> sharedDependencies) {
            this.metadata = Objects.requireNonNull(metadata, "metadata must not be null");
            this.artifact = Objects.requireNonNull(artifact, "artifact must not be null");
            this.definition = Objects.requireNonNull(definition, "definition must not be null");
            this.reachableSlotNames = Set.copyOf(
                    Objects.requireNonNull(reachableSlotNames, "reachableSlotNames must not be null"));
            this.optionalSlotNames = Set.copyOf(
                    Objects.requireNonNull(optionalSlotNames, "optionalSlotNames must not be null"));
            this.packagedDefinitions = Map.copyOf(
                    Objects.requireNonNull(packagedDefinitions, "packagedDefinitions must not be null"));
            this.sharedDependencies = Set.copyOf(
                    Objects.requireNonNull(sharedDependencies, "sharedDependencies must not be null"));
        }

        AlgorithmDefinition definition() {
            return definition;
        }

        ClassLoader artifactClassLoader() {
            return artifact.artifact().asProvider(metadata.algorithmId().value(), null).classLoader();
        }

        Set<String> reachableSlotNames() {
            return reachableSlotNames;
        }

        /** Reachable slots that are declared optional everywhere in this graph. */
        Set<String> optionalSlotNames() {
            return optionalSlotNames;
        }

        Set<AlgorithmId> sharedDependencies() {
            return sharedDependencies;
        }

        @Override
        public void close() {
            artifact.close();
        }
    }

    /** Snapshot-wide fixed providers and independently published shared parameters. */
    static final class SharedArtifactCatalog implements AutoCloseable {
        private static final Comparator<AlgorithmId> BY_ALGORITHM_ID = Comparator
                .comparing(AlgorithmId::algorithmName)
                .thenComparing(AlgorithmId::algorithmVersion);
        private final Map<AlgorithmId, ArtifactLease> providers;
        private final Map<AlgorithmId, SharedParameterSelection> parameters;
        private final Map<AlgorithmId, ProviderSelection> providerSelections;
        private final Map<AlgorithmId, SharedNodeRevision> sharedNodeRevisions;
        private final Map<AlgorithmId, CachedSharedNode> retainedSharedNodes;
        private final Function<AlgorithmMetadata, ParameterArchiveLease> acquireParameters;
        private final Map<ParameterArchiveKey, ParameterArchiveLease> ownedParameterArchives;

        private SharedArtifactCatalog(
                Map<AlgorithmId, ArtifactLease> providers,
                Map<AlgorithmId, SharedParameterSelection> parameters,
                Map<AlgorithmId, ProviderSelection> providerSelections,
                Map<AlgorithmId, SharedNodeRevision> sharedNodeRevisions,
                Map<AlgorithmId, CachedSharedNode> retainedSharedNodes,
                Function<AlgorithmMetadata, ParameterArchiveLease> acquireParameters,
                Map<ParameterArchiveKey, ParameterArchiveLease> ownedParameterArchives) {
            this.providers = retainProviders(providers);
            this.parameters = Collections.unmodifiableMap(new LinkedHashMap<>(parameters));
            this.providerSelections = immutableProviderSelections(providerSelections);
            this.sharedNodeRevisions = Map.copyOf(sharedNodeRevisions);
            this.retainedSharedNodes = Map.copyOf(retainedSharedNodes);
            this.acquireParameters = acquireParameters;
            this.ownedParameterArchives = new LinkedHashMap<>(ownedParameterArchives);
        }

        private static SharedArtifactCatalog create(
                Collection<AlgorithmArtifactInspection> inspections,
                Function<AlgorithmMetadata, ParameterArchiveLease> acquireParameters,
                SharedParameterMetadataCache metadataCache,
                Function<SharedNodeRevision, CachedSharedNode> acquireSharedNode,
                BiFunction<SharedNodeRevision, Supplier<AlgorithmGraph<?>>, CachedSharedNode>
                        acquireIncrementalSharedNode,
                Map<AlgorithmId, IncrementalSharedSelection> incrementalSelections,
                AlgorithmDependencies applicationBindings) {
            ArrayList<ProviderCandidate> candidates = new ArrayList<>();
            java.util.TreeSet<AlgorithmId> required = new java.util.TreeSet<>(BY_ALGORITHM_ID);
            ArrayList<AlgorithmArtifactInspection> resolvedInspections = new ArrayList<>();
            for (AlgorithmArtifactInspection inspection : inspections) {
                AlgorithmArtifactInspection resolved = Objects.requireNonNull(
                        inspection,
                        "inspections must not contain null");
                resolvedInspections.add(resolved);
                required.addAll(resolved.sharedDependencies);
                candidates.add(new ProviderCandidate(resolved.artifact, resolved.definition));
            }
            candidates.sort(Comparator
                    .comparing((ProviderCandidate candidate) -> candidate.artifact().source())
                    .thenComparing(candidate -> candidate.artifact().algorithmId().value())
                    .thenComparing(candidate -> candidate.definition().algorithmId().value()));
            LinkedHashMap<AlgorithmId, List<ProviderCandidate>> candidatesByAlgorithmId = new LinkedHashMap<>();
            for (ProviderCandidate candidate : candidates) {
                candidatesByAlgorithmId.computeIfAbsent(
                                candidate.definition().algorithmId(), ignored -> new ArrayList<>())
                        .add(candidate);
            }

            ArrayList<ParameterArchiveCandidate> parameterArchives = new ArrayList<>();
            LinkedHashMap<ParameterArchiveKey, ParameterArchiveLease> stagedArchives = new LinkedHashMap<>();
            LinkedHashMap<AlgorithmId, CachedSharedNode> retainedSharedNodes = new LinkedHashMap<>();
            LinkedHashSet<ParameterArchiveKey> activeParameterArchives = new LinkedHashSet<>();
            for (AlgorithmArtifactInspection inspection : resolvedInspections) {
                if (inspection.metadata.hasParameter()
                        && required.contains(inspection.definition.algorithmId())
                        && !incrementalSelections.containsKey(inspection.definition.algorithmId())) {
                    activeParameterArchives.add(ParameterArchiveKey.from(inspection.metadata));
                }
            }
            metadataCache.retainOnly(activeParameterArchives);
            try {
                for (AlgorithmArtifactInspection inspection : resolvedInspections) {
                    if (inspection.metadata.hasParameter()
                            && required.contains(inspection.definition.algorithmId())
                            && !incrementalSelections.containsKey(inspection.definition.algorithmId())) {
                        ParameterArchiveKey key = ParameterArchiveKey.from(inspection.metadata);
                        ParameterArchiveInspection parameterInspection = metadataCache.getOrInspect(
                                key,
                                () -> {
                                    ParameterArchiveLease archive =
                                            acquireParameters.apply(inspection.metadata);
                                    stagedArchives.put(key, archive);
                                    return new ParameterArchiveInspection(
                                            inspectParameterMetadata(inspection, archive),
                                            archive);
                                });
                        parameterArchives.add(new ParameterArchiveCandidate(
                                inspection,
                                key,
                                parameterInspection.metadata(),
                                parameterInspection.archive()));
                    }
                }

                LinkedHashMap<AlgorithmId, ArtifactLease> providers = new LinkedHashMap<>();
                LinkedHashMap<AlgorithmId, SharedParameterSelection> parameters = new LinkedHashMap<>();
                LinkedHashMap<AlgorithmId, SharedParameterSelection> selectedParameterCandidates =
                        new LinkedHashMap<>();
                LinkedHashMap<AlgorithmId, ProviderSelection> selections = new LinkedHashMap<>();
                LinkedHashMap<AlgorithmId, ProviderCandidate> selectedProviders = new LinkedHashMap<>();
                for (AlgorithmId requiredId : required) {
                    List<ProviderCandidate> providersForAlgorithm = candidatesByAlgorithmId.get(requiredId);
                    if (providersForAlgorithm == null || providersForAlgorithm.size() != 1) {
                        throw new IllegalArgumentException(
                                "Shared dependency requires exactly one independently selected artifact: " + requiredId);
                    }
                    ProviderCandidate selectedProvider = providersForAlgorithm.getFirst();
                    IncrementalSharedSelection incremental = incrementalSelections.get(requiredId);
                    SharedParameterSelection selectedParameters = incremental == null
                            ? selectedParameters(requiredId, parameterArchives)
                            : incremental.parameterSelection();
                    providers.put(requiredId, selectedProvider.artifact());
                    selectedProviders.put(requiredId, selectedProvider);
                    if (selectedParameters != null) {
                        selectedParameterCandidates.put(requiredId, selectedParameters);
                    }
                    ProviderSelection providerSelection = new ProviderSelection(
                            selectedProvider.artifact().algorithmId(),
                            selectedProvider.definition().algorithmId(),
                            Optional.ofNullable(selectedParameters)
                                    .map(SharedParameterSelection::revision));
                    selections.put(requiredId, providerSelection);
                }

                Map<AlgorithmId, SharedNodeRevision> sharedNodeRevisions = sharedNodeRevisions(
                        selectedProviders,
                        selections,
                        applicationBindings);
                for (AlgorithmId requiredId : required) {
                    SharedParameterSelection selectedParameters = selectedParameterCandidates.get(requiredId);
                    SharedNodeRevision revision = sharedNodeRevisions.get(requiredId);
                    IncrementalSharedSelection incremental = incrementalSelections.get(requiredId);
                    CachedSharedNode retainedNode = incremental == null
                            ? acquireSharedNode.apply(revision)
                            : acquireIncrementalSharedNode.apply(revision, incremental.graph());
                    if (retainedNode != null) {
                        retainedSharedNodes.put(requiredId, retainedNode);
                        if (selectedParameters != null) {
                            parameters.put(requiredId, selectedParameters.withoutArchive());
                        }
                        continue;
                    }
                    if (selectedParameters != null) {
                        ParameterArchiveLease selectedArchive = selectedParameters.archive();
                        if (selectedArchive == null) {
                            selectedArchive = stagedArchives.computeIfAbsent(
                                    selectedParameters.key(),
                                    ignored -> acquireParameters.apply(
                                            selectedParameters.sourceMetadata()));
                        }
                        parameters.put(requiredId, selectedParameters.withArchive(selectedArchive));
                    }
                }
                return new SharedArtifactCatalog(
                        providers,
                        parameters,
                        selections,
                        sharedNodeRevisions,
                        retainedSharedNodes,
                        acquireParameters,
                        stagedArchives);
            } catch (RuntimeException | Error failure) {
                closeAfterFailure(retainedSharedNodes.values(), failure);
                closeAfterFailure(stagedArchives.values(), failure);
                throw failure;
            }
        }

        private static Map<AlgorithmId, SharedNodeRevision> sharedNodeRevisions(
                Map<AlgorithmId, ProviderCandidate> selectedProviders,
                Map<AlgorithmId, ProviderSelection> selections,
                AlgorithmDependencies applicationBindings) {
            Objects.requireNonNull(applicationBindings, "applicationBindings must not be null");
            LinkedHashMap<AlgorithmId, Set<AlgorithmId>> directDependencies = new LinkedHashMap<>();
            selectedProviders.forEach((algorithmId, provider) -> directDependencies.put(
                    algorithmId,
                    directSharedDependencies(
                            provider,
                            applicationBindings)));

            LinkedHashMap<AlgorithmId, SharedNodeRevision> revisions = new LinkedHashMap<>();
            for (AlgorithmId algorithmId : selectedProviders.keySet()) {
                resolveSharedNodeRevision(
                        algorithmId,
                        directDependencies,
                        selections,
                        revisions,
                        new LinkedHashSet<>());
            }
            return Map.copyOf(revisions);
        }

        private static Set<AlgorithmId> directSharedDependencies(
                ProviderCandidate provider,
                AlgorithmDependencies applicationBindings) {
            AlgorithmGraphInspection inspection = provider.artifact().artifact().inspectSharedDependencies(
                    provider.definition(),
                    applicationBindings);
            if (!inspection.reachableSlotNames().isEmpty()) {
                String slotName = inspection.reachableSlotNames().iterator().next();
                throw new IllegalArgumentException(
                        "Shared algorithm " + provider.definition().algorithmId()
                                + " cannot contain slot dependency " + slotName
                                + "; a shared instance has one runtime identity across root compositions");
            }
            return Set.copyOf(inspection.sharedDependencies());
        }

        private static SharedNodeRevision resolveSharedNodeRevision(
                AlgorithmId algorithmId,
                Map<AlgorithmId, Set<AlgorithmId>> directDependencies,
                Map<AlgorithmId, ProviderSelection> selections,
                Map<AlgorithmId, SharedNodeRevision> resolved,
                Set<AlgorithmId> activePath) {
            SharedNodeRevision existing = resolved.get(algorithmId);
            if (existing != null) {
                return existing;
            }
            if (!activePath.add(algorithmId)) {
                throw new IllegalArgumentException(
                        "Cyclic shared dependency while selecting shared revisions: " + activePath);
            }
            try {
                ProviderSelection ownSelection = selections.get(algorithmId);
                if (ownSelection == null) {
                    throw new IllegalStateException("No provider selection for shared algorithm " + algorithmId);
                }
                LinkedHashMap<AlgorithmId, ProviderSelection> transitiveSelections = new LinkedHashMap<>();
                transitiveSelections.put(algorithmId, ownSelection);
                for (AlgorithmId dependency : directDependencies.getOrDefault(algorithmId, Set.of())) {
                    SharedNodeRevision dependencyRevision = resolveSharedNodeRevision(
                            dependency,
                            directDependencies,
                            selections,
                            resolved,
                            activePath);
                    transitiveSelections.putAll(dependencyRevision.transitiveSelections());
                }
                SharedNodeRevision revision = new SharedNodeRevision(algorithmId, transitiveSelections);
                resolved.put(algorithmId, revision);
                return revision;
            } finally {
                activePath.remove(algorithmId);
            }
        }

        private static Map<AlgorithmId, AlgorithmParameterMetadata> inspectParameterMetadata(
                AlgorithmArtifactInspection inspection,
                ParameterArchiveLease archive) {
            LinkedHashMap<AlgorithmId, AlgorithmParameterMetadata> metadata = new LinkedHashMap<>();
            for (AlgorithmId algorithmId : inspection.packagedDefinitions.keySet()) {
                if (containsParameterMetadata(archive.file(), algorithmId)) {
                    metadata.put(
                            algorithmId,
                            AlgorithmUtils.readAlgorithmParameterMetadata(
                                    algorithmId,
                                    archive.file(),
                                    true));
                }
            }
            return Map.copyOf(metadata);
        }

        private static SharedParameterSelection selectedParameters(
                AlgorithmId algorithmId,
                List<ParameterArchiveCandidate> archives) {
            for (ParameterArchiveCandidate candidate : archives) {
                if (!candidate.inspection().definition.algorithmId().equals(algorithmId)) {
                    continue;
                }
                AlgorithmParameterMetadata metadata = candidate.metadata().get(algorithmId);
                if (metadata == null) {
                    throw new IllegalArgumentException("Published shared parameter has no metadata for " + algorithmId);
                }
                String expectedId = candidate.inspection().metadata.latestAlgorithmParameter();
                if (expectedId != null && !expectedId.equals(metadata.parameterId())) {
                    throw new IllegalArgumentException("Published shared parameter identity differs from selection: " + algorithmId);
                }
                return new SharedParameterSelection(
                        metadata,
                        candidate.inspection().metadata,
                        candidate.archive(),
                        candidate.key());
            }
            return null;
        }

        private static boolean containsParameterMetadata(File archive, AlgorithmId algorithmId) {
            if (archive.isDirectory()) {
                return new File(archive, algorithmId.algorithmName() + "/algorithm-parameters.json").isFile();
            }
            try (ZipFile zip = new ZipFile(archive)) {
                return zip.getEntry(algorithmId.algorithmName() + "/algorithm-parameters.json") != null;
            } catch (IOException error) {
                throw new MalformedAlgorithmException(error);
            }
        }

        private static Map<AlgorithmId, ArtifactLease> retainProviders(
                Map<AlgorithmId, ArtifactLease> providers) {
            LinkedHashMap<AlgorithmId, ArtifactLease> retained = new LinkedHashMap<>();
            try {
                providers.forEach((algorithmId, artifact) ->
                        retained.put(algorithmId, artifact.retain()));
                return Collections.unmodifiableMap(retained);
            } catch (RuntimeException | Error failure) {
                closeAfterFailure(retained.values(), failure);
                throw failure;
            }
        }

        @Override
        public void close() {
            ArrayList<AutoCloseable> resources = new ArrayList<>();
            resources.addAll(ownedParameterArchives.values());
            resources.addAll(retainedSharedNodes.values());
            resources.addAll(providers.values());
            Closeables.closeAll(
                    "Failed to close shared artifact catalog",
                    resources.toArray(AutoCloseable[]::new));
        }

        private ParameterArchiveLease stagedParameters(
                AlgorithmArtifactInspection inspection) {
            if (!inspection.metadata.hasParameter()) {
                return null;
            }
            return ownedParameterArchives.computeIfAbsent(
                    ParameterArchiveKey.from(inspection.metadata),
                    ignored -> acquireParameters.apply(inspection.metadata));
        }

        private SelectedSharedArtifacts requiredBy(AlgorithmArtifactInspection inspection) {
            Objects.requireNonNull(inspection, "inspection must not be null");
            LinkedHashMap<AlgorithmId, ArtifactLease> requiredProviders = new LinkedHashMap<>();
            LinkedHashMap<AlgorithmId, SharedParameterSelection> requiredParameters = new LinkedHashMap<>();
            LinkedHashMap<AlgorithmId, ProviderSelection> requiredSelections = new LinkedHashMap<>();
            LinkedHashMap<AlgorithmId, SharedNodeRevision> requiredRevisions = new LinkedHashMap<>();
            java.util.TreeSet<AlgorithmId> requiredIds = new java.util.TreeSet<>(BY_ALGORITHM_ID);
            for (AlgorithmId directDependency : inspection.sharedDependencies) {
                SharedNodeRevision revision = sharedNodeRevisions.get(directDependency);
                if (revision == null) {
                    throw new IllegalStateException(
                            "Shared provider catalog is missing revision " + directDependency);
                }
                requiredIds.addAll(revision.transitiveSelections().keySet());
            }
            requiredIds.forEach(algorithmId -> {
                        ArtifactLease provider = providers.get(algorithmId);
                        ProviderSelection selection = providerSelections.get(algorithmId);
                        if (provider == null || selection == null) {
                            throw new IllegalStateException(
                                    "Shared provider catalog is missing " + algorithmId);
                        }
                        requiredProviders.put(algorithmId, provider);
                        SharedNodeRevision revision = sharedNodeRevisions.get(algorithmId);
                        if (revision == null) {
                            throw new IllegalStateException(
                                    "Shared provider catalog is missing revision " + algorithmId);
                        }
                        requiredRevisions.put(algorithmId, revision);
                        SharedParameterSelection parameterSelection = parameters.get(algorithmId);
                        if (parameterSelection != null) {
                            requiredParameters.put(algorithmId, parameterSelection);
                        }
                        requiredSelections.put(algorithmId, selection);
                    });
            return new SelectedSharedArtifacts(
                    requiredProviders,
                    requiredParameters,
                    requiredSelections,
                    requiredRevisions);
        }
    }

    /** Immutable borrowed selection, valid within its owning catalog's preparation scope. */
    private record SelectedSharedArtifacts(
            Map<AlgorithmId, ArtifactLease> artifacts,
            Map<AlgorithmId, SharedParameterSelection> parameters,
            Map<AlgorithmId, ProviderSelection> providerSelections,
            Map<AlgorithmId, SharedNodeRevision> sharedNodeRevisions) {
        private SelectedSharedArtifacts {
            artifacts = Map.copyOf(artifacts);
            parameters = Map.copyOf(parameters);
            providerSelections = immutableProviderSelections(providerSelections);
            sharedNodeRevisions = Map.copyOf(sharedNodeRevisions);
        }

        private Map<AlgorithmId, AlgorithmArtifactProvider> providers() {
            LinkedHashMap<AlgorithmId, AlgorithmArtifactProvider> resolved = new LinkedHashMap<>();
            artifacts.forEach((algorithmId, holder) -> {
                SharedParameterSelection selection = parameters.get(algorithmId);
                File parameterFile = selection == null || selection.archive() == null
                        ? null
                        : selection.archive().file();
                resolved.put(algorithmId, holder.artifact().asProvider(holder.source(), parameterFile));
            });
            return Map.copyOf(resolved);
        }
    }

    private record ProviderCandidate(
            ArtifactLease artifact,
            AlgorithmDefinition definition) {
        private ProviderCandidate {
            Objects.requireNonNull(artifact, "artifact must not be null");
            Objects.requireNonNull(definition, "definition must not be null");
        }
    }

    private record ParameterArchiveCandidate(
            AlgorithmArtifactInspection inspection,
            ParameterArchiveKey key,
            Map<AlgorithmId, AlgorithmParameterMetadata> metadata,
            ParameterArchiveLease archive) {
        private ParameterArchiveCandidate {
            Objects.requireNonNull(inspection, "inspection must not be null");
            Objects.requireNonNull(key, "key must not be null");
            metadata = Map.copyOf(Objects.requireNonNull(metadata, "metadata must not be null"));
        }
    }

    private record ParameterArchiveInspection(
            Map<AlgorithmId, AlgorithmParameterMetadata> metadata,
            ParameterArchiveLease archive) {
        private ParameterArchiveInspection {
            metadata = Map.copyOf(Objects.requireNonNull(metadata, "metadata must not be null"));
        }
    }

    private record ParameterArchiveKey(
            AlgorithmId algorithmId,
            Optional<String> expectedParameterId,
            String source) {
        private ParameterArchiveKey {
            Objects.requireNonNull(algorithmId, "algorithmId must not be null");
            Objects.requireNonNull(expectedParameterId, "expectedParameterId must not be null");
            Objects.requireNonNull(source, "source must not be null");
        }

        private static ParameterArchiveKey from(AlgorithmMetadata metadata) {
            return new ParameterArchiveKey(
                    metadata.algorithmId(),
                    Optional.ofNullable(metadata.latestAlgorithmParameter()),
                    metadata.absoluteS3AlgorithmParameterPath());
        }
    }

    private record SharedParameterSelection(
            AlgorithmParameterMetadata metadata,
            AlgorithmMetadata sourceMetadata,
            ParameterArchiveLease archive,
            ParameterArchiveKey key) {
        private SharedParameterSelection {
            Objects.requireNonNull(metadata, "metadata must not be null");
            Objects.requireNonNull(sourceMetadata, "sourceMetadata must not be null");
            Objects.requireNonNull(key, "key must not be null");
        }

        private SharedParameterSelection withArchive(ParameterArchiveLease stagedArchive) {
            return new SharedParameterSelection(
                    metadata,
                    sourceMetadata,
                    Objects.requireNonNull(stagedArchive, "stagedArchive must not be null"),
                    key);
        }

        private SharedParameterSelection withoutArchive() {
            return new SharedParameterSelection(
                    metadata,
                    sourceMetadata,
                    null,
                    key);
        }

        private SharedParameterRevision revision() {
            return new SharedParameterRevision(
                    metadata.parameterId(),
                    metadata.trainingCutoffTime(),
                    metadata.ranAt());
        }
    }

    private record SharedParameterRevision(
            String parameterId,
            Optional<Instant> trainingCutoffTime,
            Instant ranAt) {
        private SharedParameterRevision {
            Objects.requireNonNull(parameterId, "parameterId must not be null");
            Objects.requireNonNull(trainingCutoffTime, "trainingCutoffTime must not be null");
            Objects.requireNonNull(ranAt, "ranAt must not be null");
        }
    }

    /** Starting revision and code identity. Warm online advancement reuses the code across revisions. */
    private record StateKey(
            AlgorithmId algorithmId,
            String jarSource,
            String snapshotSource,
            String snapshotParameterId) {
        private boolean sameCode(StateKey other) {
            return algorithmId.equals(other.algorithmId) && jarSource.equals(other.jarSource);
        }

        private static StateKey from(AlgorithmMetadata metadata) {
            return new StateKey(
                    metadata.algorithmId(),
                    metadata.absoluteS3AlgorithmJarPath(),
                    metadata.absoluteS3AlgorithmParameterPath(),
                    metadata.latestAlgorithmParameter());
        }
    }

    private static final class IncrementalStateOwner implements AutoCloseable {
        private final StateKey key;
        private final ArtifactLease artifact;
        private final ParameterStateLoader<Object> loader;
        private ParameterStateLoader.LoadedState<Object> loaded;

        private IncrementalStateOwner(
                StateKey key,
                ArtifactLease artifact,
                ParameterStateLoader<Object> loader,
                ParameterStateLoader.LoadedState<Object> loaded) {
            this.key = key;
            this.artifact = artifact;
            this.loader = loader;
            this.loaded = loaded;
        }

        @Override
        public void close() {
            Closeables.closeAll("Failed to close incremental state", loaded, artifact);
        }
    }

    Map<AlgorithmId, Set<String>> historicalParameterIds() {
        Map<AlgorithmId, Set<String>> result = new HashMap<>();
        historicalStates.forEach((id, owner) -> result.put(id, owner.loaded().parameterIds()));
        return Map.copyOf(result);
    }

    private record HistoricalStateOwner(
            StateKey key,
            ArtifactLease artifact,
            AlgorithmParameterMetadata metadata,
            ParameterStateLoader.LoadedHistory<Object> loaded) implements AutoCloseable {
        @Override
        public void close() {
            Closeables.closeAll("Failed to close historical state", loaded, artifact);
        }
    }

    private record IncrementalSharedSelection(
            AlgorithmParameterMetadata metadata,
            AlgorithmMetadata sourceMetadata,
            Supplier<AlgorithmGraph<?>> graph) {
        private SharedParameterSelection parameterSelection() {
            return new SharedParameterSelection(
                    metadata,
                    sourceMetadata,
                    null,
                    ParameterArchiveKey.from(sourceMetadata));
        }
    }

    private record ProviderSelection(
            AlgorithmId artifactId,
            AlgorithmId provider,
            Optional<SharedParameterRevision> parameters) {
        private ProviderSelection {
            Objects.requireNonNull(artifactId, "artifactId must not be null");
            Objects.requireNonNull(provider, "provider must not be null");
            Objects.requireNonNull(parameters, "parameters must not be null");
        }
    }

    private record SharedNodeRevision(
            AlgorithmId algorithmId,
            Map<AlgorithmId, ProviderSelection> transitiveSelections) {
        private SharedNodeRevision {
            Objects.requireNonNull(algorithmId, "algorithmId must not be null");
            transitiveSelections = immutableProviderSelections(transitiveSelections);
        }
    }

    /** One independently closeable lease on a cached graph owner. */
    static final class CachedAlgorithmGraph implements AutoCloseable {
        private final GraphOwner owner;
        // Written under the lifecycle lock; prediction only reads it while holding a generation lease.
        private volatile boolean released;

        private CachedAlgorithmGraph(GraphOwner owner) {
            this.owner = Objects.requireNonNull(owner, "owner must not be null");
        }

        CachedAlgorithmGraph retain() {
            synchronized (owner.lock) {
                requireOpen();
                owner.references++;
                return new CachedAlgorithmGraph(owner);
            }
        }

        AlgorithmInstance<?> instance() {
            requireOpen();
            return owner.instance;
        }

        AlgorithmRuntimeId runtimeId() {
            requireOpen();
            return owner.runtimeId;
        }

        AlgorithmGraph<?> graph() {
            requireOpen();
            return owner.graph;
        }

        ClassLoader rootArtifactClassLoader() {
            requireOpen();
            return owner.graph.rootArtifactClassLoader();
        }

        private GraphKey graphKey() {
            requireOpen();
            return (GraphKey) owner.identity;
        }

        @Override
        public void close() {
            synchronized (owner.lock) {
                if (released) {
                    return;
                }
                released = true;
                if (!owner.releaseLocked()) {
                    return;
                }
            }
            owner.closeGraph();
        }

        private void requireOpen() {
            if (released) {
                throw new IllegalStateException("Algorithm graph lease is closed");
            }
        }
    }

    /** Reuses live shared nodes across separate root resolvers. */
    private final class RuntimeSharedNodeInterner implements SharedNodeInterner {
        private final SelectedSharedArtifacts sharedArtifacts;

        private RuntimeSharedNodeInterner(SelectedSharedArtifacts sharedArtifacts) {
            this.sharedArtifacts = sharedArtifacts;
        }

        @Override
        public SharedNode intern(AlgorithmId algorithmId, Supplier<AlgorithmGraph<?>> graphFactory) {
            requireOpen();
            SharedNodeRevision key = sharedArtifacts.sharedNodeRevisions().get(algorithmId);
            if (key == null) {
                throw new IllegalStateException("No provider selection for shared algorithm " + algorithmId);
            }
            CachedSharedNode cached = acquireSharedNode(key);
            if (cached != null) {
                return cached;
            }
            Supplier<AlgorithmGraph<?>> factory = Objects.requireNonNull(
                    graphFactory,
                    "graphFactory must not be null");
            SharedParameterSelection parameters = sharedArtifacts.parameters().get(algorithmId);
            CachedSharedNode loaded = new CachedSharedNode(createSharedNode(
                    key, factory, parameters == null ? null : parameters.archive()));
            try {
                synchronized (lifecycleLock) {
                    requireOpen();
                    liveSharedNodes.put(key, loaded.owner);
                }
                return loaded;
            } catch (RuntimeException | Error failure) {
                Closeables.closeAfterFailure(failure, loaded);
                throw failure;
            }
        }
    }

    private GraphOwner createSharedNode(
            Object key,
            Supplier<AlgorithmGraph<?>> graphFactory,
            ParameterArchiveLease parameters) {
        AlgorithmGraph<?> graph = null;
        ParameterArchiveLease retainedParameters = null;
        AlgorithmAgeMetricLease ageMetricLease = AlgorithmAgeMetricLease.NOOP;
        try {
            retainedParameters = parameters == null ? null : parameters.retain();
            graph = Objects.requireNonNull(
                    graphFactory.get(),
                    "graphFactory must not return null");
            ageMetricLease = registerAgeMetric(graph.root());
            return new GraphOwner(
                    lifecycleLock,
                    liveSharedNodes,
                    key,
                    graph,
                    List.of(),
                    List.of(),
                    retainedParameters,
                    ageMetricLease);
        } catch (RuntimeException | Error failure) {
            Closeables.closeAfterFailure(failure, ageMetricLease);
            Closeables.closeAfterFailure(failure, graph, retainedParameters);
            throw failure;
        }
    }

    /** A parent-graph-owned lease on one runtime-shared node. */
    private static final class CachedSharedNode implements SharedNodeInterner.SharedNode {
        private final GraphOwner owner;
        private volatile boolean released;

        private CachedSharedNode(GraphOwner owner) {
            this.owner = Objects.requireNonNull(owner, "owner must not be null");
        }

        @Override
        public AlgorithmInstance<?> instance() {
            requireOpen();
            return owner.instance;
        }

        @Override
        public AlgorithmRuntimeId runtimeId() {
            requireOpen();
            return owner.runtimeId;
        }

        @Override
        public void close() {
            synchronized (owner.lock) {
                if (released) {
                    return;
                }
                released = true;
                if (!owner.releaseLocked()) {
                    return;
                }
            }
            owner.closeGraph();
        }

        private void requireOpen() {
            if (released) {
                throw new IllegalStateException("Shared algorithm graph lease is closed");
            }
        }
    }

    private static final class GraphOwner {
        private final Object lock;
        private final Map<?, GraphOwner> registry;
        private final Object identity;
        private final AlgorithmGraph<?> graph;
        private final AlgorithmInstance<?> instance;
        private final AlgorithmRuntimeId runtimeId;
        private int references = 1;
        private final List<CachedAlgorithmGraph> dependencies;
        private final List<ArtifactLease> artifacts;
        private final ParameterArchiveLease parameters;
        private final AlgorithmAgeMetricLease ageMetricLease;

        private GraphOwner(
                Object lock,
                Map<?, GraphOwner> registry,
                Object identity,
                AlgorithmGraph<?> graph,
                List<CachedAlgorithmGraph> dependencies,
                List<ArtifactLease> artifacts,
                ParameterArchiveLease parameters,
                AlgorithmAgeMetricLease ageMetricLease) {
            this.lock = lock;
            this.registry = registry;
            this.identity = Objects.requireNonNull(identity, "identity must not be null");
            this.graph = Objects.requireNonNull(graph, "graph must not be null");
            this.instance = graph.root();
            this.runtimeId = graph.runtimeId();
            this.dependencies = List.copyOf(dependencies);
            this.artifacts = List.copyOf(artifacts);
            this.parameters = parameters;
            this.ageMetricLease = ageMetricLease;
        }

        /** Called with the lifecycle lock; the final releaser closes the graph after unlocking. */
        private boolean releaseLocked() {
            if (--references != 0) {
                return false;
            }
            registry.remove(identity, this);
            return true;
        }

        private void closeGraph() {
            ArrayList<AutoCloseable> resources = new ArrayList<>();
            resources.add(graph);
            resources.add(ageMetricLease);
            resources.addAll(dependencies);
            resources.addAll(artifacts);
            resources.add(parameters);
            try {
                Closeables.closeAll(
                        "Failed to close algorithm graph " + identity,
                        resources.toArray(AutoCloseable[]::new));
                LOG.info("Closed algorithm graph {}", identity);
            } catch (RuntimeException | Error failure) {
                LOG.error("Failed to close algorithm graph {}", identity, failure);
                throw failure;
            }
        }
    }

    /** Keeps the source ZIP reusable while a preparation or graph still owns it. */
    private static final class ParameterArchiveOwner {
        private final ParameterArchiveKey key;
        private final DownloadedAlgorithmParameters archive;
        private int references = 1;

        private ParameterArchiveOwner(ParameterArchiveKey key, DownloadedAlgorithmParameters archive) {
            this.key = key;
            this.archive = archive;
        }
    }

    private final class ParameterArchiveLease implements AutoCloseable {
        private final ParameterArchiveOwner owner;
        private boolean released;

        private ParameterArchiveLease(ParameterArchiveOwner owner) {
            this.owner = owner;
        }

        private File file() {
            return owner.archive.file();
        }

        private ParameterArchiveLease retain() {
            synchronized (lifecycleLock) {
                if (released) {
                    throw new IllegalStateException("Parameter archive lease is closed");
                }
                owner.references++;
                return new ParameterArchiveLease(owner);
            }
        }

        @Override
        public void close() throws IOException {
            synchronized (lifecycleLock) {
                if (released) {
                    return;
                }
                released = true;
                if (--owner.references != 0) {
                    return;
                }
                parameterArchives.remove(owner.key, owner);
            }
            owner.archive.close();
        }
    }

    private static final class ArtifactHolder {
        private final Object lock;
        private final Map<AlgorithmId, ArtifactHolder> registry;
        private final AlgorithmId algorithmId;
        private final String source;
        private final DownloadedAlgorithmArtifact artifact;
        private int references = 1;

        private ArtifactHolder(
                Object lock,
                Map<AlgorithmId, ArtifactHolder> registry,
                AlgorithmMetadata metadata,
                String source,
                DownloadedAlgorithmArtifact artifact) {
            this.lock = lock;
            this.registry = registry;
            this.algorithmId = Objects.requireNonNull(metadata, "metadata must not be null").algorithmId();
            this.source = Objects.requireNonNull(source, "source must not be null");
            this.artifact = Objects.requireNonNull(artifact, "artifact must not be null");
        }

        private boolean releaseLocked() {
            if (--references != 0) {
                return false;
            }
            registry.remove(algorithmId, this);
            return true;
        }

        private void closeArtifact() {
            try {
                artifact.close();
                LOG.info("Closed algorithm artifact {}", algorithmId);
            } catch (RuntimeException | Error failure) {
                LOG.error("Failed to close algorithm artifact {}", algorithmId, failure);
                throw failure;
            } catch (Exception failure) {
                throw new RuntimeException("Failed to close algorithm artifact " + algorithmId, failure);
            }
        }
    }

    private static final class ArtifactLease implements AutoCloseable {
        private final ArtifactHolder owner;
        private volatile boolean released;

        private ArtifactLease(ArtifactHolder owner) {
            this.owner = Objects.requireNonNull(owner, "owner must not be null");
        }

        private ArtifactLease retain() {
            synchronized (owner.lock) {
                requireOpen();
                owner.references++;
                return new ArtifactLease(owner);
            }
        }

        private AlgorithmId algorithmId() {
            requireOpen();
            return owner.algorithmId;
        }

        private String source() {
            requireOpen();
            return owner.source;
        }

        private DownloadedAlgorithmArtifact artifact() {
            requireOpen();
            return owner.artifact;
        }

        @Override
        public void close() {
            synchronized (owner.lock) {
                if (released) {
                    return;
                }
                released = true;
                if (!owner.releaseLocked()) {
                    return;
                }
            }
            owner.closeArtifact();
        }

        private void requireOpen() {
            if (released) {
                throw new IllegalStateException("Algorithm artifact lease is closed");
            }
        }
    }

    static final class AlgorithmAgeMetrics implements AutoCloseable {
        private final Object lock;
        private final MeterRegistry registry;
        private final Map<AlgorithmAgeMetricKey, AlgorithmAgeMetricState> states = new LinkedHashMap<>();
        private boolean closed;

        AlgorithmAgeMetrics(MeterRegistry registry, Object lock) {
            this.lock = lock;
            this.registry = Objects.requireNonNull(registry, "registry must not be null");
        }

        AlgorithmAgeMetricLease acquire(
                String algorithmName,
                String parameterId,
                Instant ranAt) {
            synchronized (lock) {
                if (closed) {
                    throw new IllegalStateException("Algorithm age metrics are closed");
                }
                AlgorithmAgeMetricKey key = new AlgorithmAgeMetricKey(algorithmName, parameterId);
                AlgorithmAgeMetricState state = states.get(key);
                if (state == null) {
                    state = new AlgorithmAgeMetricState(ranAt);
                    Gauge gauge = Gauge.builder(ALGORITHM_METRICS_NAME, state, AlgorithmAgeMetricState::ageSeconds)
                            .tags(Tags.of(
                                    ALGORITHM_NAME_KEY,
                                    algorithmName,
                                    PARAMETER_ID_KEY,
                                    parameterId))
                            .register(registry);
                    state.gauge(gauge);
                    states.put(key, state);
                } else if (!Objects.equals(state.ranAt(), ranAt)) {
                    throw new IllegalStateException(
                            "Algorithm parameter identity has inconsistent training timestamps: " + key);
                }
                state.retain();
                return new AlgorithmAgeMetricLease(this, key);
            }
        }

        private void releaseLocked(AlgorithmAgeMetricKey key) {
            if (closed) {
                return;
            }
            AlgorithmAgeMetricState state = states.get(key);
            if (state.release()) {
                states.remove(key);
                registry.remove(state.gauge());
            }
        }

        @Override
        public void close() {
            synchronized (lock) {
                if (closed) {
                    return;
                }
                closed = true;
                states.values().forEach(state -> registry.remove(state.gauge()));
                states.clear();
            }
        }
    }

    private record AlgorithmAgeMetricKey(String algorithmName, String parameterId) {
        private AlgorithmAgeMetricKey {
            Objects.requireNonNull(algorithmName, "algorithmName must not be null");
            Objects.requireNonNull(parameterId, "parameterId must not be null");
        }
    }

    private static final class AlgorithmAgeMetricState {
        private final Instant ranAt;
        private int references;
        private Gauge gauge;

        private AlgorithmAgeMetricState(Instant ranAt) {
            this.ranAt = ranAt;
        }

        private Instant ranAt() {
            return ranAt;
        }

        private void gauge(Gauge registeredGauge) {
            gauge = Objects.requireNonNull(registeredGauge, "registeredGauge must not be null");
        }

        private Gauge gauge() {
            return gauge;
        }

        private void retain() {
            references++;
        }

        private boolean release() {
            references--;
            return references == 0;
        }

        private double ageSeconds() {
            return ranAt == null ? -1 : Instant.now().getEpochSecond() - ranAt.getEpochSecond();
        }
    }

    static final class AlgorithmAgeMetricLease implements AutoCloseable {
        private static final AlgorithmAgeMetricLease NOOP = new AlgorithmAgeMetricLease();

        private final AlgorithmAgeMetrics owner;
        private final AlgorithmAgeMetricKey key;
        private boolean released;

        private AlgorithmAgeMetricLease() {
            owner = null;
            key = null;
        }

        private AlgorithmAgeMetricLease(AlgorithmAgeMetrics owner, AlgorithmAgeMetricKey key) {
            this.owner = Objects.requireNonNull(owner, "owner must not be null");
            this.key = Objects.requireNonNull(key, "key must not be null");
        }

        @Override
        public void close() {
            if (owner == null) {
                return;
            }
            synchronized (owner.lock) {
                if (released) {
                    return;
                }
                released = true;
                owner.releaseLocked(key);
            }
        }
    }

    /**
     * Parsed nested metadata retained by immutable root parameter identity across refreshes.
     *
     * <p>Inspections run on the preparation thread, outside the lifecycle lock. Cache updates and
     * repository shutdown use the lifecycle lock.
     */
    private final class SharedParameterMetadataCache {
        private final Map<ParameterArchiveKey, Map<AlgorithmId, AlgorithmParameterMetadata>> values =
                new LinkedHashMap<>();

        private ParameterArchiveInspection getOrInspect(
                ParameterArchiveKey key,
                Supplier<ParameterArchiveInspection> inspector) {
            Objects.requireNonNull(key, "key must not be null");
            synchronized (lifecycleLock) {
                requireOpen();
                Map<AlgorithmId, AlgorithmParameterMetadata> cached = values.get(key);
                if (cached != null) {
                    return new ParameterArchiveInspection(cached, null);
                }
            }
            ParameterArchiveInspection inspected = Objects.requireNonNull(
                    inspector,
                    "inspector must not be null").get();
            synchronized (lifecycleLock) {
                requireOpen();
                values.put(key, inspected.metadata());
            }
            return inspected;
        }

        private void retainOnly(Set<ParameterArchiveKey> activeKeys) {
            synchronized (lifecycleLock) {
                requireOpen();
                values.keySet().retainAll(Objects.requireNonNull(activeKeys, "activeKeys must not be null"));
            }
        }

        private void clear() {
            synchronized (lifecycleLock) {
                values.clear();
            }
        }
    }

}
