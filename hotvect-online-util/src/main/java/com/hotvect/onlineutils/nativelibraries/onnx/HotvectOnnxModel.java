package com.hotvect.onlineutils.nativelibraries.onnx;

import ai.onnxruntime.*;
import com.hotvect.api.data.Namespace;
import com.hotvect.api.data.ranking.TransformedAction;
import com.google.common.util.concurrent.ThreadFactoryBuilder;
import it.unimi.dsi.fastutil.doubles.DoubleArrayList;
import it.unimi.dsi.fastutil.doubles.DoubleList;
import io.opentelemetry.instrumentation.annotations.SpanAttribute;
import io.opentelemetry.instrumentation.annotations.WithSpan;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;

import java.io.IOException;
import java.io.InputStream;
import java.lang.ref.Cleaner;
import java.lang.ref.Reference;
import java.nio.file.FileVisitResult;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.SimpleFileVisitor;
import java.nio.file.StandardCopyOption;
import java.nio.file.attribute.BasicFileAttributes;
import java.util.Map;
import java.util.Objects;
import java.util.Set;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.concurrent.Callable;

import static com.google.common.base.Preconditions.checkArgument;
import static com.hotvect.onlineutils.nativelibraries.onnx.OnnxInferenceSettings.InputTensorStorage;

public class HotvectOnnxModel implements AutoCloseable {
    private static final Logger log = LoggerFactory.getLogger(HotvectOnnxModel.class);
    private static final Cleaner CLEANER = Cleaner.create(new ThreadFactoryBuilder().setNameFormat("onnx-model-cleaner-%s").build());

    private final Cleaner.Cleanable cleanable;
    private final OrtEnvironment ortEnvironment;
    private final OrtSession ortSession;
    private final HotvectOnnxModelSpec modelSpec;
    private final OnnxDirectInputPool directInputPool;
    private volatile boolean isClosed;

    private static Runnable getCleanResourceAction(
            final OrtSession ortSession, final OnnxDirectInputPool directInputPool, final Path modelDirectory
    ) {
        return () -> {
            try {
                try {
                    ortSession.close();
                } finally {
                    try {
                        if (directInputPool != null) {
                            directInputPool.close();
                        }
                    } finally {
                        deleteDirectory(modelDirectory);
                    }
                }
                log.info("Closed ONNX session, direct input pool, and materialized model files");
            } catch (OrtException | IOException e) {
                throw new RuntimeException("Failed to close ONNX model", e);
            }
        };
    }

    private HotvectOnnxModel(
            MaterializedModel materializedModel,
            OrtEnvironment ortEnvironment,
            OrtSession.SessionOptions sessionOptions,
            HotvectOnnxModelSpec modelSpec
    ) {
        this.modelSpec = Objects.requireNonNull(modelSpec, "modelSpec");
        var settings = modelSpec.inferenceSettings();
        if (settings.inputTensorStorage() == InputTensorStorage.DIRECT) {
            this.directInputPool = new OnnxDirectInputPool(modelSpec);
        } else {
            this.directInputPool = null;
        }

        try {
            this.ortEnvironment = ortEnvironment;
            this.ortSession = withAlgorithmClassLoader(() -> ortEnvironment.createSession(
                    materializedModel.modelPath().toString(), sessionOptions));
        } catch (Exception e) {
            try {
                deleteDirectory(materializedModel.directory());
            } catch (IOException cleanupFailure) {
                e.addSuppressed(cleanupFailure);
            }
            throw new RuntimeException("Failed to load ONNX model", e);
        }
        this.cleanable = CLEANER.register(this,
                getCleanResourceAction(ortSession, directInputPool, materializedModel.directory()));
    }

    /**
     * Materializes the ONNX parameter streams for the native runtime and owns their temporary directory.
     * ONNX Runtime creates sessions from filesystem paths rather than Java input streams, so this boundary
     * is deliberately kept in the model instead of a separate state algorithm.
     */
    public static HotvectOnnxModel fromParameters(
            Map<String, InputStream> parameters, OrtEnvironment ortEnvironment, HotvectOnnxModelSpec modelSpec
    ) {
        try (OrtSession.SessionOptions sessionOptions = new OrtSession.SessionOptions()) {
            sessionOptions.setOptimizationLevel(OrtSession.SessionOptions.OptLevel.ALL_OPT);
            return fromParameters(parameters, ortEnvironment, sessionOptions, modelSpec);
        } catch (OrtException e) {
            throw new RuntimeException("Failed to configure ONNX session options", e);
        }
    }

