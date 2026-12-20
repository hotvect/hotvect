package com.hotvect.onlineutils.nativelibraries.onnx;

import ai.onnxruntime.OnnxJavaType;
import ai.onnxruntime.OnnxTensor;
import ai.onnxruntime.OrtEnvironment;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;

import java.lang.reflect.Array;
import java.nio.Buffer;
import java.nio.ByteBuffer;
import java.nio.ByteOrder;
import java.nio.FloatBuffer;
import java.nio.IntBuffer;
import java.nio.LongBuffer;
import java.util.Collections;
import java.util.List;
import java.util.Objects;
import java.util.stream.IntStream;
import java.util.stream.Stream;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static com.hotvect.onlineutils.nativelibraries.onnx.HotvectOnnxModelSpec.DType;
import static com.hotvect.onlineutils.nativelibraries.onnx.HotvectOnnxModelSpec.TensorSpec;

class OnnxInputBufferTest {
    static Stream<Arguments> dtypesAndRanks() {
        return Stream.of(DType.values()).flatMap(dtype ->
                IntStream.rangeClosed(0, 3).mapToObj(rank -> Arguments.of(dtype, rank)));
    }

    @ParameterizedTest
    @MethodSource("dtypesAndRanks")
    void matchesArrayTensorsInRowMajorOrderAndReusesNativeStorage(DType dtype, int rank) throws Exception {
        OnnxInputBuffer buffer = new OnnxInputBuffer(new TensorSpec("feature", dtype, Collections.nCopies(rank, 2)), 3);
        Object first = row(dtype, rank, 1);
        Object second = row(dtype, rank, 20);
        buffer.beginBatch(2);
        buffer.putRow(0, first);
        buffer.putRow(1, second);
        Buffer originalBacking;
        OrtEnvironment environment = OrtEnvironment.getEnvironment();
        try (OnnxTensor actual = buffer.createTensor(environment);
             OnnxTensor expected = OnnxTensor.createTensor(environment, batch(dtype, rank, first, second))) {
            assertThat(Objects.deepEquals(actual.getValue(), expected.getValue())).isTrue();
            assertThat(actual.getInfo().getShape()).isEqualTo(expected.getInfo().getShape());
            assertThat(actual.getInfo().type).isEqualTo(expected.getInfo().type);
            assertThat(actual.ownsBuffer()).isFalse();
            originalBacking = actual.getBufferRef().orElseThrow();
            assertThat(originalBacking.isDirect()).isTrue();
            assertThat(order(originalBacking)).isEqualTo(ByteOrder.nativeOrder());
            if (dtype == DType.BOOL) {
                assertThat(actual.getInfo().type).isEqualTo(OnnxJavaType.BOOL);
            }
        }

        Object remainder = row(dtype, rank, 100);
        buffer.beginBatch(1);
        buffer.putRow(0, remainder);
        try (OnnxTensor actual = buffer.createTensor(environment);
             OnnxTensor expected = OnnxTensor.createTensor(environment, batch(dtype, rank, remainder))) {
            assertThat(actual.getInfo().getShape()[0]).isEqualTo(1);
            assertThat(Objects.deepEquals(actual.getValue(), expected.getValue())).isTrue();
            Buffer reusedBacking = actual.getBufferRef().orElseThrow();
            assertThat(reusedBacking.remaining()).isEqualTo(1 << rank);
            // The view from the closed first tensor observes the next batch's writes.
            assertThat(firstElement(originalBacking)).isEqualTo(firstElement(reusedBacking));
        }
    }

    @Test
    void preservesScalarNumberConversionsButNeverNarrowsLongArrays() throws Exception {
        OnnxInputBuffer scalar = new OnnxInputBuffer(new TensorSpec("scalar", DType.INT32, List.of()), 1);
        scalar.beginBatch(1);
        scalar.putRow(0, 4_294_967_297L);
        try (OnnxTensor tensor = scalar.createTensor(OrtEnvironment.getEnvironment())) {
            assertThat((int[]) tensor.getValue()).containsExactly(1);
        }
        OnnxInputBuffer vector = new OnnxInputBuffer(new TensorSpec("ids", DType.INT32, List.of(2)), 1);
        vector.beginBatch(1);
        assertThatThrownBy(() -> vector.putRow(0, new long[]{1, Long.MAX_VALUE}))
                .isInstanceOf(IllegalArgumentException.class)
                .hasMessageContaining("ids").hasMessageContaining("row 0")
                .hasMessageContaining("INT32").hasMessageContaining("int[]").hasMessageContaining("long[]");
    }

