package com.hotvect.offlineutils.commandline;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.AlgorithmInstance;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.execution.InputSemantic;
import com.hotvect.api.execution.WorkloadMode;
import com.hotvect.offlineutils.hotdeploy.AlgorithmOfflineSupporterFactory;
import com.hotvect.onlineutils.hotdeploy.AlgorithmGraph;
import com.hotvect.onlineutils.hotdeploy.AlgorithmInstanceFactory;
import com.hotvect.onlineutils.serving.EmsPredictionRuntime;
import com.hotvect.onlineutils.experimentmanagement.httpclient.EmsHistoryDocument;
import com.hotvect.onlineutils.serving.FixedCompositionRuntime;
import com.hotvect.onlineutils.serving.FixedFeatureExtractionRuntime;
import com.hotvect.onlineutils.util.Closeables;
import io.micrometer.core.instrument.MeterRegistry;
import java.net.URLClassLoader;
import java.util.List;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;

/** Owns the artifacts or prepared runtime needed by one offline task. */
public final class OfflineTaskContext implements AutoCloseable {
    private final MeterRegistry meterRegistry;
    private final Options options;
    private final TaskSource source;
    private final Map<String, Object> sourceMetadata;
    private final AutoCloseable[] owners;

    sealed interface TaskSource permits ArtifactContext, EncodingRuntime, PredictionRuntime, EmsRuntime {
        AlgorithmDefinition representativeDefinition();
    }

    record ArtifactContext(ClassLoader classLoader,
            AlgorithmDefinition representativeDefinition) implements TaskSource { }

    /** Prepared features and children for encoding and audit; the root model need not be trained yet. */
    record EncodingRuntime(ClassLoader classLoader, Object dependency,
            AlgorithmDefinition representativeDefinition) implements TaskSource { }

    record PredictionRuntime(ClassLoader classLoader, AlgorithmInstance<?> instance) implements TaskSource {
        @Override
        public AlgorithmDefinition representativeDefinition() { return instance.algorithmDefinition(); }
    }

    record EmsRuntime(
            List<EmsPredictionRuntime> runtimes,
            AlgorithmDefinition representativeDefinition,
            List<String> stateSources,
            String rootSlot,
            String assignmentKeyJsonPointer,
            boolean replayServingSelection,
            String debugDataJsonPointer,
            List<EmsHistoryDocument.Period> periods,
            String requestTimeJsonPointer,
            boolean candidateRoot) implements TaskSource {
        EmsRuntime {
            runtimes = List.copyOf(Objects.requireNonNull(runtimes, "runtimes must not be null"));
            stateSources = List.copyOf(Objects.requireNonNull(stateSources, "stateSources must not be null"));
            if (runtimes.isEmpty() || runtimes.size() != stateSources.size()) {
                throw new IllegalArgumentException("EMS runtimes require one source per prepared state");
            }
            Objects.requireNonNull(representativeDefinition, "representativeDefinition must not be null");
            Objects.requireNonNull(rootSlot, "rootSlot must not be null");
        }

        EmsPredictionRuntime runtime() {
            return runtimes.getFirst();
        }

        String stateSource() {
            return stateSources.getFirst();
        }
    }

    public OfflineTaskContext(
            URLClassLoader classLoader,
            MeterRegistry meterRegistry,
            Options options,
            AlgorithmDefinition algorithmDefinition) {
        this(meterRegistry, options, new ArtifactContext(classLoader, algorithmDefinition),
                directMetadata(options, algorithmDefinition), classLoader);
    }

    static OfflineTaskContext forDirect(
            String taskName,
            URLClassLoader classLoader,
            MeterRegistry meterRegistry,
            Options options,
            AlgorithmDefinition definition,
            AutoCloseable parentClassLoaderOwner) {
        var direct = (OfflineAlgorithmSource.Direct) options.algorithmSource;
        Map<String, Object> metadata = directMetadata(options, definition);
        return switch (taskName) {
            case "encode", "audit" -> {
                var factory = new AlgorithmOfflineSupporterFactory(classLoader);
                try {
                    Object features = factory.prepareFeatureExtraction(
                            definition, direct.parameters(), AlgorithmDependencies.empty());
                    yield new OfflineTaskContext(meterRegistry, options,
                            new EncodingRuntime(classLoader, features, definition), metadata,
                            factory, classLoader, parentClassLoaderOwner);
                } catch (RuntimeException | Error failure) {
                    Closeables.closeAfterFailure(failure, factory);
                    throw failure;
                }
            }
            case "predict", "generate-outcome", "performance-test" -> {
                WorkloadMode mode = !"performance-test".equals(taskName) ? WorkloadMode.BATCH
                        : PerformanceTestTask.resolveWorkloadMode(options.performanceTestWorkloadMode);
                var factory = new AlgorithmInstanceFactory(classLoader, new AlgorithmInstanceFactory.Options(
                        InputSemantic.OFFLINE, false, "predict".equals(taskName) && options.logFeatures, Optional.empty()));
                AlgorithmGraph<?> graph = null;
                try {
                    graph = factory.loadGraph(definition, direct.parameters(), AlgorithmDependencies.empty(),
                            ExecutionContext.of(mode, InputSemantic.OFFLINE));
                    yield new OfflineTaskContext(meterRegistry, options,
                            new PredictionRuntime(graph.rootArtifactClassLoader(), graph.root()), metadata,
                            graph, factory, classLoader, parentClassLoaderOwner);
                } catch (RuntimeException | Error failure) {
                    Closeables.closeAfterFailure(failure, graph, factory);
                    throw failure;
                }
            }
            case "apply-reward", "generate-state", "generate-snapshot", "generate-patch" -> new OfflineTaskContext(meterRegistry, options,
                    new ArtifactContext(classLoader, definition), metadata, classLoader, parentClassLoaderOwner);
            default -> throw new IllegalArgumentException("Unknown offline task: " + taskName);
        };
    }

