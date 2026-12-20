package com.hotvect.onlineutils.nativelibraries.onnx;

import ai.onnxruntime.OnnxJavaType;
import ai.onnxruntime.OnnxTensor;
import ai.onnxruntime.OrtEnvironment;
import ai.onnxruntime.OrtException;

import java.lang.reflect.Array;
import java.nio.Buffer;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.FloatBuffer;
import java.nio.IntBuffer;
import java.nio.LongBuffer;
import java.util.Arrays;

/**
 * Legacy direct-input utility retained for parity tests; HotvectOnnxModel does not use it.
 * A caller must exclusively own filling, inference and closing tensors that borrow the buffer.
 */
final class OnnxInputBuffer implements OnnxInput {
    private final HotvectOnnxModelSpec.TensorSpec spec;
    private final int maxBatchSize;
    private final int elementsPerRow;
    private final Buffer data;
    private final Class<?> rowType;
    private final int[] indices;
    private int batchSize;
    private int rowsWritten;

    OnnxInputBuffer(HotvectOnnxModelSpec.TensorSpec spec, int maxBatchSize) {
        int capacity = checkedByteCapacity(spec, maxBatchSize);
        this.spec = spec;
        this.maxBatchSize = maxBatchSize;
        this.elementsPerRow = capacity / bytesPerElement(spec.dtype()) / maxBatchSize;
        ByteBuffer bytes = ByteBuffer.allocateDirect(capacity).order(ByteOrder.nativeOrder());
        this.data = switch (spec.dtype()) {
            case FLOAT32 -> bytes.asFloatBuffer();
            case INT32 -> bytes.asIntBuffer();
            case INT64 -> bytes.asLongBuffer();
            case BOOL -> bytes;
        };
        Class<?> primitive = switch (spec.dtype()) {
            case FLOAT32 -> float.class;
            case INT32 -> int.class;
            case INT64 -> long.class;
            case BOOL -> boolean.class;
        };
        this.rowType = spec.shape().isEmpty() ? null
                : Array.newInstance(primitive, new int[spec.shape().size()]).getClass();
        this.indices = new int[spec.shape().size()];
    }

    static int checkedByteCapacity(HotvectOnnxModelSpec.TensorSpec spec, int maxBatchSize) {
        if (maxBatchSize <= 0) {
            throw new IllegalArgumentException("ONNX maxBatchSize must be positive: " + maxBatchSize);
        }
        if (spec.shape().size() > 3) {
            throw new IllegalArgumentException("ONNX input '" + spec.name()
                    + "' supports per-candidate ranks 0-3, got shape " + spec.shape());
        }
        long capacity = (long) maxBatchSize * bytesPerElement(spec.dtype());
        for (Integer dimension : spec.shape()) {
            if (dimension == null || dimension <= 0) {
                throw new IllegalArgumentException("ONNX input '" + spec.name()
                        + "' requires positive fixed dimensions, got shape " + spec.shape());
            }
            try {
                capacity = Math.multiplyExact(capacity, dimension);
            } catch (ArithmeticException e) {
                throw capacityException(spec, maxBatchSize, e);
            }
        }
        if (capacity > Integer.MAX_VALUE) {
            throw capacityException(spec, maxBatchSize, null);
        }
        return (int) capacity;
    }

    private static IllegalArgumentException capacityException(
            HotvectOnnxModelSpec.TensorSpec spec, int maxBatchSize, ArithmeticException cause) {
        return new IllegalArgumentException("ONNX input '" + spec.name() + "' dtype " + spec.dtype()
                + " shape " + spec.shape() + " with maxBatchSize " + maxBatchSize
                + " exceeds direct buffer byte capacity " + Integer.MAX_VALUE, cause);
    }

    private static int bytesPerElement(HotvectOnnxModelSpec.DType dtype) {
        return switch (dtype) {
            case FLOAT32 -> Float.BYTES;
            case INT32 -> Integer.BYTES;
            case INT64 -> Long.BYTES;
            case BOOL -> 1;
        };
    }

    void beginBatch(int batchSize) {
        if (batchSize <= 0 || batchSize > maxBatchSize) {
            throw new IllegalArgumentException("ONNX input '" + spec.name()
                    + "' batch size must be between 1 and " + maxBatchSize + ", got " + batchSize);
        }
        this.batchSize = batchSize;
        this.rowsWritten = 0;
        data.clear();
        data.limit(batchSize * elementsPerRow);
    }

