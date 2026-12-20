package com.hotvect.integrationtest.demoui;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.ranking.CompositeRankerFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algorithms.Ranker;
import com.hotvect.api.data.ranking.RankingDecision;
import com.hotvect.api.data.ranking.RankingResponse;
import com.hotvect.api.execution.ExecutionContext;

import java.io.InputStream;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.Map;
import java.util.Optional;
import java.util.stream.Collectors;

/** Two independently bound rankers make composition mix-ups observable in browser tests. */
public class DemoUiSlotRankerFactory implements CompositeRankerFactory<JsonNode, JsonNode> {
    @Override
    public Ranker<JsonNode, JsonNode> create(
            ExecutionContext executionContext,
            Optional<LocalStateStorage> localStateStorage,
            Optional<JsonNode> configuration,
            Map<String, InputStream> parameters,
            AlgorithmDependencies dependencies) {
        Ranker<JsonNode, JsonNode> primary = dependencies.only("primary");
        Ranker<JsonNode, JsonNode> secondary = dependencies.only("secondary");
        return request -> {
            var secondaryScores = secondary.rank(request).rankingDecisions().stream()
                    .collect(Collectors.toMap(RankingDecision::actionId, RankingDecision::score));
            var decisions = new ArrayList<RankingDecision<JsonNode>>();
            for (var decision : primary.rank(request).rankingDecisions()) {
                double primaryScore = decision.score();
                double secondaryScore = secondaryScores.get(decision.actionId());
                decisions.add(RankingDecision.builder(
                                decision.actionId(), decision.actionIndex(), decision.action())
                        .withScore(10 * primaryScore + secondaryScore)
                        .withAdditionalProperties(Map.of(
                                "primary_score", primaryScore, "secondary_score", secondaryScore))
                        .build());
            }
            decisions.sort(Comparator.comparingDouble(RankingDecision<JsonNode>::score).reversed());
            return RankingResponse.newResponse(decisions);
        };
    }
}
