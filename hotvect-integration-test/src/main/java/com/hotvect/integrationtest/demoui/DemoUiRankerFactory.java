package com.hotvect.integrationtest.demoui;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algodefinition.ranking.CompositeRankerFactory;
import com.hotvect.api.algorithms.Ranker;
import com.hotvect.api.data.ranking.RankingDecision;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.ranking.RankingResponse;
import com.hotvect.api.execution.ExecutionContext;

import java.io.InputStream;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.List;
import java.util.Map;
import java.util.Optional;

public class DemoUiRankerFactory implements CompositeRankerFactory<JsonNode, JsonNode> {
    @Override
    public Ranker<JsonNode, JsonNode> create(
            ExecutionContext executionContext,
            Optional<LocalStateStorage> localStateStorage,
            Optional<JsonNode> configuration,
            Map<String, InputStream> parameters,
            AlgorithmDependencies dependencies) {
        boolean reverseOrder = configuration.map(value -> value.path("reverse_order").asBoolean()).orElse(false);
        return new Ranker<>() {
            @Override
            public RankingResponse<JsonNode> rank(RankingRequest<JsonNode, JsonNode> rankingRequest) {
                var actions = rankingRequest.actions();
                List<ActionWithId> sorted = new ArrayList<>(actions.size());
                for (int i = 0; i < actions.size(); i++) {
                    var action = actions.get(i);
                    sorted.add(new ActionWithId(i, action.actionId(), action.action()));
                }
                Comparator<ActionWithId> order = Comparator.comparing(ActionWithId::actionId);
                sorted.sort(reverseOrder ? order.reversed() : order);

                List<RankingDecision<JsonNode>> decisions = new ArrayList<>(sorted.size());
                for (int rank = 0; rank < sorted.size(); rank++) {
                    ActionWithId action = sorted.get(rank);
                    double score = (double) (sorted.size() - rank);
                    decisions.add(
                            RankingDecision.builder(action.actionId(), action.actionIndex(), action.action())
                                    .withScore(score)
                                    .build()
                    );
                }
                return RankingResponse.newResponse(decisions);
            }
        };
    }

    private record ActionWithId(int actionIndex, String actionId, JsonNode action) {
    }
}