    static OfflineTaskContext forEmsPrediction(
            MeterRegistry meterRegistry,
            Options options,
            AlgorithmDefinition representativeDefinition,
            List<EmsPredictionRuntime> runtimes,
            AutoCloseable runtimeOwner,
            AutoCloseable parentClassLoaderOwner,
            List<String> emsStateSources,
            String rootSlot,
            String assignmentKeyJsonPointer,
            boolean replayServingSelection,
            String debugDataJsonPointer,
            List<EmsHistoryDocument.Period> periods,
            String requestTimeJsonPointer,
            boolean candidateRoot) {
        return new OfflineTaskContext(meterRegistry, options,
                new EmsRuntime(runtimes, representativeDefinition, emsStateSources, rootSlot,
                        assignmentKeyJsonPointer, replayServingSelection, debugDataJsonPointer, periods, requestTimeJsonPointer, candidateRoot),
                Map.of(), runtimeOwner, parentClassLoaderOwner);
    }

    static OfflineTaskContext forFixedPrediction(
            MeterRegistry meterRegistry,
            Options options,
            FixedCompositionRuntime runtime,
            AutoCloseable parentClassLoaderOwner) {
        var context = runtime.context();
        return new OfflineTaskContext(meterRegistry, options,
                new PredictionRuntime(context.rootArtifactClassLoader(), context.algorithmInstance()),
                Map.of("composition_source", runtime.compositionSource().toUri().toString(),
                        "composition", runtime.canonicalComposition(), "algorithm_runtime_id", runtime.runtimeId()),
                runtime, parentClassLoaderOwner);
    }

    static OfflineTaskContext forFixedArtifact(MeterRegistry registry, Options options,
            FixedCompositionRuntime.RootArtifact root, AutoCloseable parent) {
        return new OfflineTaskContext(registry, options, new ArtifactContext(root.classLoader(), root.definition()),
                Map.of("algorithm_id", root.definition().algorithmId().value()), root, parent);
    }

    static OfflineTaskContext forFixedEncoding(MeterRegistry registry, Options options,
            FixedFeatureExtractionRuntime runtime, AutoCloseable parentClassLoaderOwner) {
        return new OfflineTaskContext(registry, options,
                new EncodingRuntime(runtime.rootArtifactClassLoader(), runtime.dependency(), runtime.rootDefinition()),
                Map.of("composition_source", runtime.compositionSource().toUri().toString(),
                        "composition", runtime.canonicalComposition()),
                runtime, parentClassLoaderOwner);
    }

    private OfflineTaskContext(MeterRegistry registry, Options options, TaskSource source,
            Map<String, Object> sourceMetadata, AutoCloseable... owners) {
        this.meterRegistry = Objects.requireNonNull(registry, "meterRegistry must not be null");
        this.options = Objects.requireNonNull(options, "options must not be null");
        this.source = source;
        this.sourceMetadata = sourceMetadata;
        this.owners = owners;
    }

    private static Map<String, Object> directMetadata(Options options, AlgorithmDefinition definition) {
        var direct = (OfflineAlgorithmSource.Direct) options.algorithmSource;
        Map<String, Object> metadata = new LinkedHashMap<>();
        metadata.put("algorithm_jar", direct.algorithmJar());
        metadata.put("algorithm_name", definition.algorithmId().algorithmName());
        metadata.put("algorithm_version", definition.algorithmId().algorithmVersion());
        metadata.put("algorithm_definition", definition.toString());
        if (direct.parameters() != null) metadata.put("parameters", direct.parameters());
        return metadata;
    }

    TaskSource source() { return source; }

    EncodingRuntime encodingRuntime() {
        if (source instanceof EncodingRuntime encoding) return encoding;
        throw new IllegalStateException("Task requires an encoding runtime");
    }

    Map<String, Object> sourceMetadata() { return sourceMetadata; }

    void addSourceMetadata(Map<String, Object> metadata, String executionContext) {
        metadata.putAll(sourceMetadata);
        if (sourceMetadata.containsKey("composition")) {
            metadata.put("composition_execution_context", executionContext);
        }
    }

    public URLClassLoader classLoader() {
        return (URLClassLoader) ((ArtifactContext) source).classLoader();
    }

    public MeterRegistry meterRegistry() {
        return meterRegistry;
    }

    public Options options() {
        return options;
    }

    public AlgorithmDefinition algorithmDefinition() {
        return source.representativeDefinition();
    }

    @Override
    public void close() {
        Closeables.closeAll("Could not close offline task context", owners);
    }
}
