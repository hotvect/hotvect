package com.hotvect.onlineutils.nativelibraries.onnx;

import com.fasterxml.jackson.databind.ObjectMapper;
import org.junit.jupiter.api.Test;

import java.util.Optional;

import static org.junit.jupiter.api.Assertions.*;
import static ai.onnxruntime.OrtSession.SessionOptions.ExecutionMode.PARALLEL;
import static ai.onnxruntime.OrtSession.SessionOptions.ExecutionMode.SEQUENTIAL;
import static com.hotvect.onlineutils.nativelibraries.onnx.OnnxInferenceSettings.InputTensorStorage.DIRECT;
import static com.hotvect.onlineutils.nativelibraries.onnx.OnnxInferenceSettings.InputTensorStorage.HEAP;

class OnnxInferenceSettingsTest {
    private final ObjectMapper mapper = new ObjectMapper();

    @Test
    void readsDefaultsAndExplicitSettings() throws Exception {
        assertTrue(settings("{}").parallelFeatureTransform());
        assertFalse(settings("{\"parallel_feature_transform\":false}").parallelFeatureTransform());
        assertEquals(new OnnxInferenceSettings(60, 36, true), settings("""
                {"scorer":{"inference_batch_size":60,"thread_count":36,
                 "parallel_feature_transform":true}}
                """));
        assertEquals(new OnnxInferenceSettings(60, Runtime.getRuntime().availableProcessors()), settings("{\"scorer\":{}}"));
        assertEquals(new OnnxInferenceSettings(32, 4),
                settings("{\"scorer\":{\"inference_batch_size\":32,\"thread_count\":4}}"));
        assertEquals(new OnnxInferenceSettings(16, 2),
                settings("{\"inference_batch_size\":16,\"thread_count\":2}"));
        assertEquals(new OnnxInferenceSettings(16, 3),
                settings("""
                        {"scorer":{"inference_batch_size":16,"thread_count":3}}
                        """));
        assertEquals(Runtime.getRuntime().availableProcessors(),
                settings("{}").threadCount());
    }

    @Test
    void readsNativeExecutionSettingsAndPreservesConvenienceDefaults() throws Exception {
        assertEquals(new OnnxInferenceSettings(60, 36, true, 8, 8, PARALLEL), settings("""
                {"scorer":{"inference_batch_size":60,"thread_count":36,
                 "parallel_feature_transform":true,"intra_op_num_threads":8,
                 "inter_op_num_threads":8,"execution_mode":"PARALLEL"}}
                """));
        assertEquals(new OnnxInferenceSettings(60, Runtime.getRuntime().availableProcessors(),
                true, 8, 2, SEQUENTIAL), settings("""
                {"intra_op_num_threads":8,"inter_op_num_threads":2,"execution_mode":"SEQUENTIAL"}
                """));
        for (var defaults : new OnnxInferenceSettings[]{
                settings("{}"), new OnnxInferenceSettings(60, 36),
                new OnnxInferenceSettings(60, 36, true)}) {
            assertEquals(8, defaults.intraOpNumThreads());
            assertEquals(1, defaults.interOpNumThreads());
            assertEquals(SEQUENTIAL, defaults.executionMode());
        }
    }

    @Test
    void readsOptInDirectInputStorageAndRejectsInvalidValues() throws Exception {
        OnnxInferenceSettings direct = settings("""
                {"scorer":{"input_tensor_storage":"direct","direct_input_buffer_count":7}}
                """);
        assertEquals(DIRECT, direct.inputTensorStorage());
        assertEquals(7, direct.directInputBufferCount());
        assertEquals(HEAP, settings("{}").inputTensorStorage());
        assertThrows(IllegalArgumentException.class,
                () -> settings("{\"input_tensor_storage\":\"DIRECT\"}"));
        assertThrows(IllegalArgumentException.class,
                () -> settings("{\"input_tensor_storage\":\"mapped\"}"));
        assertThrows(IllegalArgumentException.class,
                () -> settings("{\"direct_input_buffer_count\":0}"));
    }

    @Test
    void rejectsInvalidSettingsRatherThanCoercingThem() {
        for (String value : new String[]{"0", "1", "\"true\"", "null", "{}", "[]"}) {
            assertTrue(assertThrows(IllegalArgumentException.class,
                    () -> settings("{\"parallel_feature_transform\":" + value + "}"))
                    .getMessage().contains("parallel_feature_transform"));
        }
        for (String key : new String[]{"inference_batch_size", "thread_count",
                "intra_op_num_threads", "inter_op_num_threads"}) {
            for (String value : new String[]{"0", "-1", "1.5", "\"2\"", "null", "true", "2147483648"}) {
                IllegalArgumentException error = assertThrows(IllegalArgumentException.class,
                        () -> settings("{\"scorer\":{\"" + key + "\":" + value + "}}"));
                assertTrue(error.getMessage().contains(key));
            }
            for (String value : new String[]{"0", "true", "null", "{}", "[]", "\"parallel\"",
                    "\"sequential\"", "\"AUTO\"", "\"\"", "\" PARALLEL \""}) {
                assertTrue(assertThrows(IllegalArgumentException.class,
                        () -> settings("{\"scorer\":{\"execution_mode\":" + value + "}}"))
                        .getMessage().contains("execution_mode must be exactly SEQUENTIAL or PARALLEL"));
            }
            for (int value : new int[]{0, -1}) {
                assertThrows(IllegalArgumentException.class,
                        () -> new OnnxInferenceSettings(60, 36, true, value, 8, PARALLEL));
                assertThrows(IllegalArgumentException.class,
                        () -> new OnnxInferenceSettings(60, 36, true, 8, value, PARALLEL));
            }
            assertThrows(IllegalArgumentException.class,
                    () -> new OnnxInferenceSettings(60, 36, true, 8, 8, null));
        }
        assertThrows(IllegalArgumentException.class, () -> settings("{\"scorer\":null}"));
        assertThrows(IllegalArgumentException.class, () -> settings("[]"));
        assertThrows(IllegalArgumentException.class, () -> OnnxInferenceSettings.fromAlgorithmParameters(Optional.empty()));
        assertThrows(IllegalArgumentException.class, () -> new OnnxInferenceSettings(0, 1));
        assertThrows(IllegalArgumentException.class, () -> new OnnxInferenceSettings(1, 0));
    }

    private OnnxInferenceSettings settings(String json) throws Exception {
        return OnnxInferenceSettings.fromAlgorithmParameters(Optional.of(mapper.readTree(json)));
    }
}