    public static HotvectOnnxModel fromParameters(
            Map<String, InputStream> parameters,
            OrtEnvironment ortEnvironment,
            OrtSession.SessionOptions sessionOptions,
            HotvectOnnxModelSpec modelSpec
    ) {
        Objects.requireNonNull(parameters, "parameters");
        Objects.requireNonNull(ortEnvironment, "ortEnvironment");
        Objects.requireNonNull(sessionOptions, "sessionOptions");
        Objects.requireNonNull(modelSpec, "modelSpec");
        var settings = modelSpec.inferenceSettings();
        // Reject unsupported inputs before copying any parameter streams to disk.
        if (settings.inputTensorStorage() == InputTensorStorage.DIRECT) {
            modelSpec.inputs().values().forEach(spec -> OnnxInputBuffer.checkedByteCapacity(spec, modelSpec.maxBatchSize()));
        } else {
            modelSpec.inputs().values().forEach(spec -> OnnxHeapInput.validateCapacity(spec, modelSpec.maxBatchSize()));
        }
        try {
            sessionOptions.setExecutionMode(settings.executionMode());
            sessionOptions.setIntraOpNumThreads(settings.intraOpNumThreads());
            sessionOptions.setInterOpNumThreads(settings.interOpNumThreads());
        } catch (OrtException e) {
            throw new RuntimeException("Failed to configure ONNX session options", e);
        }
        HotvectOnnxModel model = new HotvectOnnxModel(materializeModel(parameters), ortEnvironment, sessionOptions, modelSpec);
        log.info("Initialized ONNX model: caller-thread {} inference (legacy thread_count={} ignored), batch size={}, native intra_op_num_threads={}, "
                        + "inter_op_num_threads={}, execution_mode={}, direct_input_buffer_count={}",
                settings.inputTensorStorage().name().toLowerCase(), modelSpec.threadCount(), modelSpec.maxBatchSize(),
                settings.intraOpNumThreads(), settings.interOpNumThreads(), settings.executionMode(),
                settings.directInputBufferCount());
        return model;
    }

    private static MaterializedModel materializeModel(Map<String, InputStream> parameters) {
        Path directory = null;
        try {
            directory = Files.createTempDirectory("hotvect-onnx-model-");
            for (Map.Entry<String, InputStream> entry : parameters.entrySet()) {
                Path target = directory.resolve(entry.getKey()).normalize();
                if (!target.startsWith(directory)) {
                    throw new IllegalArgumentException("Illegal ONNX parameter path: " + entry.getKey());
                }
                Files.createDirectories(target.getParent());
                try (InputStream input = entry.getValue()) {
                    Files.copy(input, target, StandardCopyOption.REPLACE_EXISTING);
                }
            }
            List<Path> models;
            List<Path> weights;
            try (var files = Files.walk(directory)) {
                models = files.filter(Files::isRegularFile)
                        .filter(path -> path.getFileName().toString().endsWith(".onnx"))
                        .toList();
            }
            try (var files = Files.walk(directory)) {
                weights = files.filter(Files::isRegularFile)
                        .filter(path -> path.getFileName().toString().endsWith(".onnx.data"))
                        .toList();
            }
            if (models.size() != 1 || weights.size() != 1) {
                throw new IllegalArgumentException("Expected exactly one matching ONNX model/weights parameter pair, found models: "
                        + models + ", weights: " + weights);
            }
            Path model = models.getFirst();
            Path weightsPath = weights.getFirst();
            if (!weightsPath.equals(model.resolveSibling(model.getFileName() + ".data"))) {
                throw new IllegalArgumentException("ONNX model and weights parameter basenames must match: "
                        + model.getFileName() + " and " + weightsPath.getFileName());
            }
            return new MaterializedModel(model, directory);
        } catch (IOException | RuntimeException e) {
            try {
                deleteDirectory(directory);
            } catch (IOException cleanupFailure) {
                e.addSuppressed(cleanupFailure);
            }
            throw e instanceof RuntimeException runtimeException ? runtimeException
                    : new RuntimeException("Failed to materialize ONNX model parameters", e);
        }
    }

