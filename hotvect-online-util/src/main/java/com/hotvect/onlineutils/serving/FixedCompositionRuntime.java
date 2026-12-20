package com.hotvect.onlineutils.serving;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.api.algodefinition.outcome.OutcomeGenerator;
import com.hotvect.api.data.OfflineRequest;
import com.hotvect.api.data.Response;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.topk.MultiThemedTopKResponse;
import com.hotvect.api.data.topk.TopKRequest;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.onlineutils.experimentmanagement.algodownload.AlgorithmDownloadClient;
import com.hotvect.onlineutils.util.Closeables;
import io.micrometer.core.instrument.MeterRegistry;
import java.nio.file.Path;
import java.util.List;
import java.util.Objects;
import java.util.function.Function;

/**
 * One immutable, fixed algorithm composition used for offline execution.
 * Finish all concurrent task work before closing this runtime; close must not race with use.
 */
public final class FixedCompositionRuntime implements AutoCloseable {
    private final FixedAlgorithmComposition composition;
    private final AlgorithmRepository repository;
    private final AlgorithmDownloadClient downloadClient;
    private final AlgorithmRepository.CachedAlgorithmGraph rootGraph;
    private final AlgorithmRuntimeContext context;
    private boolean closed;

    private FixedCompositionRuntime(
            FixedAlgorithmComposition composition,
            AlgorithmRepository repository,
            AlgorithmDownloadClient downloadClient,
            AlgorithmRepository.CachedAlgorithmGraph rootGraph) {
        this.composition = composition;
        this.repository = repository;
        this.downloadClient = downloadClient;
        this.rootGraph = rootGraph;
        this.context = new AlgorithmRuntimeContext(rootGraph);
    }

    public static Builder builder() {
        return new Builder();
    }

    public <SHARED, ACTION> Response<ACTION> invoke(RankingRequest<SHARED, ACTION> request) {
        return AlgorithmInvocation.invoke(context().algorithmInstance().algorithm(), request);
    }

    public <SHARED, ACTION> Response<ACTION> invoke(TopKRequest<SHARED> request) {
        return AlgorithmInvocation.invoke(context().algorithmInstance().algorithm(), request);
    }

    public <SHARED, ACTION> MultiThemedTopKResponse<ACTION> invokeMultiThemedTopK(TopKRequest<SHARED> request) {
        return AlgorithmInvocation.invokeMultiThemedTopK(context().algorithmInstance().algorithm(), request);
    }

    @SuppressWarnings("unchecked")
    public <REQ extends OfflineRequest, OUTCOME> OutcomeGenerator<REQ, OUTCOME> outcomeGenerator() {
        Object algorithm = context().algorithmInstance().algorithm();
        if (!(algorithm instanceof OutcomeGenerator<?, ?> generator)) {
            throw new IllegalStateException(
                    "Fixed composition root " + rootDefinition().algorithmId()
                            + " is not an OutcomeGenerator: " + algorithm.getClass().getName());
        }
        return (OutcomeGenerator<REQ, OUTCOME>) generator;
    }

    /** Returns the borrowed context, valid until this runtime closes. */
    public AlgorithmRuntimeContext context() {
        if (closed) {
            throw new IllegalStateException("Fixed composition runtime is closed");
        }
        return context;
    }

    public AlgorithmDefinition rootDefinition() {
        return context().algorithmInstance().algorithmDefinition();
    }

    public AlgorithmRuntimeId runtimeId() {
        return context().runtimeId();
    }

    public Path compositionSource() {
        return composition.source();
    }

    public JsonNode canonicalComposition() {
        return composition.canonicalDefinition();
    }

    /** Closes task-owned resources synchronously, after all task work has finished. */
    @Override
    public void close() {
        if (closed) {
            return;
        }
        closed = true;
        Closeables.closeAll(
                "Could not close fixed composition runtime",
                rootGraph,
                repository,
                downloadClient);
    }

    /** Owns the selected root code for readers that only need its declared schema. */
    public record RootArtifact(AlgorithmDefinition definition, ClassLoader classLoader, AutoCloseable owner)
            implements AutoCloseable {
        @Override public void close() throws Exception { owner.close(); }
    }

    public static final class Builder {
        private Path compositionPath;
        private OfflineRoot root;
        private final OfflineCompositionLoader.Options options = new OfflineCompositionLoader.Options();

        private Builder() {
        }

        public Builder composition(Path compositionPath) {
            this.compositionPath = Objects.requireNonNull(compositionPath, "compositionPath must not be null");
            return this;
        }

        /** Binds a newly trained root; the source supplies its reachable external dependencies. */
        public Builder root(OfflineRoot root) {
            this.root = Objects.requireNonNull(root, "root must not be null");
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

        public FixedCompositionRuntime build() throws Exception {
            return buildValidated(true);
        }

        /**
         * Builds a fixed composition runtime whose root is an {@link OutcomeGenerator} rather than a
         * serving algorithm, preserving full shared and replayable feature-state dependency loading.
         */
        public FixedCompositionRuntime buildOutcomeGenerator() throws Exception {
            return buildValidated(false);
        }

        public RootArtifact inspectRootArtifact() throws Exception {
            return OfflineCompositionLoader.load(options, (repository, client, resolveContext) -> {
                var composition = FixedAlgorithmComposition.read(compositionPath);
                if (root != null) composition = composition.withRoot(root);
                var inspection = repository.inspectEffectiveAlgorithm(composition.algorithm(composition.root()),
                        composition.rootDefinition());
                return new RootArtifact(inspection.definition(), inspection.artifactClassLoader(),
                        () -> Closeables.closeAll("Could not close root artifact", inspection, repository, client));
            });
        }

        private FixedCompositionRuntime buildValidated(boolean servingRoot) throws Exception {
            Path selectedCompositionPath = Objects.requireNonNull(compositionPath, "composition is required");
            return OfflineCompositionLoader.load(options, (repository, downloadClient, resolveExecutionContext) -> {
                FixedAlgorithmComposition composition = FixedAlgorithmComposition.read(selectedCompositionPath);
                if (root != null) {
                    composition = composition.withRoot(root);
                }
                try (FixedCompositionPreparer preparer = new FixedCompositionPreparer(composition, repository)) {
                    AlgorithmDefinition rootDefinition = preparer.inspect(root != null);
                    ExecutionContext executionContext = resolveExecutionContext.apply(List.of(rootDefinition));
                    AlgorithmRepository.CachedAlgorithmGraph rootGraph = preparer.prepareInspected(executionContext);
                    try {
                        if (servingRoot) {
                            OfflineServingRootValidator.validate(
                                    "Fixed composition root " + composition.root(), rootGraph.instance());
                        } else if (!(rootGraph.instance().algorithm() instanceof OutcomeGenerator<?, ?>)) {
                            throw new IllegalArgumentException(
                                    "Fixed composition root " + composition.root()
                                            + " must implement OutcomeGenerator, got: "
                                            + rootGraph.instance().algorithm().getClass().getName());
                        }
                        return new FixedCompositionRuntime(preparer.composition(), repository, downloadClient, rootGraph);
                    } catch (RuntimeException | Error failure) {
                        Closeables.closeAfterFailure(failure, rootGraph);
                        throw failure;
                    }
                }
            });
        }
    }
}
