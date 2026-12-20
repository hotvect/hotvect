package com.hotvect.integrationtest.outcome;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.api.algodefinition.common.RewardFunction;
import com.hotvect.api.algodefinition.common.RewardFunctionFactory;
import com.hotvect.api.algodefinition.outcome.OutcomeGenerator;
import com.hotvect.api.algodefinition.outcome.OutcomeGeneratorContext;
import com.hotvect.api.algodefinition.outcome.OutcomeGeneratorFactory;
import com.hotvect.api.algodefinition.outcome.OutcomeSchema;
import com.hotvect.api.data.ranking.OfflineRankingRequest;
import java.util.Map;

public class ActionLength implements OutcomeGeneratorFactory<OfflineRankingRequest<JsonNode, JsonNode>, Integer> {
    @Override
    public OutcomeSchema<Integer> schema() {
        return OutcomeSchema.<Integer>builder().intField("length", false, value -> value)
                .build(row -> row.getInt("length"));
    }

    @Override
    public OutcomeGenerator<OfflineRankingRequest<JsonNode, JsonNode>, Integer> create(OutcomeGeneratorContext context) {
        return (items, sink) -> {
            items.forEach(item -> item.actionIds().forEach(id -> sink.write(item.exampleId(), id, id.length())));
            return Map.of();
        };
    }

    public static class Reward implements RewardFunctionFactory<Integer> {
        @Override
        public RewardFunction<Integer> get() {
            return Integer::doubleValue;
        }
    }
}
