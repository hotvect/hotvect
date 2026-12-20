package com.hotvect.integrationtest.state;

import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;
import com.hotvect.api.algodefinition.HyperparameterizedAlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.google.common.reflect.TypeToken;
import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.common.*;
import com.hotvect.api.algodefinition.state.*;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algorithms.Algorithm;
import com.hotvect.api.algorithms.ReplayableFeatureState;
import com.hotvect.api.codec.common.ExampleDecoder;
import com.hotvect.api.codec.common.ExampleEncoder;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.data.Namespace;
import com.hotvect.api.data.ranking.OfflineRankingRequest;
import com.hotvect.api.data.ranking.RankingExample;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.transformation.CompositeTransformerFactory;
import java.io.InputStream;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.*;

/** Small real encoder/state implementation for the Python scheduler-to-JVM integration test. */
public final class SharedHistoryTrainingFixture {
    public interface Value {
        int value();
    }

    public record ValueState(int value) implements Value {}

    public static final class StateFactory
            implements ReplayableFeatureStateFactory<Value> {
        public ValueState create(AlgorithmParameterMetadata snapshotMetadata, ExecutionContext context,
                Optional<LocalStateStorage> storage, Map<String, InputStream> snapshotInputs,
                Optional<JsonNode> hyperparameters) {
            return new ValueState(read(snapshotInputs));
        }
        public ValueState createPatched(Value previous, AlgorithmParameterMetadata previousMetadata, AlgorithmParameterMetadata targetMetadata,
                ExecutionContext context, Optional<LocalStateStorage> storage,
                Map<String, InputStream> patchInputs, Optional<JsonNode> hyperparameters) {
            return new ValueState(previous.value() + read(patchInputs));
        }
        private int read(Map<String, InputStream> inputs) {
            try {
                return Integer.parseInt(new String(inputs.get("value.txt").readAllBytes(), StandardCharsets.UTF_8));
            } catch (java.io.IOException e) {
                throw new java.io.UncheckedIOException(e);
            }
        }
    }

    public static final class Features implements CompositeTransformerFactory<ReplayableFeatureState<Value>> {
        public ReplayableFeatureState<Value> create(ExecutionContext context, Optional<JsonNode> config,
                Map<String, InputStream> parameters, AlgorithmDependencies dependencies) {
            return dependencies.only("state", new TypeToken<ReplayableFeatureState<Value>>() {});
        }
        public SortedSet<Namespace> getUsedFeatures(Optional<JsonNode> config) { return new TreeSet<>(); }
    }

    public static final class UntrainedModel implements NonCompositeAlgorithmFactory<ReplayableFeatureState<Value>, Algorithm> {
        public Algorithm apply(ReplayableFeatureState<Value> state, Map<String, InputStream> parameters, Optional<JsonNode> config) {
            throw new AssertionError("Encoding must not load the untrained parent model");
        }
    }

    public static final class Decoder implements ExampleDecoderFactory<RankingExample<JsonNode, String, String>> {
        public ExampleDecoder<RankingExample<JsonNode, String, String>> apply(Optional<JsonNode> config) {
            return line -> {
                try {
                    JsonNode row = new ObjectMapper().readTree(line);
                    AlgorithmRuntimeId recorded = row.has("parameter_id")
                            ? AlgorithmRuntimeId.leaf(new ParameterizedAlgorithmId(
                                    new HyperparameterizedAlgorithmId(new AlgorithmId("state", "1.0.0"), null),
                                    row.required("parameter_id").asText())) : null;
                    var request = OfflineRankingRequest.<JsonNode, String>ofAvailableActions(
                            "row", row, List.of(), FeatureStoreResponseContainer.empty(), Map.of(),
                            Instant.parse(row.required("request_time").asText()), recorded);
                    return List.of(new RankingExample<>("row", request, List.of()));
                } catch (java.io.IOException e) {
                    throw new java.io.UncheckedIOException(e);
                }
            };
        }
    }

    public static final class Reward implements RewardFunctionFactory<String> {
        public RewardFunction<String> get() { return value -> 0; }
    }

    public static final class Encoder implements ExampleEncoderFactory<RankingExample<JsonNode, String, String>, ReplayableFeatureState<Value>, String> {
        public ExampleEncoder<RankingExample<JsonNode, String, String>> apply(ReplayableFeatureState<Value> state, RewardFunction<String> reward) {
            return new ExampleEncoder<>() {
                public ByteBuffer apply(RankingExample<JsonNode, String, String> example) {
                    return ByteBuffer.wrap((state.forRequest(example.request()).value() + "\n").getBytes(StandardCharsets.UTF_8));
                }
                public String encodedFileExtension() { return ".txt"; }
            };
        }
    }
}
