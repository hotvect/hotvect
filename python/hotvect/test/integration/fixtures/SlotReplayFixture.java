package fixture;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.common.RewardFunction;
import com.hotvect.api.algodefinition.common.CompositeAlgorithmFactory;
import com.hotvect.api.algodefinition.common.RewardFunctionFactory;
import com.hotvect.api.algodefinition.ranking.CompositeRankerFactory;
import com.hotvect.api.algodefinition.ranking.RankingExampleDecoderFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algorithms.Ranker;
import com.hotvect.api.algorithms.Search;
import com.hotvect.api.algodefinition.topk.TopKExampleDecoderFactory;
import com.hotvect.api.codec.topk.TopKExampleDecoder;
import com.hotvect.api.data.topk.OfflineTopKRequest;
import com.hotvect.api.data.topk.SearchFilter;
import com.hotvect.api.data.topk.SearchResponse;
import com.hotvect.api.data.topk.TopKDecision;
import com.hotvect.api.data.topk.TopKExample;
import com.hotvect.api.data.topk.TopKOutcome;
import com.hotvect.api.codec.ranking.RankingExampleDecoder;
import com.hotvect.api.data.AvailableAction;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.data.ranking.OfflineRankingRequest;
import com.hotvect.api.data.ranking.RankingDecision;
import com.hotvect.api.data.ranking.RankingExample;
import com.hotvect.api.data.ranking.RankingOutcome;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.ranking.RankingResponse;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.onlineutils.experimentmanagement.algodownload.ArtifactUriAlgorithmDownloadClient;
import com.hotvect.onlineutils.experimentmanagement.httpclient.FileExperimentManagementStateSource;
import com.hotvect.onlineutils.serving.AlgorithmSelection;
import com.hotvect.onlineutils.serving.EmsPredictionRuntime;

import java.io.InputStream;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Optional;

/** Supplies actual JVM selections and scored rows for the Python slot-worker integration test. */
public class SlotReplayFixture {
    public static class Factory implements CompositeRankerFactory<String, String> {
        public Ranker<String, String> create(ExecutionContext context, Optional<LocalStateStorage> storage,
                Optional<JsonNode> hyperparameters, Map<String, InputStream> parameters,
                AlgorithmDependencies dependencies) {
            double score = hyperparameters.map(value -> value.path("positive_score").asDouble(0.9)).orElse(0.9);
            return new Ranker<>() {
                public RankingResponse<String> rank(RankingRequest<String, String> request) {
                    return RankingResponse.newResponse(List.of(
                            RankingDecision.builder("positive", 0, "positive").withScore(score).build(),
                            RankingDecision.builder("negative", 1, "negative").withScore(0.1).build()));
                }
            };
        }
    }

    public static class Decoder implements RankingExampleDecoderFactory<String, String, Double> {
        public RankingExampleDecoder<String, String, Double> apply(Optional<JsonNode> hyperparameters) {
            return json -> {
                var request = OfflineRankingRequest.ofAvailableActions(json, "shared", List.of(
                        AvailableAction.of("positive", "positive"), AvailableAction.of("negative", "negative")),
                        FeatureStoreResponseContainer.empty());
                return List.of(new RankingExample<>(json, request, List.of(
                        new RankingOutcome<>(RankingDecision.builder("positive", 0, "positive").build(), 1.0),
                        new RankingOutcome<>(RankingDecision.builder("negative", 1, "negative").build(), 0.0))));
            };
        }
    }

    public static class SearchFactory implements CompositeAlgorithmFactory<Search<String, String>> {
        public Search<String, String> create(ExecutionContext context, Optional<LocalStateStorage> storage,
                Optional<JsonNode> hyperparameters, Map<String, InputStream> parameters,
                AlgorithmDependencies dependencies) {
            var tree = new SearchFilter.Tree(List.of(
                    new SearchFilter.Node("100", "Shoes", 40, null),
                    new SearchFilter.Node("110", "Trainers", 12, "100")), List.of("110"));
            return request -> SearchResponse.newResponse(List.of(
                    TopKDecision.builder("positive", "positive").withScore(0.9).build(),
                    TopKDecision.builder("negative", "negative").withScore(0.1).build()),
                    40, List.of(new SearchFilter("categories", "Category", List.of(),
                            List.of(new SearchFilter.Value("110", "Trainers", 12, null)), tree)),
                    Map.of(), FeatureStoreResponseContainer.empty(), Map.of());
        }
    }

    public static class SearchDecoder implements TopKExampleDecoderFactory<String, String, Double> {
        public TopKExampleDecoder<String, String, Double> apply(Optional<JsonNode> hyperparameters) {
            return json -> List.of(new TopKExample<>(json,
                    OfflineTopKRequest.newOfflineTopKRequest(json, null, "shared", 2), List.of(
                    new TopKOutcome<>(TopKDecision.builder("positive", "positive").build(), 1.0),
                    new TopKOutcome<>(TopKDecision.builder("negative", "negative").build(), 0.0))));
        }
    }

    public static class Reward implements RewardFunctionFactory<Double> {
        public RewardFunction<Double> get() {
            return value -> value;
        }
    }

    public static void main(String[] args) throws Exception {
        List<AlgorithmSelection> selections = new ArrayList<>();
        for (int index = 1; index < args.length; index++) {
            try (var runtime = EmsPredictionRuntime.builder().rootSlot("search")
                    .stateSource(new FileExperimentManagementStateSource(Path.of(args[index])))
                    .downloadClient(new ArtifactUriAlgorithmDownloadClient()).build()) {
                selections.add(runtime.preparedCompositions().getFirst().selection());
            }
        }
        new ObjectMapper().writeValue(Path.of(args[0]).toFile(), selections);
    }
}
