package com.hotvect.onnx;

import com.hotvect.core.annotation.backend.GeneratedTransformerBackend;
import com.hotvect.core.annotation.backend.Resolution;

import java.util.Arrays;
import java.util.Locale;
import java.util.Set;

public final class OnnxBackend implements GeneratedTransformerBackend {
    private static final String FEATURE_TYPE_FQN = "com.hotvect.onnx.OnnxFeatureType";
    private static final Set<String> INT32_SCALAR_RETURNS = Set.of("int", "java.lang.Integer");
    private static final Set<String> INT64_SCALAR_RETURNS = Set.of("long", "java.lang.Long");
    private static final Set<String> BOOL_SCALAR_RETURNS = Set.of("bool", "boolean", "java.lang.Boolean");
    private static final Set<String> FLOAT32_SCALAR_RETURNS = Set.of("float", "double", "java.lang.Float", "java.lang.Double");

    @Override
    public Resolution resolve(String declaredType, String returnTypeName) {
        Parsed parsed;
        if (declaredType != null && !declaredType.isBlank()) {
            parsed = parse(declaredType.trim());
            if (parsed == null) {
                return Resolution.error("Invalid Onnx feature type '" + declaredType
                        + "'. Use one of: int32, int64, float32, int32[N], int64[N], float32[N], int32[N,M], int64[N,M], float32[N,M], int32[N,M,K], int64[N,M,K], float32[N,M,K].");
            }
        } else {
            parsed = infer(returnTypeName);
            if (parsed == null) {
                return Resolution.error("Unsupported Onnx output type for return type '" + returnTypeName
                        + "'. Declare transformer_parameters.features[].type (e.g. float32, int32, int64, float32[768], int32[77], int64[77]), "
                        + "or return int/Integer/long/Long/float/Float/double/Double.");
            }
        }

        if (!acceptsReturnType(parsed, returnTypeName)) {
            return Resolution.error("Onnx feature declares type '" + parsed.describe()
                    + "' but returns " + returnTypeName + ".");
        }
        return Resolution.of(expression(parsed));
    }

    private record Parsed(String dtype, int[] shape) {
        private String describe() {
            return shape.length == 0 ? dtype : dtype + "[" + String.join(", ", Arrays.stream(shape).mapToObj(String::valueOf).toArray(String[]::new)) + "]";
        }
    }

    private static Parsed parse(String raw) {
        String lower = raw.toLowerCase(Locale.ROOT);
        int bracket = lower.indexOf('[');
        if (bracket < 0) {
            return switch (lower) {
                case "int32" -> new Parsed("int32", new int[0]);
                case "int64" -> new Parsed("int64", new int[0]);
                case "float32" -> new Parsed("float32", new int[0]);
                case "bool" -> new Parsed("bool", new int[0]);
                default -> null;
            };
        }
        if (!lower.endsWith("]")) {
            return null;
        }
        String dtype = lower.substring(0, bracket);
        // String vectors are not supported.
        if (!dtype.equals("int32") && !dtype.equals("int64") && !dtype.equals("float32") && !dtype.equals("bool")) {
            return null;
        }
        String[] inner = lower.substring(bracket + 1, lower.length() - 1).trim().split(",");
        if (inner.length < 1 || inner.length > 3) {
            return null;
        }

        int[] shape = new int[inner.length];
        try {
            for (int i = 0; i < inner.length; i++) {
                shape[i] = Integer.parseInt(inner[i].trim());
            }
        } catch (NumberFormatException e) {
            return null;
        }
        for (int dim : shape) {
            if (dim <= 0) {
                return null;
            }
        }
        return new Parsed(dtype, shape);
    }

    private static Parsed infer(String returnTypeName) {
        if (INT32_SCALAR_RETURNS.contains(returnTypeName)) {
            return new Parsed("int32", new int[0]);
        }
        if (INT64_SCALAR_RETURNS.contains(returnTypeName)) {
            return new Parsed("int64", new int[0]);
        }
        if (FLOAT32_SCALAR_RETURNS.contains(returnTypeName)) {
            return new Parsed("float32", new int[0]);
        }
        if (BOOL_SCALAR_RETURNS.contains(returnTypeName)) {
            return new Parsed("bool", new int[0]);
        }
        return null;
    }

    private static boolean acceptsReturnType(Parsed parsed, String returnTypeName) {
        if (parsed.shape().length == 0) {
            return switch (parsed.dtype()) {
                case "int32" -> INT32_SCALAR_RETURNS.contains(returnTypeName);
                case "int64" -> INT64_SCALAR_RETURNS.contains(returnTypeName);
                case "float32" -> FLOAT32_SCALAR_RETURNS.contains(returnTypeName);
                case "bool" -> BOOL_SCALAR_RETURNS.contains(returnTypeName);
                default -> false;
            };
        }
        return javaReturnType(parsed).equals(returnTypeName);
    }

    private static String expression(Parsed parsed) {
        if (parsed.shape().length == 0) {
            return switch (parsed.dtype()) {
                case "int32" -> "new " + FEATURE_TYPE_FQN + ".IntScalar()";
                case "int64" -> "new " + FEATURE_TYPE_FQN + ".LongScalar()";
                case "float32" -> "new " + FEATURE_TYPE_FQN + ".FloatScalar()";
                case "bool" -> "new " + FEATURE_TYPE_FQN + ".BoolScalar()";
                default -> throw new IllegalStateException("Unsupported dtype: " + parsed.dtype());
            };
        }
        String args = Arrays.stream(parsed.shape()).mapToObj(String::valueOf).reduce((a, b) -> a + ", " + b).orElseThrow();
        return switch (parsed.dtype()) {
            case "int32" -> "new " + FEATURE_TYPE_FQN + ".Int" + parsed.shape().length + "dTensor(" + args + ")";
            case "int64" -> "new " + FEATURE_TYPE_FQN + ".Long" + parsed.shape().length + "dTensor(" + args + ")";
            case "float32" -> "new " + FEATURE_TYPE_FQN + ".Float" + parsed.shape().length + "dTensor(" + args + ")";
            case "bool" -> "new " + FEATURE_TYPE_FQN + ".Bool" + parsed.shape().length + "dTensor(" + args + ")";
            default -> throw new IllegalStateException("Unsupported sequence dtype: " + parsed.dtype());
        };
    }

    private static String javaReturnType(Parsed parsed) {
        String dtype = switch (parsed.dtype()) {
            case "int32" -> "int";
            case "float32" -> "float";
            case "bool" -> "boolean";
            case "int64" -> "long";
            default -> throw new IllegalStateException("Unsupported dtype: " + parsed.dtype());
        };
        return dtype + "[]".repeat(parsed.shape().length);
    }
}
