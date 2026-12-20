package com.hotvect.onlineutils.nativelibraries.onnx;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.onlineutils.nativelibraries.onnx.OnnxInferenceSettings;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

import java.util.Optional;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

class HotvectOnnxModelSpecTest {
    private final ObjectMapper objectMapper = new ObjectMapper();

    @Test
    void parsesConfiguredTensorMetadata() throws Exception {
        var json = objectMapper.readTree("""
                {
                  "scorer": {
                    "inference_batch_size": 60,
                    "thread_count": 36,
                    "intra_op_num_threads": 16,
                    "inputs": {
                      "article": {"dtype": "FLOAT32", "shape": [3]},
                      "enabled": {"dtype": "bool", "shape": []}
                    },
                    "outputs": {
                      "score": {"dtype": "float32", "shape": [1]}
                    }
                  }
                }
                """);

        HotvectOnnxModelSpec spec = HotvectOnnxModelSpec.fromAlgorithmParameters(Optional.of(json));

        assertThat(spec.inputs()).containsKeys("article", "enabled");
        assertThat(spec.inputs().get("article").dtype()).isEqualTo(HotvectOnnxModelSpec.DType.FLOAT32);
        assertThat(spec.inputs().get("article").shape()).containsExactly(3);
        assertThat(spec.primaryOutput().dtype()).isEqualTo(HotvectOnnxModelSpec.DType.FLOAT32);
        assertThat(spec.primaryOutput().shape()).containsExactly(1);
        assertThat(spec.maxBatchSize()).isEqualTo(60);
        assertThat(spec.threadCount()).isEqualTo(36);
        assertThat(spec.inferenceSettings().intraOpNumThreads()).isEqualTo(16);
        assertThat(spec.inferenceSettings().inputTensorStorage())
                .isEqualTo(OnnxInferenceSettings.InputTensorStorage.HEAP);
    }

    @Test
    void rejectsMissingTensorDefinitions() throws Exception {
        var json = objectMapper.readTree("""
                {"scorer": {"inputs": {}, "outputs": {"score": {"dtype": "float32", "shape": []}}}}
                """);

        assertThatThrownBy(() -> HotvectOnnxModelSpec.fromAlgorithmParameters(Optional.of(json)))
                .isInstanceOf(IllegalArgumentException.class)
                .hasMessageContaining("at least one input");
    }

    @ParameterizedTest
    @ValueSource(strings = {"int32", "int64", "bool"})
    void rejectsUnsupportedOutputDtypesButAcceptsThemForInputs(String dtype) throws Exception {
        var json = objectMapper.readTree("""
                {"inputs":{"feature":{"dtype":"%s","shape":[1]}},
                 "outputs":{"score":{"dtype":"float32","shape":[1]}}}
                """.formatted(dtype));
        assertThat(HotvectOnnxModelSpec.fromAlgorithmParameters(Optional.of(json)).inputs()).containsKey("feature");
        ((com.fasterxml.jackson.databind.node.ObjectNode) json.path("outputs").path("score")).put("dtype", dtype);
        assertThatThrownBy(() -> HotvectOnnxModelSpec.fromAlgorithmParameters(Optional.of(json)))
                .isInstanceOf(IllegalArgumentException.class)
                .hasMessageContaining("outputs.score").hasMessageContaining("float32");
    }

    @ParameterizedTest
    @ValueSource(strings = {"null", "0", "-1", "1.5", "2147483648", "\"3\""})
    void rejectsUnsupportedDimensionsWithTensorContext(String dimension) throws Exception {
        for (String field : new String[]{"inputs", "outputs"}) {
            var json = objectMapper.readTree("""
                    {"inputs":{"feature":{"dtype":"float32","shape":[1]}},
                     "outputs":{"score":{"dtype":"float32","shape":[1]}}}
                    """);
            String tensor = field.equals("inputs") ? "feature" : "score";
            ((com.fasterxml.jackson.databind.node.ObjectNode) json.path(field).path(tensor))
                    .set("shape", objectMapper.readTree("[" + dimension + "]"));
            assertThatThrownBy(() -> HotvectOnnxModelSpec.fromAlgorithmParameters(Optional.of(json)))
                    .isInstanceOf(IllegalArgumentException.class)
                    .hasMessageContaining(field + "." + tensor).hasMessageContaining("positive integers");
        }
    }
}