    private static void deleteDirectory(Path directory) throws IOException {
        if (directory == null || Files.notExists(directory)) return;
        Files.walkFileTree(directory, new SimpleFileVisitor<>() {
            @Override public FileVisitResult visitFile(Path file, BasicFileAttributes attributes) throws IOException {
                Files.delete(file);
                return FileVisitResult.CONTINUE;
            }
            @Override public FileVisitResult postVisitDirectory(Path path, IOException failure) throws IOException {
                if (failure != null) throw failure;
                Files.delete(path);
                return FileVisitResult.CONTINUE;
            }
        });
    }

    private record MaterializedModel(Path modelPath, Path directory) { }

    public OnnxTensor createTensor(Object data) {
        try {
            Objects.requireNonNull(data, "data");
            return OnnxTensor.createTensor(ortEnvironment, data);
        } catch (OrtException e) {
            throw new RuntimeException("Failed to create ONNX tensor", e);
        } finally {
            Reference.reachabilityFence(this);
        }
    }

    /**
     * Runs caller-owned tensors without taking ownership. The caller must keep their backing
     * storage unchanged until this call returns and close both the tensors and the returned result.
     * Execution may overlap other callers. The caller must prevent model close until result consumption.
     */
    public OrtSession.Result predict(Map<String, ? extends OnnxTensorLike> inputs) {
        return run(inputs);
    }

    /** The caller must prevent session close until the returned result has been consumed. */
    @WithSpan("ort_run")
    final OrtSession.Result run(Map<String, ? extends OnnxTensorLike> inputs) {
        Objects.requireNonNull(inputs, "inputs");
        try {
            return ortSession.run(inputs);
        } catch (OrtException e) {
            throw new RuntimeException("Failed to run ONNX inference", e);
        } finally {
            Reference.reachabilityFence(this);
        }
    }

    /** Predicts one batch synchronously on the caller. The caller must prevent close until it stops. */
    public <ACTION> Map<String, DoubleList> predict(List<TransformedAction<ACTION>> transformed, Set<? extends Namespace> usedFeatures) {
        try {
            return predictBatch(transformed, usedFeatures);
        } finally {
            Reference.reachabilityFence(this);
        }
    }

    /**
     * Compatibility list API runs sequentially on the caller. No work remains on return or failure.
     * The streaming scorer instead calls predict for each lazily transformed batch in parallel.
     */
    public <ACTION> List<Map<String, DoubleList>> predictBatches(
            List<List<TransformedAction<ACTION>>> batches, Set<? extends Namespace> usedFeatures) {
        try {
            Objects.requireNonNull(batches, "batches");
            Objects.requireNonNull(usedFeatures, "usedFeatures");
            return batches.stream().map(batch -> predictBatch(batch, usedFeatures)).toList();
        } finally {
            Reference.reachabilityFence(this);
        }
    }

    @WithSpan("onnx_model_predict")
    final <ACTION> Map<String, DoubleList> predictBatch(
            List<TransformedAction<ACTION>> transformed,
            Set<? extends Namespace> usedFeatures
    ) {
        Objects.requireNonNull(transformed, "transformed");
        Objects.requireNonNull(usedFeatures, "usedFeatures");
        checkArgument(transformed.size() <= modelSpec.maxBatchSize(),
                "ONNX batch size %s exceeds configured maxBatchSize %s", transformed.size(), modelSpec.maxBatchSize());
        if (transformed.isEmpty()) {
            Map<String, DoubleList> empty = new LinkedHashMap<>(modelSpec.outputs().size());
            modelSpec.outputs().keySet().forEach(name -> empty.put(name, new DoubleArrayList(0)));
            return empty;
        }
        Map<String, Namespace> inputFeaturesByName = matchInputFeatures(usedFeatures);
        boolean directStorage = modelSpec.inferenceSettings().inputTensorStorage() == InputTensorStorage.DIRECT;
        try (OnnxDirectInputPool.Lease directLease = directStorage ? acquireDirectInputBundle() : null) {
            Map<String, ? extends OnnxInput> inputStorage;
            String storageType;
            if (directLease == null) {
                if (directStorage) {
                    directInputPoolFallback();
                }
                inputStorage = allocateHeapInputs(transformed.size());
                storageType = "heap";
            } else {
                directLease.beginBatch(transformed.size());
                inputStorage = directLease.inputs();
                storageType = "direct";
            }

            fillInputs(inputStorage, transformed, inputFeaturesByName, storageType);
            CreatedInputs createdInputs = createOnnxTensors(inputStorage, storageType);
            try (OrtSession.Result result = run(createdInputs.inputs())) {
                return extractPredictions(result, transformed.size());
            } finally {
                OnnxValue.close(createdInputs.tensors());
            }
        }
    }

