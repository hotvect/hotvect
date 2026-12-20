package com.hotvect.onlineutils.nativelibraries.onnx;

import ai.onnxruntime.OrtEnvironment;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;

import java.lang.reflect.Array;
import java.util.*;
import java.util.stream.*;

import static org.assertj.core.api.Assertions.*;
import static com.hotvect.onlineutils.nativelibraries.onnx.HotvectOnnxModelSpec.*;

class OnnxHeapInputTest {
    static Stream<Arguments> dtypesAndRanks() {
        return Stream.of(DType.values()).flatMap(dtype ->
                IntStream.rangeClosed(0, 3).mapToObj(rank -> Arguments.of(dtype, rank)));
    }

    @ParameterizedTest
    @MethodSource("dtypesAndRanks")
    void heapArraysMatchDirectTensorValuesTypesAndShapesWithoutBorrowingBuffers(DType dtype, int rank) throws Exception {
        var spec = new TensorSpec("feature", dtype, Collections.nCopies(rank, 2));
        var direct = new OnnxInputBuffer(spec, 3);
        for (int batchSize : new int[]{3, 1, 2}) {
            var heap = new OnnxHeapInput(spec, batchSize);
            direct.beginBatch(batchSize);
            for (int i = 0; i < batchSize; i++) {
                Object row = row(dtype, rank, i * 20);
                heap.putRow(i, row);
                direct.putRow(i, row);
                if (rank != 0) {
                    fill(row, dtype, rank, new int[]{1000});
                }
            }
            try (var actual = heap.createTensor(OrtEnvironment.getEnvironment());
                 var expected = direct.createTensor(OrtEnvironment.getEnvironment())) {
                assertThat(Objects.deepEquals(actual.getValue(), expected.getValue())).isTrue();
                assertThat(actual.getInfo().getShape()).containsExactly(expected.getInfo().getShape());
                assertThat(actual.getInfo().type).isEqualTo(expected.getInfo().type);
                assertThat(actual.ownsBuffer()).isTrue();
                assertThat(expected.ownsBuffer()).isFalse();
            }
        }
    }

    @Test
    void scalarConversionsAndLongPrecisionArePreserved() throws Exception {
        var scalar = new OnnxHeapInput(new TensorSpec("scalar", DType.INT32, List.of()), 1);
        scalar.putRow(0, 4_294_967_297L);
        try (var tensor = scalar.createTensor(OrtEnvironment.getEnvironment())) {
            assertThat((int[]) tensor.getValue()).containsExactly(1);
        }
        var longs = new OnnxHeapInput(new TensorSpec("ids", DType.INT64, List.of(2)), 1);
        longs.putRow(0, new long[]{Long.MIN_VALUE, Long.MAX_VALUE});
        try (var tensor = longs.createTensor(OrtEnvironment.getEnvironment())) {
            assertThat(((long[][]) tensor.getValue())[0]).containsExactly(Long.MIN_VALUE, Long.MAX_VALUE);
        }
    }

