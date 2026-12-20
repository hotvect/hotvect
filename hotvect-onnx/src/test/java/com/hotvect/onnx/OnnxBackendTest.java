package com.hotvect.onnx;

import com.hotvect.core.annotation.backend.Resolution;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertTrue;

class OnnxBackendTest {
    private final OnnxBackend backend = new OnnxBackend();

    @Test
    void infersScalarTypesWithMigratedFeatureTypeName() {
        assertEquals("new com.hotvect.onnx.OnnxFeatureType.IntScalar()",
                backend.resolve(null, "int").initializerExpression());
        assertEquals("new com.hotvect.onnx.OnnxFeatureType.FloatScalar()",
                backend.resolve(null, "java.lang.Double").initializerExpression());
        assertEquals("new com.hotvect.onnx.OnnxFeatureType.BoolScalar()",
                backend.resolve(null, "boolean").initializerExpression());
    }

    @Test
    void resolvesDeclaredTensorType() {
        assertEquals("new com.hotvect.onnx.OnnxFeatureType.Float2dTensor(4, 8)",
                backend.resolve("float32[4,8]", "float[][]").initializerExpression());
    }

    @Test
    void rejectsMismatchedTensorReturnTypeAndInvalidDimensions() {
        Resolution mismatched = backend.resolve("int64[77]", "int[]");
        assertTrue(mismatched.isError());
        assertTrue(mismatched.error().contains("returns int[]"), mismatched.error());
        assertTrue(backend.resolve("float32[0]", "float[]").isError());
    }
}