    @Test
    void rejectsMissingWrongTypeAndMalformedShapeWithRowAndInputContext() {
        OnnxInputBuffer buffer = new OnnxInputBuffer(new TensorSpec("embedding", DType.FLOAT32, List.of(2, 2)), 2);
        buffer.beginBatch(2);
        assertThatThrownBy(() -> buffer.putRow(0, null))
                .hasMessageContaining("embedding").hasMessageContaining("row 0")
                .hasMessageContaining("FLOAT32").hasMessageContaining("[2, 2]").hasMessageContaining("missing");
        assertThatThrownBy(() -> buffer.putRow(0, new double[2][2]))
                .hasMessageContaining("float[][]").hasMessageContaining("double[][]");
        assertThatThrownBy(() -> buffer.putRow(0, new float[1][2]))
                .hasMessageContaining("dimension 0").hasMessageContaining("expected length 2, got 1");
        assertThatThrownBy(() -> buffer.putRow(0, new float[][]{{1, 2}, {3}}))
                .hasMessageContaining("row 0[1]").hasMessageContaining("dimension 1")
                .hasMessageContaining("expected length 2, got 1");
        buffer.beginBatch(2);
        assertThatThrownBy(() -> buffer.putRow(0, new float[][]{{1, 2}, null}))
                .hasMessageContaining("row 0[1]").hasMessageContaining("null array at dimension 1");
    }

    @Test
    void resetsPartiallyWrittenRowsBeforeTheNextBatch() throws Exception {
        OnnxInputBuffer buffer = new OnnxInputBuffer(new TensorSpec("feature", DType.INT64, List.of(2, 2)), 2);
        buffer.beginBatch(2);
        assertThatThrownBy(() -> buffer.putRow(0, new long[][]{{9, 8}, {7}}))
                .isInstanceOf(IllegalArgumentException.class);
        assertThatThrownBy(() -> buffer.createTensor(OrtEnvironment.getEnvironment()))
                .hasMessageContaining("filled 0 rows for batch size 2");
        buffer.beginBatch(1);
        long[][] value = {{Long.MAX_VALUE, Long.MIN_VALUE}, {4_294_967_297L, -4_294_967_297L}};
        buffer.putRow(0, value);
        try (OnnxTensor tensor = buffer.createTensor(OrtEnvironment.getEnvironment())) {
            assertThat(Objects.deepEquals(tensor.getValue(), new long[][][]{value})).isTrue();
        }
    }

    @Test
    void rejectsMalformedInnermostRankThreeDimensionsAndInvalidScalars() {
        OnnxInputBuffer cube = new OnnxInputBuffer(new TensorSpec("cube", DType.BOOL, List.of(1, 1, 2)), 1);
        cube.beginBatch(1);
        assertThatThrownBy(() -> cube.putRow(0, new boolean[][][]{{{true, false, true}}}))
                .hasMessageContaining("cube").hasMessageContaining("row 0[0][0]")
                .hasMessageContaining("dimension 2").hasMessageContaining("expected length 2, got 3");
        OnnxInputBuffer scalar = new OnnxInputBuffer(new TensorSpec("enabled", DType.BOOL, List.of()), 1);
        scalar.beginBatch(1);
        assertThatThrownBy(() -> scalar.putRow(0, 1))
                .hasMessageContaining("enabled").hasMessageContaining("expected Boolean").hasMessageContaining("Integer");
    }

    @Test
    void diagnosticPathsIgnoreStaleIndicesFromPreviousRowsAndBatches() {
        OnnxInputBuffer buffer = new OnnxInputBuffer(new TensorSpec("cube", DType.INT32, List.of(2, 2, 2)), 2);
        buffer.beginBatch(2);
        buffer.putRow(0, new int[2][2][2]);
        assertThatThrownBy(() -> buffer.putRow(1, null))
                .hasMessageContaining("row 1 expected").hasMessageContaining("missing value");
        buffer.beginBatch(1);
        assertThatThrownBy(() -> buffer.putRow(0, new int[][][]{null, new int[2][2]}))
                .hasMessageContaining("row 0[0] expected").hasMessageContaining("null array at dimension 1");
        buffer.beginBatch(1);
        assertThatThrownBy(() -> buffer.putRow(0, new int[][][]{{{1, 2}, {3}}, {{4, 5}, {6, 7}}}))
                .hasMessageContaining("row 0[0][1] expected").hasMessageContaining("dimension 2");
    }

