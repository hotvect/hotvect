package com.hotvect.onlineutils.serving;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.execution.InputSemantic;
import com.hotvect.onlineutils.experimentmanagement.algodownload.AlgorithmDownloadClient;
import com.hotvect.onlineutils.util.Closeables;
import java.nio.file.Path;

/** A fixed offline composition whose root model is not instantiated. */
public final class FixedFeatureExtractionRuntime implements AutoCloseable {
    private final FixedAlgorithmComposition composition;
    private final AlgorithmRepository repository;
    private final AlgorithmDownloadClient downloads;
    private final AlgorithmRepository.ComposedFeatures prepared;
    private boolean closed;

    private FixedFeatureExtractionRuntime(
            FixedAlgorithmComposition composition,
            AlgorithmRepository repository,
            AlgorithmDownloadClient downloads,
            AlgorithmRepository.ComposedFeatures prepared) {
        this.composition = composition;
        this.repository = repository;
        this.downloads = downloads;
        this.prepared = prepared;
    }

    public static Builder builder() { return new Builder(); }

    public static final class Builder {
        private Path compositionPath;
        private OfflineRoot root;
        private final OfflineCompositionLoader.Options options = new OfflineCompositionLoader.Options()
                .executionContext(ExecutionContext.batch(InputSemantic.OFFLINE));

        public Builder composition(Path compositionPath) {
            this.compositionPath = java.util.Objects.requireNonNull(compositionPath);
            return this;
        }

        public Builder root(OfflineRoot root) {
            this.root = java.util.Objects.requireNonNull(root);
            return this;
        }

        public Builder downloadClient(AlgorithmDownloadClient downloads) {
            options.downloadClient(downloads);
            return this;
        }

        public Builder algorithmParentClassLoader(ClassLoader parentClassLoader) {
            options.algorithmParentClassLoader(parentClassLoader);
            return this;
        }

        public FixedFeatureExtractionRuntime build() throws Exception {
            java.util.Objects.requireNonNull(compositionPath, "composition must be configured");
            return OfflineCompositionLoader.load(options, (repository, client, resolveContext) -> {
                var composition = FixedAlgorithmComposition.read(compositionPath);
                if (root != null) {
                    composition = composition.withRoot(root);
                }
                try (var preparer = new FixedCompositionPreparer(composition, repository)) {
                    preparer.inspect(root != null);
                    var features = preparer.prepareFeatures(ExecutionContext.batch(InputSemantic.OFFLINE));
                    return new FixedFeatureExtractionRuntime(preparer.composition(), repository, client, features);
                }
            });
        }
    }

    public AlgorithmDefinition rootDefinition() { return prepared.definition(); }
    public ClassLoader rootArtifactClassLoader() { return prepared.features().rootArtifactClassLoader(); }
    public Object dependency() { return prepared.features().dependency(); }
    public Path compositionSource() { return composition.source(); }
    public JsonNode canonicalComposition() { return composition.canonicalDefinition(); }

    @Override
    public void close() {
        if (closed) {
            return;
        }
        closed = true;
        Closeables.closeAll("Could not close fixed feature-extraction runtime", prepared, repository, downloads);
    }
}
