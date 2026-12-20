package com.hotvect.onlineutils.serving;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.data.Response;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.topk.MultiThemedTopKResponse;
import com.hotvect.api.data.topk.TopKRequest;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.onlineutils.experimentmanagement.ExperimentManagementStateSource;
import com.hotvect.onlineutils.experimentmanagement.algodownload.AlgorithmDownloadClient;
import com.hotvect.onlineutils.experimentmanagement.httpclient.FileExperimentManagementStateSource;
import com.hotvect.onlineutils.util.Closeables;
import io.micrometer.core.instrument.MeterRegistry;
import java.nio.file.Path;
import java.util.List;
import java.util.ArrayList;
import java.util.IdentityHashMap;
import java.util.Map;
import java.util.Set;
import java.util.Objects;
import java.util.function.Function;

/**
 * One immutable EMS generation used to route an offline data set record by record.
 * Finish all concurrent task work before closing this runtime; close must not race with use.
 */
public final class EmsPredictionRuntime implements AutoCloseable {
    private final String rootSlot;
    private final AutoCloseable[] owners;
    private final Map<PreparedComposition, SelectedAlgorithmRuntime> selections = new IdentityHashMap<>();
    private final List<SelectedAlgorithmRuntime> preparedCompositions;
    private final Map<AlgorithmId, Set<String>> historicalParameterIds;
    private final ServingSnapshot snapshot;
    private boolean closed;

    private EmsPredictionRuntime(
            String rootSlot,
            AlgorithmRepository algorithmRepository,
            ServingSnapshot snapshot,
            AutoCloseable... owners) {
        this.rootSlot = rootSlot;
        this.snapshot = snapshot;
        this.owners = owners;
        this.historicalParameterIds = algorithmRepository.historicalParameterIds();
        this.preparedCompositions = snapshot.roots(rootSlot).values().stream().map(composition -> {
            var selected = new SelectedAlgorithmRuntime(new AlgorithmRuntimeContext(composition.rootGraph()),
                    AlgorithmSelection.from(rootSlot, composition));
            selections.put(composition, selected);
            return selected;
        }).toList();
    }

    public static Builder builder() {
        return new Builder();
    }

    public <SHARED, ACTION> AlgorithmExecution<Response<ACTION>> invoke(
            String assignmentKey,
            RankingRequest<SHARED, ACTION> request) {
        SelectedAlgorithmRuntime selected = select(assignmentKey);
        return new AlgorithmExecution<>(
                AlgorithmInvocation.invoke(selected.context().algorithmInstance().algorithm(), request),
                selected.selection());
    }

    public <SHARED, ACTION> AlgorithmExecution<Response<ACTION>> invoke(
            String assignmentKey,
            TopKRequest<SHARED> request) {
        SelectedAlgorithmRuntime selected = select(assignmentKey);
        return new AlgorithmExecution<>(
                AlgorithmInvocation.invoke(selected.context().algorithmInstance().algorithm(), request),
                selected.selection());
    }

    public <SHARED, ACTION> AlgorithmExecution<MultiThemedTopKResponse<ACTION>> invokeMultiThemedTopK(
            String assignmentKey, TopKRequest<SHARED> request) {
        SelectedAlgorithmRuntime selected = select(assignmentKey);
        return new AlgorithmExecution<>(
                AlgorithmInvocation.invokeMultiThemedTopK(selected.context().algorithmInstance().algorithm(), request),
                selected.selection());
    }

    /** Returns a borrowed selection, valid until this runtime closes. */
    public SelectedAlgorithmRuntime select(String assignmentKey) {
        requireOpen();
        return selections.get(snapshot.select(rootSlot, assignmentKey));
    }

    /** Keeps retained dependency variants and assigns only the candidate's remaining reachable slots. */
    public SelectedAlgorithmRuntime selectCandidate(AlgorithmSelection recorded, String assignmentKey) {
        requireOpen();
        return selections.get(snapshot.selectCandidate(rootSlot, recorded, assignmentKey));
    }

    public List<AlgorithmDefinition> rootDefinitions() {
        requireOpen();
        return snapshot.rootDefinitions(rootSlot);
    }