    @Test
    void rejectsInvalidBatchSizesDimensionsRanksAndByteCapacityBeforeAllocating() {
        TensorSpec scalar = new TensorSpec("scalar", DType.FLOAT32, List.of());
        assertThatThrownBy(() -> new OnnxInputBuffer(scalar, 0)).hasMessageContaining("maxBatchSize");
        assertThatThrownBy(() -> new OnnxInputBuffer(scalar, Integer.MAX_VALUE)).hasMessageContaining("byte capacity");
        assertThatThrownBy(() -> new OnnxInputBuffer(new TensorSpec("zero", DType.INT32, List.of(0)), 1))
                .hasMessageContaining("zero").hasMessageContaining("positive fixed dimensions");
        assertThatThrownBy(() -> new OnnxInputBuffer(new TensorSpec("negative", DType.INT32, List.of(-1)), 1))
                .hasMessageContaining("positive fixed dimensions");
        assertThatThrownBy(() -> new OnnxInputBuffer(new TensorSpec("rank", DType.BOOL, List.of(1, 1, 1, 1)), 1))
                .hasMessageContaining("ranks 0-3");
        assertThatThrownBy(() -> new OnnxInputBuffer(new TensorSpec("huge", DType.INT64,
                List.of(Integer.MAX_VALUE, Integer.MAX_VALUE, Integer.MAX_VALUE)), Integer.MAX_VALUE))
                .hasMessageContaining("huge").hasMessageContaining("byte capacity");
        OnnxInputBuffer buffer = new OnnxInputBuffer(scalar, 2);
        assertThatThrownBy(() -> buffer.beginBatch(0)).hasMessageContaining("between 1 and 2");
        assertThatThrownBy(() -> buffer.beginBatch(3)).hasMessageContaining("between 1 and 2");
    }

    private static Object row(DType dtype, int rank, int seed) {
        if (rank == 0) {
            return scalar(dtype, seed);
        }
        Object array = Array.newInstance(primitive(dtype), Collections.nCopies(rank, 2).stream().mapToInt(i -> i).toArray());
        fill(array, dtype, rank, new int[]{seed});
        return array;
    }

    private static void fill(Object array, DType dtype, int rank, int[] next) {
        for (int i = 0; i < Array.getLength(array); i++) {
            if (rank == 1) {
                Array.set(array, i, scalar(dtype, next[0]++));
            } else {
                fill(Array.get(array, i), dtype, rank - 1, next);
            }
        }
    }

    private static Object batch(DType dtype, int rank, Object... rows) {
        Class<?> component = rank == 0 ? primitive(dtype) : rows[0].getClass();
        Object batch = Array.newInstance(component, rows.length);
        for (int i = 0; i < rows.length; i++) {
            Array.set(batch, i, rows[i]);
        }
        return batch;
    }

    private static Object scalar(DType dtype, int value) {
        return switch (dtype) {
            case FLOAT32 -> value + 0.25f;
            case INT32 -> value;
            case INT64 -> (long) Integer.MAX_VALUE + value;
            case BOOL -> value % 2 != 0;
        };
    }

    private static Class<?> primitive(DType dtype) {
        return switch (dtype) {
            case FLOAT32 -> float.class;
            case INT32 -> int.class;
            case INT64 -> long.class;
            case BOOL -> boolean.class;
        };
    }

    private static Object firstElement(Buffer buffer) {
        return switch (buffer) {
            case FloatBuffer floats -> floats.get(0);
            case IntBuffer ints -> ints.get(0);
            case LongBuffer longs -> longs.get(0);
            case ByteBuffer bytes -> bytes.get(0);
            default -> throw new AssertionError(buffer);
        };
    }

    private static ByteOrder order(Buffer buffer) {
        return switch (buffer) {
            case FloatBuffer floats -> floats.order();
            case IntBuffer ints -> ints.order();
            case LongBuffer longs -> longs.order();
            case ByteBuffer bytes -> bytes.order();
            default -> throw new AssertionError(buffer);
        };
    }
}
