package fixture;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.google.common.reflect.TypeToken;
import com.hotvect.api.algodefinition.*;
import com.hotvect.api.algodefinition.ranking.*;
import com.hotvect.api.algodefinition.state.ReplayableFeatureStateFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algorithms.*;
import com.hotvect.api.codec.ranking.RankingExampleDecoder;
import com.hotvect.api.data.*;
import com.hotvect.api.data.ranking.*;
import com.hotvect.api.execution.ExecutionContext;
import java.io.InputStream;
import java.time.Instant;
import java.util.*;

public class OfflineHistoryFixture {
    public static class Reward implements com.hotvect.api.algodefinition.common.RewardFunctionFactory<Double> {
        public com.hotvect.api.algodefinition.common.RewardFunction<Double> get() { return value -> value; }
    }
    public static class State implements ReplayableFeatureStateFactory<Double> {
        private double read(Map<String, InputStream> inputs) {
            try { return Double.parseDouble(new String(inputs.get("model_parameter").readAllBytes())); }
            catch (java.io.IOException failure) { throw new java.io.UncheckedIOException(failure); }
        }
        public Double create(AlgorithmParameterMetadata metadata, ExecutionContext context,
                Optional<LocalStateStorage> storage, Map<String, InputStream> inputs, Optional<JsonNode> hyperparameters) {
            return read(inputs);
        }
        public Double createPatched(Double previous, AlgorithmParameterMetadata base, AlgorithmParameterMetadata target,
                ExecutionContext context, Optional<LocalStateStorage> storage, Map<String, InputStream> inputs,
                Optional<JsonNode> hyperparameters) {
            return previous + read(inputs);
        }
    }

    public static class Factory implements CompositeRankerFactory<String, String> {
        public Ranker<String, String> create(ExecutionContext context, Optional<LocalStateStorage> storage,
                Optional<JsonNode> hyperparameters, Map<String, InputStream> parameters, AlgorithmDependencies dependencies) {
            var state = dependencies.only("state", new TypeToken<ReplayableFeatureState<Double>>() {});
            return request -> {
                double score = state.forRequest(request);
                if (context.workloadMode() == com.hotvect.api.execution.WorkloadMode.REALTIME && score != 12) {
                    throw new AssertionError("Performance must pin the latest retained state: " + score);
                }
                return RankingResponse.newResponse(List.of(RankingDecision.builder("one", 0, "one").withScore(score).build()));
            };
        }
    }

    public static class Features implements com.hotvect.api.transformation.CompositeTransformerFactory<ReplayableFeatureState<Double>> {
        public ReplayableFeatureState<Double> create(ExecutionContext context, Optional<JsonNode> hyperparameters,
                Map<String, InputStream> parameters, AlgorithmDependencies dependencies) {
            return dependencies.only("state", new TypeToken<ReplayableFeatureState<Double>>() {});
        }
        public SortedSet<Namespace> getUsedFeatures(Optional<JsonNode> hyperparameters) { return new TreeSet<>(); }
    }

    public static class Encoder implements com.hotvect.api.algodefinition.common.ExampleEncoderFactory<RankingExample<String, String, Double>, ReplayableFeatureState<Double>, Double> {
        public com.hotvect.api.codec.common.ExampleEncoder<RankingExample<String, String, Double>> apply(
                ReplayableFeatureState<Double> state, com.hotvect.api.algodefinition.common.RewardFunction<Double> reward) {
            return new com.hotvect.api.codec.common.ExampleEncoder<>() {
                public java.nio.ByteBuffer apply(RankingExample<String, String, Double> example) {
                    return java.nio.ByteBuffer.wrap((state.forRequest(example.request()) + "\n").getBytes(java.nio.charset.StandardCharsets.UTF_8));
                }
                public String encodedFileExtension() { return ".txt"; }
            };
        }
    }

    public static class Decoder implements RankingExampleDecoderFactory<String, String, Double> {
        public RankingExampleDecoder<String, String, Double> apply(Optional<JsonNode> hyperparameters) {
            return line -> {
                JsonNode json;
                try { json = new ObjectMapper().readTree(line); }
                catch (java.io.IOException failure) { throw new java.io.UncheckedIOException(failure); }
                var recorded = AlgorithmRuntimeId.leaf(new ParameterizedAlgorithmId(
                        new HyperparameterizedAlgorithmId(new AlgorithmId("state", "1.0.0"), null), json.path("pid").asText()));
                var request = OfflineRankingRequest.ofAvailableActions(line, "shared", List.of(AvailableAction.of("one", "one")),
                        FeatureStoreResponseContainer.empty(), Map.of(), Instant.parse(json.path("at").asText()), recorded);
                return List.of(new RankingExample<>(line, request, List.of(
                        new RankingOutcome<>(RankingDecision.builder("one", 0, "one").build(), 1.0))));
            };
        }
    }
}