    /** Borrowed, already prepared compositions; enumerating these performs no assignment or artifact access. */
    public List<SelectedAlgorithmRuntime> preparedCompositions() {
        requireOpen();
        return preparedCompositions;
    }

    /** Exact state versions available for recorded-selection replay, including equivalent production IDs. */
    public Map<AlgorithmId, Set<String>> historicalParameterIds() {
        requireOpen();
        return historicalParameterIds;
    }

    /** Closes task-owned resources synchronously, after all task work has finished. */
    @Override
    public void close() {
        if (closed) {
            return;
        }
        closed = true;
        Closeables.closeAll("Could not close EMS prediction runtime", owners);
    }

    private void requireOpen() {
        if (closed) {
            throw new IllegalStateException("EMS prediction runtime is closed");
        }
    }

    /** Owns all periods and their shared artifacts/history. Close after all prediction work finishes. */
    public static final class Periods implements AutoCloseable {
        private final List<EmsPredictionRuntime> runtimes;
        private final AutoCloseable[] owners;
        private boolean closed;

        private Periods(List<EmsPredictionRuntime> runtimes, AlgorithmRepository repository,
                AlgorithmDownloadClient downloadClient) {
            this.runtimes = List.copyOf(runtimes);
            var resources = new ArrayList<AutoCloseable>(runtimes);
            resources.add(repository);
            resources.add(downloadClient);
            this.owners = resources.toArray(AutoCloseable[]::new);
        }

        /** Borrowed periods, valid until this owner closes. */
        public List<EmsPredictionRuntime> runtimes() { return runtimes; }

        @Override
        public void close() {
            if (closed) return;
            closed = true;
            Closeables.closeAll("Could not close EMS prediction periods", owners);
        }
    }

    public static final class Builder {
        private String rootSlot;
        private OfflineRoot root;
        private ExperimentManagementStateSource stateSource;
        private final OfflineCompositionLoader.Options options = new OfflineCompositionLoader.Options();

        private Builder() {
        }

        /** Fixes the pipeline root while retaining per-request assignment of dependency slots. */
        public Builder root(OfflineRoot root) {
            this.root = Objects.requireNonNull(root, "root must not be null");
            return this;
        }

        public Builder rootSlot(String rootSlot) {
            if (rootSlot == null || rootSlot.isBlank()) {
                throw new IllegalArgumentException("rootSlot must not be blank");
            }
            this.rootSlot = rootSlot;
            return this;
        }

        /** Sets the state source owned and closed by the runtime. */
        public Builder stateSource(ExperimentManagementStateSource stateSource) {
            this.stateSource = Objects.requireNonNull(stateSource, "stateSource must not be null");
            return this;
        }

        /** Sets the artifact client owned and closed by the runtime. */
        public Builder downloadClient(AlgorithmDownloadClient downloadClient) {
            options.downloadClient(downloadClient);
            return this;
        }

        public Builder scratchDirectory(Path scratchDirectory) {
            options.scratchDirectory(scratchDirectory);
            return this;
        }

        public Builder algorithmParentClassLoader(ClassLoader algorithmParentClassLoader) {
            options.algorithmParentClassLoader(algorithmParentClassLoader);
            return this;
        }

        /** Sets the execution context supplied when selected algorithms are constructed. */
        public Builder executionContext(ExecutionContext executionContext) {
            options.executionContext(executionContext);
            return this;
        }

        /** Resolves the final execution context from inspected root definitions before construction. */
        public Builder resolveExecutionContext(
                Function<List<AlgorithmDefinition>, ExecutionContext> executionContextResolver) {
            options.resolveExecutionContext(executionContextResolver);
            return this;
        }

        /** Overrides the default local state directory beneath the scratch directory. */
        public Builder localStateRoot(Path localStateRoot) {
            options.localStateRoot(localStateRoot);
            return this;
        }

        public Builder enableFeatureLogging(boolean enableFeatureLogging) {
            options.enableFeatureLogging(enableFeatureLogging);
            return this;
        }

        public Builder meterRegistry(MeterRegistry meterRegistry) {
            options.meterRegistry(meterRegistry);
            return this;
        }