    @Test
    void rejectsWrongDtypeNullRaggedAndOversizedDimensionsWithContext() throws Exception {
        var heap = new OnnxHeapInput(new TensorSpec("embedding", DType.FLOAT32, List.of(2, 2)), 1);
        assertThatThrownBy(() -> heap.putRow(0, null)).hasMessageContaining("embedding")
                .hasMessageContaining("row 0").hasMessageContaining("FLOAT32").hasMessageContaining("missing value");
        assertThatThrownBy(() -> heap.putRow(0, new double[2][2]))
                .hasMessageContaining("expected float[][]").hasMessageContaining("double[][]");
        assertThatThrownBy(() -> heap.putRow(0, new float[1][2]))
                .hasMessageContaining("dimension 0 expected length 2, got 1");
        assertThatThrownBy(() -> heap.putRow(0, new float[][]{{1, 2}, {3}}))
                .hasMessageContaining("[1]").hasMessageContaining("dimension 1 expected length 2, got 1");
        assertThatThrownBy(() -> heap.putRow(0, new float[][]{{1, 2}, null}))
                .hasMessageContaining("[1]").hasMessageContaining("null array at dimension 1");
        assertThatThrownBy(() -> heap.createTensor(OrtEnvironment.getEnvironment()))
                .hasMessageContaining("filled 0 rows for batch size 1");
        heap.putRow(0, new float[][]{{4, 5}, {6, 7}});
        try (var tensor = heap.createTensor(OrtEnvironment.getEnvironment())) {
            assertThat(Objects.deepEquals(tensor.getValue(), new float[][][]{{{4, 5}, {6, 7}}})).isTrue();
        }
        assertThatThrownBy(() -> heap.putRow(1, new float[2][2])).hasMessageContaining("within batch 1");
        var cube = new OnnxHeapInput(new TensorSpec("cube", DType.BOOL, List.of(1, 1, 2)), 1);
        assertThatThrownBy(() -> cube.putRow(0, new boolean[][][]{{{true, false, true}}}))
                .hasMessageContaining("[0][0]").hasMessageContaining("dimension 2 expected length 2, got 3");
        var bool = new OnnxHeapInput(new TensorSpec("enabled", DType.BOOL, List.of()), 1);
        assertThatThrownBy(() -> bool.putRow(0, 1)).hasMessageContaining("expected Boolean");
        var integer = new OnnxHeapInput(new TensorSpec("ids", DType.INT32, List.of(2)), 1);
        assertThatThrownBy(() -> integer.putRow(0, new long[]{1, 2})).hasMessageContaining("expected int[]");
        var number = new OnnxHeapInput(new TensorSpec("value", DType.FLOAT32, List.of()), 1);
        assertThatThrownBy(() -> number.putRow(0, true)).hasMessageContaining("expected Number");
    }

    @Test
    void validatesCapacityBeforeAllocating() {
        var scalar = new TensorSpec("scalar", DType.FLOAT32, List.of());
        assertThatThrownBy(() -> new OnnxHeapInput(scalar, 0)).hasMessageContaining("positive batch size");
        assertThatThrownBy(() -> new OnnxHeapInput(scalar, Integer.MAX_VALUE)).hasMessageContaining("byte capacity");
        for (List<Integer> shape : List.of(List.of(0), List.of(-1))) {
            assertThatThrownBy(() -> new OnnxHeapInput(new TensorSpec("invalid", DType.INT32, shape), 1))
                    .hasMessageContaining("positive fixed dimensions");
        }
        assertThatThrownBy(() -> new TensorSpec("null", DType.INT32, Arrays.asList((Integer) null)))
                .isInstanceOf(NullPointerException.class);
        assertThatThrownBy(() -> new OnnxHeapInput(new TensorSpec("rank", DType.BOOL, List.of(1, 1, 1, 1)), 1))
                .hasMessageContaining("ranks 0-3");
        assertThatThrownBy(() -> new OnnxHeapInput(new TensorSpec("huge", DType.INT64,
                List.of(Integer.MAX_VALUE, Integer.MAX_VALUE, Integer.MAX_VALUE)), Integer.MAX_VALUE))
                .hasMessageContaining("huge").hasMessageContaining("byte capacity");
    }

    private static Object row(DType dtype, int rank, int seed) {
        if (rank == 0) return scalar(dtype, seed);
        Class<?> primitive = switch (dtype) {
            case FLOAT32 -> float.class;
            case INT32 -> int.class;
            case INT64 -> long.class;
            case BOOL -> boolean.class;
        };
        Object array = Array.newInstance(primitive, Collections.nCopies(rank, 2).stream().mapToInt(i -> i).toArray());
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

    private static Object scalar(DType dtype, int value) {
        return switch (dtype) {
            case FLOAT32 -> value + 0.25f;
            case INT32 -> value;
            case INT64 -> (long) Integer.MAX_VALUE + value;
            case BOOL -> value % 2 != 0;
        };
    }
}