    @WithSpan("acquire_direct_input_bundle")
    private OnnxDirectInputPool.Lease acquireDirectInputBundle() {
        return directInputPool.tryAcquire();
    }

    @WithSpan("direct_input_pool_fallback")
    private void directInputPoolFallback() {
        // The span's presence indicates that this batch used heap input after pool exhaustion.
    }

    @WithSpan("allocate_heap_inputs")
    private Map<String, OnnxHeapInput> allocateHeapInputs(@SpanAttribute("batch_size") int batchSize) {
        Map<String, OnnxHeapInput> inputs = new LinkedHashMap<>(modelSpec.inputs().size());
        for (HotvectOnnxModelSpec.TensorSpec spec : modelSpec.inputs().values()) {
            inputs.put(spec.name(), new OnnxHeapInput(spec, batchSize));
        }
        return inputs;
    }

    @WithSpan("create_onnx_tensors")
    private CreatedInputs createOnnxTensors(
            Map<String, ? extends OnnxInput> inputStorage,
            @SpanAttribute("input_storage") String inputStorageType
    ) {
        List<OnnxTensor> tensors = new ArrayList<>(inputStorage.size());
        Map<String, OnnxTensorLike> inputs = new LinkedHashMap<>();
        try {
            for (Map.Entry<String, ? extends OnnxInput> entry : inputStorage.entrySet()) {
                OnnxTensor tensor = entry.getValue().createTensor(ortEnvironment);
                tensors.add(tensor);
                inputs.put(entry.getKey(), tensor);
            }
            return new CreatedInputs(tensors, inputs);
        } catch (RuntimeException | Error failure) {
            OnnxValue.close(tensors);
            throw failure;
        }
    }

    private record CreatedInputs(List<OnnxTensor> tensors, Map<String, OnnxTensorLike> inputs) {
    }

    @WithSpan("fill_inputs")
    private <ACTION> void fillInputs(
            Map<String, ? extends OnnxInput> inputs,
            List<TransformedAction<ACTION>> transformed,
            Map<String, Namespace> inputFeaturesByName,
            @SpanAttribute("input_storage") String inputStorageType
    ) {
        for (int rowIdx = 0; rowIdx < transformed.size(); rowIdx++) {
            for (HotvectOnnxModelSpec.TensorSpec inputSpec : modelSpec.inputs().values()) {
                var action = transformed.get(rowIdx);
                if (action == null || action.transformed() == null) {
                    throw new IllegalArgumentException("ONNX input '" + inputSpec.name() + "' row " + rowIdx
                            + " expected dtype " + inputSpec.dtype() + " shape " + inputSpec.shape()
                            + ": missing transformed action");
                }
                inputs.get(inputSpec.name()).putRow(
                        rowIdx, action.transformed().get(inputFeaturesByName.get(inputSpec.name()))
                );
            }
        }
    }

    @WithSpan("match_input_features")
    private Map<String, Namespace> matchInputFeatures(Set<? extends Namespace> usedFeatures) {
        Map<String, Namespace> ret = new LinkedHashMap<>(modelSpec.inputs().size());
        for (HotvectOnnxModelSpec.TensorSpec inputSpec : modelSpec.inputs().values()) {
            Namespace match = null;
            for (Namespace feature : usedFeatures) {
                if (inputSpec.name().equals(feature.getName()) || inputSpec.name().equals(feature.toString())) {
                    match = feature;
                    break;
                }
            }
            if (match == null) {
                throw new IllegalArgumentException("Missing feature namespace for ONNX input '" + inputSpec.name()
                        + "' expected dtype " + inputSpec.dtype() + " shape " + inputSpec.shape());
            }
            ret.put(inputSpec.name(), match);
        }
        return ret;
    }