    @Override
    public void putRow(int row, Object value) {
        if (row != rowsWritten || row >= batchSize) {
            throw new IllegalArgumentException("ONNX input '" + spec.name()
                    + "' expected next row " + rowsWritten + " within batch " + batchSize + ", got " + row);
        }
        if (value == null) {
            throw invalid(row, 0, "missing value");
        }
        if (spec.shape().isEmpty()) {
            putScalar(row, value);
        } else {
            if (!rowType.isInstance(value)) {
                throw invalid(row, 0, "expected " + rowType.getTypeName() + ", got " + value.getClass().getTypeName());
            }
            putArray(row, value, 0);
        }
        rowsWritten++;
    }

    private void putScalar(int row, Object value) {
        if (spec.dtype() == HotvectOnnxModelSpec.DType.BOOL) {
            if (!(value instanceof Boolean bool)) {
                throw invalid(row, 0, "expected Boolean, got " + value.getClass().getTypeName());
            }
            ((ByteBuffer) data).put((byte) (bool ? 1 : 0));
        } else {
            if (!(value instanceof Number number)) {
                throw invalid(row, 0, "expected Number, got " + value.getClass().getTypeName());
            }
            // Scalar inputs historically accept Number conversions; arrays require the exact primitive dtype.
            switch (spec.dtype()) {
                case FLOAT32 -> ((FloatBuffer) data).put(number.floatValue());
                case INT32 -> ((IntBuffer) data).put(number.intValue());
                case INT64 -> ((LongBuffer) data).put(number.longValue());
                case BOOL -> throw new AssertionError("Handled above");
            }
        }
    }

    private void putArray(int row, Object value, int dimension) {
        if (value == null) {
            throw invalid(row, dimension, "null array at dimension " + dimension);
        }
        int length = Array.getLength(value);
        int expected = spec.shape().get(dimension);
        if (length != expected) {
            throw invalid(row, dimension, "dimension " + dimension + " expected length " + expected + ", got " + length);
        }
        if (dimension + 1 < spec.shape().size()) {
            Object[] nested = (Object[]) value;
            for (int index = 0; index < nested.length; index++) {
                indices[dimension] = index;
                putArray(row, nested[index], dimension + 1);
            }
        } else {
            switch (spec.dtype()) {
                case FLOAT32 -> ((FloatBuffer) data).put((float[]) value);
                case INT32 -> ((IntBuffer) data).put((int[]) value);
                case INT64 -> ((LongBuffer) data).put((long[]) value);
                case BOOL -> {
                    for (boolean bool : (boolean[]) value) {
                        ((ByteBuffer) data).put((byte) (bool ? 1 : 0));
                    }
                }
            }
        }
    }

    @Override
    public OnnxTensor createTensor(OrtEnvironment environment) {
        if (batchSize == 0 || rowsWritten != batchSize) {
            throw new IllegalStateException("ONNX input '" + spec.name() + "' filled " + rowsWritten
                    + " rows for batch size " + batchSize);
        }
        long[] shape = new long[spec.shape().size() + 1];
        shape[0] = batchSize;
        for (int i = 0; i < spec.shape().size(); i++) {
            shape[i + 1] = spec.shape().get(i);
        }
        data.flip();
        try {
            return switch (spec.dtype()) {
                case FLOAT32 -> OnnxTensor.createTensor(environment, (FloatBuffer) data, shape);
                case INT32 -> OnnxTensor.createTensor(environment, (IntBuffer) data, shape);
                case INT64 -> OnnxTensor.createTensor(environment, (LongBuffer) data, shape);
                case BOOL -> OnnxTensor.createTensor(environment, (ByteBuffer) data, shape, OnnxJavaType.BOOL);
            };
        } catch (OrtException e) {
            throw new IllegalArgumentException("Failed to create ONNX input '" + spec.name()
                    + "' dtype " + spec.dtype() + " shape " + Arrays.toString(shape), e);
        }
    }

    private IllegalArgumentException invalid(int row, int depth, String detail) {
        StringBuilder path = new StringBuilder();
        for (int dimension = 0; dimension < depth; dimension++) {
            path.append('[').append(indices[dimension]).append(']');
        }
        return new IllegalArgumentException("ONNX input '" + spec.name() + "' row " + row + path
                + " expected dtype " + spec.dtype() + " shape " + spec.shape() + ": " + detail);
    }
}
