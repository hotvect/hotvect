package com.hotvect.onlineutils.nativelibraries.onnx;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.onlineutils.nativelibraries.onnx.OnnxInferenceSettings;

import java.util.*;

import static com.google.common.base.Preconditions.checkArgument;

public final class HotvectOnnxModelSpec {
    private static final String SCORER_PARAMETER_NAME = "scorer";
    private static final String INPUTS_PARAMETER_NAME = "inputs";
    private static final String OUTPUTS_PARAMETER_NAME = "outputs";
    private static final String DTYPE_PARAMETER_NAME = "dtype";
    private static final String SHAPE_PARAMETER_NAME = "shape";

    private final Map<String, TensorSpec> inputs;
    private final Map<String, TensorSpec> outputs;
    private final OnnxInferenceSettings inferenceSettings;

    private HotvectOnnxModelSpec(
            Map<String, TensorSpec> inputs,
            Map<String, TensorSpec> outputs,
            OnnxInferenceSettings inferenceSettings
    ) {
        checkArgument(!inputs.isEmpty(), "ONNX model spec must define at least one input");
        checkArgument(!outputs.isEmpty(), "ONNX model spec must define at least one output");
        this.inputs = Collections.unmodifiableMap(new LinkedHashMap<>(inputs));
        this.outputs = Collections.unmodifiableMap(new LinkedHashMap<>(outputs));
        this.inferenceSettings = Objects.requireNonNull(inferenceSettings, "inferenceSettings");
    }

    public static HotvectOnnxModelSpec fromAlgorithmParameters(Optional<JsonNode> algorithmParameters) {
        Objects.requireNonNull(algorithmParameters, "algorithmParameters");
        JsonNode root = algorithmParameters.orElseThrow(
                () -> new IllegalArgumentException("ONNX model spec requires algorithm_parameters")
        );
        JsonNode scorer = root.has(SCORER_PARAMETER_NAME) ? root.get(SCORER_PARAMETER_NAME) : root;
        checkArgument(
                scorer != null && scorer.isObject(),
                "ONNX model spec requires algorithm_parameters.%s object",
                SCORER_PARAMETER_NAME
        );

        return new HotvectOnnxModelSpec(
                parseTensorSpecs(scorer.get(INPUTS_PARAMETER_NAME), INPUTS_PARAMETER_NAME),
                parseTensorSpecs(scorer.get(OUTPUTS_PARAMETER_NAME), OUTPUTS_PARAMETER_NAME),
                OnnxInferenceSettings.fromAlgorithmParameters(algorithmParameters)
        );
    }

    public Map<String, TensorSpec> inputs() {
        return inputs;
    }

    public Map<String, TensorSpec> outputs() {
        return outputs;
    }

    public TensorSpec primaryOutput() {
        return outputs.values().iterator().next();
    }

    /** The only runtime configuration used to construct this model. */
    public OnnxInferenceSettings inferenceSettings() {
        return inferenceSettings;
    }

    public int maxBatchSize() {
        return inferenceSettings.batchSize();
    }

    /** Legacy setting retained for compatibility; execution uses the caller thread. */
    public int threadCount() {
        return inferenceSettings.threadCount();
    }

    public HotvectOnnxModelSpec withInferenceSettings(OnnxInferenceSettings settings) {
        return new HotvectOnnxModelSpec(inputs, outputs, settings);
    }

    private static Map<String, TensorSpec> parseTensorSpecs(JsonNode node, String fieldName) {
        checkArgument(
                node != null && node.isObject(),
                "ONNX model spec requires algorithm_parameters.%s.%s object",
                SCORER_PARAMETER_NAME,
                fieldName
        );

        Map<String, TensorSpec> specs = new LinkedHashMap<>();
        Set<Map.Entry<String, JsonNode>> fields = node.properties();
        for (Map.Entry<String, JsonNode> field : fields) {
            specs.put(field.getKey(), parseTensorSpec(field.getKey(), field.getValue(), fieldName));
        }
        return specs;
    }

    private static TensorSpec parseTensorSpec(String name, JsonNode node, String parentFieldName) {
        checkArgument(
                node != null && node.isObject(),
                "ONNX model spec %s.%s must be an object",
                parentFieldName,
                name
        );

        JsonNode dtypeNode = node.get(DTYPE_PARAMETER_NAME);
        checkArgument(
                dtypeNode != null && dtypeNode.isTextual(),
                "ONNX model spec %s.%s.%s must be a string",
                parentFieldName,
                name,
                DTYPE_PARAMETER_NAME
        );

        JsonNode shapeNode = node.get(SHAPE_PARAMETER_NAME);
        checkArgument(
                shapeNode != null && shapeNode.isArray(),
                "ONNX model spec %s.%s.%s must be an array",
                parentFieldName,
                name,
                SHAPE_PARAMETER_NAME
        );

        List<Integer> shape = new ArrayList<>(shapeNode.size());
        for (JsonNode dimension : shapeNode) {
            checkArgument(
                    dimension != null && dimension.isIntegralNumber()
                            && dimension.canConvertToInt() && dimension.asInt() > 0,
                    "ONNX model spec %s.%s shape dimensions must be positive integers; dynamic dimensions are unsupported",
                    parentFieldName,
                    name
            );
            shape.add(dimension.asInt());
        }

        DType dtype = DType.fromJson(dtypeNode.asText());
        checkArgument(!OUTPUTS_PARAMETER_NAME.equals(parentFieldName) || dtype == DType.FLOAT32,
                "ONNX model spec outputs.%s only supports float32 output extraction, got %s", name, dtype);
        return new TensorSpec(name, dtype, shape);
    }

    public enum DType {
        FLOAT32,
        INT32,
        INT64,
        BOOL;

        private static DType fromJson(String value) {
            return switch (value.toLowerCase(Locale.ROOT)) {
                case "float32" -> FLOAT32;
                case "int32" -> INT32;
                case "int64" -> INT64;
                case "bool" -> BOOL;
                default -> throw new IllegalArgumentException("Unsupported ONNX dtype: " + value);
            };
        }
    }

    public record TensorSpec(String name, DType dtype, List<Integer> shape) {
        public TensorSpec {
            Objects.requireNonNull(name, "name");
            Objects.requireNonNull(dtype, "dtype");
            shape = List.copyOf(Objects.requireNonNull(shape, "shape"));
        }

    }
}