    @WithSpan("extract_outputs")
    private Map<String, DoubleList> extractPredictions(
            OrtSession.Result result,
            @SpanAttribute("batch_size") int expectedSize
    ) {
        if (result == null || result.size() == 0) throw new IllegalStateException("ONNX model returned no outputs");
        Map<String, DoubleList> predictionsByOutput = new LinkedHashMap<>(modelSpec.outputs().size());
        for (Map.Entry<String, HotvectOnnxModelSpec.TensorSpec> output : modelSpec.outputs().entrySet()) {
            HotvectOnnxModelSpec.TensorSpec outputSpec = output.getValue();
            OnnxValue value = result.get(outputSpec.name()).orElseThrow(
                    () -> new IllegalStateException("ONNX model did not return configured output: " + outputSpec.name()));
            if (!(value instanceof OnnxTensor tensor)) {
                throw new IllegalStateException("ONNX model output is not a tensor: " + value.getType());
            }
            try {
                Object raw = tensor.getValue();
                DoubleList predictions = switch (outputSpec.dtype()) {
                    case FLOAT32 -> switch (raw) {
                        case float[] vector -> toPredictions(vector);
                        // Handle the case where the output is a 2D float array (matrix) with shape [N, 1]
                        case float[][] matrix -> {
                            float[] vector = new float[matrix.length];
                            for (int i = 0; i < matrix.length; i++) {
                                if (matrix[i].length != 1)
                                    throw new IllegalStateException("ONNX model returned unexpected output shape");
                                vector[i] = matrix[i][0];
                            }
                            yield toPredictions(vector);
                        }
                        default -> unsupportedOutput(raw, "float32");
                    };
                    case INT32 -> unsupportedOutput(raw, "int32");
                    case INT64 -> unsupportedOutput(raw, "int64");
                    case BOOL -> unsupportedOutput(raw, "bool");
                };
                checkArgument(predictions.size() == expectedSize, "ONNX model returned %s predictions for %s inputs", predictions.size(), expectedSize);
                predictionsByOutput.put(output.getKey(), predictions);
            } catch (OrtException e) {
                throw new RuntimeException("Failed to extract ONNX output tensor", e);
            }
        }
        return predictionsByOutput;
    }

    private DoubleList unsupportedOutput(Object raw, String dtype) {
        throw new IllegalStateException("Unsupported ONNX " + dtype + " output tensor type: " + raw.getClass().getName());
    }

    private DoubleList toPredictions(float[] vector) {
        DoubleList predictions = new DoubleArrayList(vector.length);
        for (float value : vector) predictions.add(value);
        return predictions;
    }

    public Set<String> getInputNames() {
        return ortSession.getInputNames();
    }

    public Set<String> getOutputNames() {
        return ortSession.getOutputNames();
    }

    public OrtEnvironment getOrtEnvironment() {
        return ortEnvironment;
    }

    /**
     * Returns the borrowed session handle. Keep the model reachable throughout its use,
     * prevent overlap with model close, and do not close the handle.
     */
    public OrtSession getOrtSession() {
        return ortSession;
    }

    public boolean isClosed() {
        return isClosed;
    }

    /** The host must first quiesce all work; this method neither tracks nor drains active calls. */
    @Override
    public void close() throws Exception {
        isClosed = true;
        try {
            cleanable.clean();
        } finally {
            Reference.reachabilityFence(this);
        }
    }

    private static <T> T withAlgorithmClassLoader(Callable<T> callable) {
        Thread thread = Thread.currentThread();
        ClassLoader originalClassLoader = thread.getContextClassLoader();
        thread.setContextClassLoader(HotvectOnnxModel.class.getClassLoader());
        try {
            return callable.call();
        } catch (RuntimeException e) {
            throw e;
        } catch (Exception e) {
            throw new RuntimeException(e);
        } finally {
            thread.setContextClassLoader(originalClassLoader);
        }
    }
}
