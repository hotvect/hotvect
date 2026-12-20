package com.hotvect.onlineutils.nativelibraries.onnx;

import ai.onnxruntime.OrtSession.SessionOptions.ExecutionMode;
import com.fasterxml.jackson.databind.JsonNode;

import java.util.Locale;
import java.util.Objects;
import java.util.Optional;

import static com.google.common.base.Preconditions.checkArgument;

/**
 * threadCount is a validated legacy setting, not a concurrency limit.
 * parallelFeatureTransform controls the entire lazy transform-and-predict stream (common pool/caller).
 */
public record OnnxInferenceSettings(
        int batchSize, int threadCount, boolean parallelFeatureTransform,
        int intraOpNumThreads, int interOpNumThreads, ExecutionMode executionMode,
        InputTensorStorage inputTensorStorage, int directInputBufferCount
) {
    public static final int DEFAULT_BATCH_SIZE = 60;
    public static final int DEFAULT_INTRA_OP_NUM_THREADS = 8;
    public static final int DEFAULT_INTER_OP_NUM_THREADS = 1;
    public static final ExecutionMode DEFAULT_EXECUTION_MODE = ExecutionMode.SEQUENTIAL;
    public static final int DEFAULT_DIRECT_INPUT_BUFFER_COUNT = Runtime.getRuntime().availableProcessors();
    private static final String DIRECT_INPUT_BUFFER_COUNT_ENV_VAR = "HOTVECT_ONNX_DIRECT_INPUT_BUFFER_COUNT";

    public enum InputTensorStorage {
        HEAP,
        DIRECT
    }

    public OnnxInferenceSettings(int batchSize, int threadCount) {
        this(batchSize, threadCount, true);
    }

    public OnnxInferenceSettings(
            int batchSize, int threadCount, boolean parallelFeatureTransform) {
        this(batchSize, threadCount, parallelFeatureTransform,
                DEFAULT_INTRA_OP_NUM_THREADS, DEFAULT_INTER_OP_NUM_THREADS, DEFAULT_EXECUTION_MODE,
                InputTensorStorage.HEAP, DEFAULT_DIRECT_INPUT_BUFFER_COUNT);
    }

    public OnnxInferenceSettings(
            int batchSize, int threadCount, boolean parallelFeatureTransform,
            int intraOpNumThreads, int interOpNumThreads, ExecutionMode executionMode) {
        this(batchSize, threadCount, parallelFeatureTransform,
                intraOpNumThreads, interOpNumThreads, executionMode,
                InputTensorStorage.HEAP, DEFAULT_DIRECT_INPUT_BUFFER_COUNT);
    }

    public OnnxInferenceSettings {
        checkArgument(batchSize > 0, "inference_batch_size must be positive");
        checkArgument(threadCount > 0, "thread_count must be positive");
        checkArgument(intraOpNumThreads > 0, "intra_op_num_threads must be positive");
        checkArgument(interOpNumThreads > 0, "inter_op_num_threads must be positive");
        checkArgument(executionMode != null, "execution_mode must be SEQUENTIAL or PARALLEL");
        checkArgument(inputTensorStorage != null, "input_tensor_storage must be heap or direct");
        checkArgument(directInputBufferCount > 0, "direct_input_buffer_count must be positive");
    }

    public static OnnxInferenceSettings fromAlgorithmParameters(Optional<JsonNode> parameters) {
        Objects.requireNonNull(parameters, "parameters");
        JsonNode root = parameters.orElseThrow(
                () -> new IllegalArgumentException("ONNX inference settings require algorithm_parameters"));
        JsonNode scorer = root.has("scorer") ? root.get("scorer") : root;
        checkArgument(scorer.isObject(), "ONNX scorer parameters must be an object");
        int batchSize = positiveInt(scorer, "inference_batch_size", DEFAULT_BATCH_SIZE);
        int threadCount = positiveInt(scorer, "thread_count", Runtime.getRuntime().availableProcessors());
        JsonNode parallel = scorer.get("parallel_feature_transform");
        checkArgument(parallel == null || parallel.isBoolean(), "parallel_feature_transform must be a boolean");
        return new OnnxInferenceSettings(batchSize, threadCount,
                parallel == null || parallel.booleanValue(),
                positiveInt(scorer, "intra_op_num_threads", DEFAULT_INTRA_OP_NUM_THREADS),
                positiveInt(scorer, "inter_op_num_threads", DEFAULT_INTER_OP_NUM_THREADS),
                executionMode(scorer), inputTensorStorage(scorer),
                directInputBufferCount(scorer));
    }

    private static int directInputBufferCount(JsonNode scorer) {
        String environmentValue = System.getenv(DIRECT_INPUT_BUFFER_COUNT_ENV_VAR);
        if (environmentValue == null || environmentValue.isBlank()) {
            return positiveInt(scorer, "direct_input_buffer_count", DEFAULT_DIRECT_INPUT_BUFFER_COUNT);
        }

        try {
            int value = Integer.parseInt(environmentValue.trim());
            checkArgument(value > 0, "%s must be a positive integer", DIRECT_INPUT_BUFFER_COUNT_ENV_VAR);
            return value;
        } catch (NumberFormatException e) {
            throw new IllegalArgumentException(
                    DIRECT_INPUT_BUFFER_COUNT_ENV_VAR + " must be a positive integer", e);
        }
    }

    private static ExecutionMode executionMode(JsonNode scorer) {
        JsonNode value = scorer.get("execution_mode");
        if (value == null) {
            return DEFAULT_EXECUTION_MODE;
        }
        checkArgument(value.isTextual()
                        && ("SEQUENTIAL".equals(value.textValue()) || "PARALLEL".equals(value.textValue())),
                "execution_mode must be exactly SEQUENTIAL or PARALLEL");
        return ExecutionMode.valueOf(value.textValue());
    }

    private static InputTensorStorage inputTensorStorage(JsonNode scorer) {
        JsonNode value = scorer.get("input_tensor_storage");
        if (value == null) {
            return InputTensorStorage.HEAP;
        }
        checkArgument(value.isTextual()
                        && ("heap".equals(value.textValue()) || "direct".equals(value.textValue())),
                "input_tensor_storage must be exactly heap or direct");
        return InputTensorStorage.valueOf(value.textValue().toUpperCase(Locale.ROOT));
    }

    private static int positiveInt(JsonNode scorer, String name, int defaultValue) {
        JsonNode value = scorer.get(name);
        if (value == null) {
            return defaultValue;
        }
        checkArgument(value.isIntegralNumber() && value.canConvertToInt() && value.intValue() > 0,
                "%s must be a positive integer", name);
        return value.intValue();
    }
}
