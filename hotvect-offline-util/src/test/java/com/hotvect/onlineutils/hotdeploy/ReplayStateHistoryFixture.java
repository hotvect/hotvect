package com.hotvect.onlineutils.hotdeploy;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.google.common.reflect.TypeToken;
import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.common.CompositeAlgorithmFactory;
import com.hotvect.api.algodefinition.ranking.RankingExampleDecoderFactory;
import com.hotvect.api.algodefinition.ranking.SimpleRankerFactory;
import com.hotvect.api.algodefinition.state.ReplayableFeatureStateFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algorithms.ReplayableFeatureState;
import java.time.Duration;
import java.util.TreeMap;
import com.hotvect.api.algorithms.Ranker;
import com.hotvect.api.codec.ranking.RankingExampleDecoder;
import com.hotvect.api.data.AvailableAction;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.api.algodefinition.HyperparameterizedAlgorithmId;
import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;
import com.hotvect.api.data.ranking.OfflineRankingRequest;
import com.hotvect.api.data.ranking.RankingDecision;
import com.hotvect.api.data.ranking.RankingExample;
import com.hotvect.api.data.ranking.RankingResponse;
import com.hotvect.api.execution.ExecutionContext;
import java.io.InputStream;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.concurrent.ConcurrentHashMap;

/** Uses the same historical state view injected into offline shared dependencies. */
public final class ReplayStateHistoryFixture {
    public static final Map<String, Integer> OBSERVED = new ConcurrentHashMap<>();

    public interface Value {
        int value();
    }

    public record State(int value) implements Value, AutoCloseable {
        public void close() { StateFactory.closedStates++; }
    }

    public static final class Factory implements SimpleRankerFactory<String, String> {
        @Override
        public Ranker<String, String> apply(Optional<JsonNode> hyperparameter) {
            Value seven = new State(7), nine = new State(9), seventeen = new State(17);
            ReplayableFeatureState<Value> history = new FeatureStateHistory<>(new AlgorithmId("state", "1"), Map.of(
                    "training_cutoff_time_19700101T000007Z-seven", seven,
                    "training_cutoff_time_19700101T000009Z-nine", nine),
                    new TreeMap<>(Map.of(Instant.ofEpochSecond(7), seven, Instant.ofEpochSecond(9), nine,
                            Instant.ofEpochSecond(17), seventeen)), Duration.ofSeconds(1), Duration.ZERO, true);
            return ranker(history);
        }
    }

    public static final class RootWithStateFactory implements CompositeAlgorithmFactory<Ranker<String, String>> {
        public Ranker<String, String> create(ExecutionContext context, Optional<LocalStateStorage> storage,
                Optional<JsonNode> config, Map<String, InputStream> parameters, AlgorithmDependencies dependencies) {
            return ranker(dependencies.only("state", new TypeToken<ReplayableFeatureState<Value>>() {}));
        }
    }

    public static final class StateFactory
            implements ReplayableFeatureStateFactory<Value> {
        public static int snapshots;
        public static int patches;
        public static int closedStates;

        public State create(AlgorithmParameterMetadata snapshotMetadata, ExecutionContext context,
                Optional<LocalStateStorage> storage, Map<String, InputStream> snapshotInputs,
                Optional<JsonNode> hyperparameters) {
            snapshots++;
            return new State(read(snapshotInputs));
        }

        public State createPatched(Value previous, AlgorithmParameterMetadata previousMetadata, AlgorithmParameterMetadata targetMetadata,
                ExecutionContext context, Optional<LocalStateStorage> storage,
                Map<String, InputStream> patchInputs, Optional<JsonNode> hyperparameters) {
            patches++;
            return new State(previous.value() + read(patchInputs));
        }

        private int read(Map<String, InputStream> inputs) {
            try {
                return Integer.parseInt(new String(inputs.get("value.txt").readAllBytes(),
                        java.nio.charset.StandardCharsets.UTF_8));
            } catch (java.io.IOException error) {
                throw new java.io.UncheckedIOException(error);
            }
        }
    }

    private static Ranker<String, String> ranker(ReplayableFeatureState<Value> state) {
        return request -> {
            Value value = state.forRequest(request);
            OBSERVED.put(request.exampleId(), value.value());
            var action = request.actions().getFirst();
            return RankingResponse.newResponse(List.of(
                    RankingDecision.builder(action.actionId(), 0, action.action()).build()));
        };
    }

    public static final class Decoder implements RankingExampleDecoderFactory<String, String, Double> {
        @Override
        public RankingExampleDecoder<String, String, Double> apply(Optional<JsonNode> hyperparameter) {
            return input -> {
                final JsonNode row;
                try {
                    row = new ObjectMapper().readTree(input);
                } catch (com.fasterxml.jackson.core.JsonProcessingException error) {
                    throw new IllegalArgumentException(error);
                }
                String id = row.get("id").asText();
                AlgorithmRuntimeId recorded = row.has("parameter_id")
                        ? AlgorithmRuntimeId.leaf(new ParameterizedAlgorithmId(
                                new HyperparameterizedAlgorithmId(new AlgorithmId("state", "1"), null),
                                row.get("parameter_id").asText())) : null;
                var request = OfflineRankingRequest.ofAvailableActions(id, "shared",
                        List.of(AvailableAction.of("action", "action")), FeatureStoreResponseContainer.empty(),
                        Map.of(), row.has("request_time") ? Instant.parse(row.get("request_time").asText()) : null,
                        recorded);
                return List.of(new RankingExample<>(id, request, List.of()));
            };
        }
    }
}