        public EmsPredictionRuntime build() throws Exception {
            String selectedRoot = Objects.requireNonNull(rootSlot, "rootSlot is required");
            ExperimentManagementStateSource selectedStateSource = Objects.requireNonNull(
                    stateSource,
                    "stateSource is required");
            try {
                return OfflineCompositionLoader.load(options, (repository, downloadClient, resolveExecutionContext) -> {
                    ServingSnapshot snapshot = prepare(selectedRoot, selectedStateSource, repository, resolveExecutionContext);
                    return new EmsPredictionRuntime(selectedRoot, repository, snapshot,
                            snapshot, repository, selectedStateSource, downloadClient);
                });
            } catch (Exception | Error failure) {
                Closeables.closeAfterFailure(failure, selectedStateSource);
                throw failure;
            }
        }

        /** Prepares an exported history using one repository and its common feature-history inventory. */
        public Periods buildPeriods(List<? extends ExperimentManagementStateSource> stateSources) throws Exception {
            String selectedRoot = Objects.requireNonNull(rootSlot, "rootSlot is required");
            var runtimes = new ArrayList<EmsPredictionRuntime>();
            try {
                return OfflineCompositionLoader.load(options, (repository, downloadClient, resolveExecutionContext) -> {
                    try {
                        for (var source : stateSources) {
                            ServingSnapshot snapshot = prepare(selectedRoot, source, repository, resolveExecutionContext);
                            runtimes.add(new EmsPredictionRuntime(selectedRoot, repository, snapshot, snapshot, source));
                        }
                        return new Periods(runtimes, repository, downloadClient);
                    } catch (Exception | Error failure) {
                        Closeables.closeAfterFailure(failure, runtimes.toArray(AutoCloseable[]::new));
                        throw failure;
                    }
                });
            } catch (Exception | Error failure) {
                // Prepared periods already closed their source; also close the failed and unvisited sources.
                Closeables.closeAfterFailure(failure,
                        stateSources.subList(runtimes.size(), stateSources.size()).toArray(AutoCloseable[]::new));
                throw failure;
            }
        }

        private ServingSnapshot prepare(String selectedRoot, ExperimentManagementStateSource source,
                AlgorithmRepository repository,
                Function<List<AlgorithmDefinition>, ExecutionContext> resolveExecutionContext) throws Exception {
            validatePinnedRoot(selectedRoot, source);
            ServingSnapshotPreparer preparer = new ServingSnapshotPreparer(
                    Set.of(selectedRoot), repository, source,
                    (slotName, instance) -> OfflineServingRootValidator.validate("EMS prediction root " + slotName, instance),
                    root);
            try (ServingSnapshotPreparer.Preparation preparation = preparer.inspect()) {
                ExecutionContext executionContext = resolveExecutionContext.apply(preparation.rootDefinitions(selectedRoot));
                ServingSnapshot snapshot = preparer.prepareInspected(preparation, executionContext);
                try {
                    OfflineServingRootValidator.validateCompatible(
                            "EMS prediction root " + selectedRoot, snapshot.rootInstances(selectedRoot));
                    if (root == null) validatePinnedSlotClosure(source, snapshot);
                    return snapshot;
                } catch (RuntimeException | Error failure) {
                    Closeables.closeAfterFailure(failure, snapshot);
                    throw failure;
                }
            }
        }

        private static void validatePinnedRoot(
                String selectedRoot,
                ExperimentManagementStateSource stateSource) {
            if (stateSource instanceof FileExperimentManagementStateSource fileStateSource) {
                fileStateSource.provenance().ifPresent(provenance -> {
                    if (!provenance.requestedRootSlot().equals(selectedRoot)) {
                        throw new IllegalArgumentException(
                                "EMS state was captured for root slot " + provenance.requestedRootSlot()
                                        + " but prediction requested root slot " + selectedRoot);
                    }
                });
            }
        }

        private static void validatePinnedSlotClosure(
                ExperimentManagementStateSource stateSource,
                ServingSnapshot snapshot) {
            if (stateSource instanceof FileExperimentManagementStateSource fileStateSource
                    && !fileStateSource.slotNames().equals(snapshot.assignments().keySet())) {
                throw new IllegalArgumentException(
                        "EMS state slots must equal the slots reachable from the requested root; captured="
                                + fileStateSource.slotNames() + ", reachable=" + snapshot.assignments().keySet());
            }
        }
    }

}
