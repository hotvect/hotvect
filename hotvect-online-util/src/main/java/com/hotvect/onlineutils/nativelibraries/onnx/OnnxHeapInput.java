package com.hotvect.onlineutils.nativelibraries.onnx;

import ai.onnxruntime.OnnxTensor;
import ai.onnxruntime.OrtEnvironment;
import ai.onnxruntime.OrtException;

import java.lang.reflect.Array;

/** A single batch's primitive heap array. ORT owns any native allocation/copy made from this array. */
final class OnnxHeapInput implements OnnxInput {
    private final HotvectOnnxModelSpec.TensorSpec spec;
    private final Object data;
    private final Class<?> rowType;
    private final int batchSize;
    private int rowsWritten;

    OnnxHeapInput(HotvectOnnxModelSpec.TensorSpec spec, int batchSize) {
        validateCapacity(spec, batchSize);
        this.spec = spec;
        this.batchSize = batchSize;
        Class<?> primitive = switch (spec.dtype()) {
            case FLOAT32 -> float.class;
            case INT32 -> int.class;
            case INT64 -> long.class;
            case BOOL -> boolean.class;
        };
        int[] shape = new int[spec.shape().size() + 1];
        shape[0] = batchSize;
        for (int i = 0; i < spec.shape().size(); i++) {
            shape[i + 1] = spec.shape().get(i);
        }
        data = Array.newInstance(primitive, shape);
        rowType = data.getClass().getComponentType();
    }

    static void validateCapacity(HotvectOnnxModelSpec.TensorSpec spec, int batchSize) {
        if (batchSize <= 0 || spec.shape().size() > 3) {
            throw new IllegalArgumentException("ONNX input '" + spec.name()
                    + "' requires positive batch size and per-candidate ranks 0-3");
        }
        long bytes = switch (spec.dtype()) {
            case FLOAT32, INT32 -> 4L;
            case INT64 -> 8L;
            case BOOL -> 1L;
        };
        try {
            bytes = Math.multiplyExact(bytes, batchSize);
            for (Integer dimension : spec.shape()) {
                if (dimension == null || dimension <= 0) {
                    throw new IllegalArgumentException("ONNX input '" + spec.name()
                            + "' requires positive fixed dimensions, got shape " + spec.shape());
                }
                bytes = Math.multiplyExact(bytes, dimension);
            }
            if (bytes > Integer.MAX_VALUE) {
                throw new ArithmeticException("capacity exceeds " + Integer.MAX_VALUE);
            }
        } catch (ArithmeticException e) {
            throw new IllegalArgumentException("ONNX input '" + spec.name() + "' dtype " + spec.dtype()
                    + " shape " + spec.shape() + " with maxBatchSize " + batchSize
                    + " exceeds supported tensor byte capacity " + Integer.MAX_VALUE, e);
        }
    }

    @Override
    public void putRow(int row, Object value) {
        if (row != rowsWritten || row >= batchSize) {
            throw invalid(row, "expected next row " + rowsWritten + " within batch " + batchSize);
        }
        if (value == null) {
            throw invalid(row, "missing value");
        }
        if (spec.shape().isEmpty()) {
            if (spec.dtype() == HotvectOnnxModelSpec.DType.BOOL) {
                if (!(value instanceof Boolean bool)) {
                    throw invalid(row, "expected Boolean, got " + value.getClass().getTypeName());
                }
                ((boolean[]) data)[row] = bool;
            } else {
                if (!(value instanceof Number number)) {
                    throw invalid(row, "expected Number, got " + value.getClass().getTypeName());
                }
                // Scalars retain Number conversion compatibility; arrays require the exact primitive dtype.
                switch (spec.dtype()) {
                    case FLOAT32 -> ((float[]) data)[row] = number.floatValue();
                    case INT32 -> ((int[]) data)[row] = number.intValue();
                    case INT64 -> ((long[]) data)[row] = number.longValue();
                    case BOOL -> throw new AssertionError("Handled above");
                }
            }
        } else {
            if (!rowType.isInstance(value)) {
                throw invalid(row, "expected " + rowType.getTypeName() + ", got " + value.getClass().getTypeName());
            }
            copyArray(row, value, Array.get(data, row), 0, "");
        }
        rowsWritten++;
    }

    private void copyArray(int row, Object source, Object target, int dimension, String path) {
        if (source == null) {
            throw invalid(row, path + ": null array at dimension " + dimension);
        }
        int length = Array.getLength(source);
        int expected = spec.shape().get(dimension);
        if (length != expected) {
            throw invalid(row, path + ": dimension " + dimension + " expected length " + expected + ", got " + length);
        }
        if (dimension + 1 == spec.shape().size()) {
            System.arraycopy(source, 0, target, 0, length);
        } else {
            for (int i = 0; i < length; i++) {
                copyArray(row, Array.get(source, i), Array.get(target, i), dimension + 1, path + "[" + i + "]");
            }
        }
    }

    @Override
    public OnnxTensor createTensor(OrtEnvironment environment) {
        if (rowsWritten != batchSize) {
            throw new IllegalStateException("ONNX input '" + spec.name() + "' filled " + rowsWritten
                    + " rows for batch size " + batchSize);
        }
        try {
            return OnnxTensor.createTensor(environment, data);
        } catch (OrtException e) {
            throw new IllegalArgumentException("Failed to create ONNX input '" + spec.name()
                    + "' dtype " + spec.dtype() + " shape " + spec.shape(), e);
        }
    }

    private IllegalArgumentException invalid(int row, String detail) {
        return new IllegalArgumentException("ONNX input '" + spec.name() + "' row " + row
                + " expected dtype " + spec.dtype() + " shape " + spec.shape() + ": " + detail);
    }
}
