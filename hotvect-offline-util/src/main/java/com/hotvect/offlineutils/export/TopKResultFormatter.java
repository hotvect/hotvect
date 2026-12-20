package com.hotvect.offlineutils.export;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.hotvect.api.algodefinition.common.RewardFunction;
import com.hotvect.api.algorithms.TopK;
import com.hotvect.api.data.topk.TopKDecision;
import com.hotvect.api.data.topk.TopKExample;
import com.hotvect.api.data.topk.TopKOutcome;
import com.hotvect.api.data.topk.TopKResponse;

import java.nio.ByteBuffer;
import java.util.*;
import java.util.function.BiFunction;
import java.util.function.Function;

import static com.hotvect.utils.AdditionalProperties.getAdditionalProperties;
import static com.hotvect.utils.AdditionalProperties.mergeAdditionalProperties;

public class TopKResultFormatter<SHARED, ACTION, OUTCOME> implements BiFunction<RewardFunction<OUTCOME>, TopK<SHARED, ACTION>, Function<TopKExample<SHARED, ACTION, OUTCOME>, ByteBuffer>> {

    protected final ObjectMapper objectMapper = new ObjectMapper();

    /** A reward function is required only for examples carrying non-null outcomes. */
    @Override
    public Function<TopKExample<SHARED, ACTION, OUTCOME>, ByteBuffer> apply(RewardFunction<OUTCOME> rewardFunction, TopK<SHARED, ACTION> topK) {
        return format(rewardFunction, topK).andThen(PredictionResult::toJsonLine);
    }

    public Function<TopKExample<SHARED, ACTION, OUTCOME>, PredictionResult> format(
            RewardFunction<OUTCOME> rewardFunction, TopK<SHARED, ACTION> topK) {
        var writer = objectMapper.writer();
        return ex -> {
            TopKResponse<ACTION> topKResult = topK.apply(ex.request());
            ObjectNode root = createResultNode(ex, topKResult, rewardFunction);
            return new PredictionResult(root, writer);
        };
    }

    protected ObjectNode createResultNode(
            TopKExample<SHARED, ACTION, OUTCOME> ex,
            TopKResponse<ACTION> topKResult,
            RewardFunction<OUTCOME> rewardFunction) {

        ObjectNode root = objectMapper.createObjectNode();
        root.put("example_id", ex.exampleId());

        // Shared additional properties
        Map<String, Object> sharedAdditionalProperties = new HashMap<>();
        sharedAdditionalProperties.putAll(topKResult.additionalProperties());
        sharedAdditionalProperties.putAll(getAdditionalProperties(ex.request().shared()));
        if (!sharedAdditionalProperties.isEmpty()) {
            root.putPOJO("additional_properties", sharedAdditionalProperties);
        }

        // Extension point for subclasses
        addCustomFields(root, ex, topKResult);

        // Build result array
        ArrayNode rankToReward = objectMapper.createArrayNode();
        Map<String, OUTCOME> actionIdToOutcome = new HashMap<>();
        for (TopKOutcome<OUTCOME, ACTION> outcome : ex.outcomes()) {
            String actionId = outcome.topKDecision().actionId();
            if (actionIdToOutcome.containsKey(actionId)) {
                throw new IllegalArgumentException("Example contains duplicate outcome for action id: " + actionId);
            }
            actionIdToOutcome.put(actionId, outcome.outcome());
        }

        List<TopKDecision<ACTION>> decisions = topKResult.decisions();
        for (int i = 0; i < decisions.size(); i++) {
            TopKDecision<ACTION> topKDecision = decisions.get(i);
            String actionId = topKDecision.actionId();
            Double score = topKDecision.score();
            Double probability = topKDecision.probability();
            OUTCOME outcome = actionIdToOutcome.get(actionId);

            ObjectNode result = objectMapper.createObjectNode();
            result.put("action_id", actionId);
            result.put("rank", i);
            if (score != null) {
                result.put("score", score);
            }
            if (probability != null) {
                result.put("probability", probability);
            }
            if (!topKDecision.metadata().isEmpty()) {
                result.set("metadata", objectMapper.valueToTree(topKDecision.metadata()));
            }
            if (outcome != null) {
                if (rewardFunction == null) {
                    throw new IllegalArgumentException("Cannot compute reward for example " + ex.exampleId()
                            + ": reward_function_factory_classname is not configured");
                }
                double reward = rewardFunction.applyAsDouble(outcome);
                result.put("reward", reward);
            }

            Map<String, Object> outcomeAdditionalProperties = getAdditionalProperties(outcome);
            Map<String, Object> actionAdditionalProperties = getAdditionalProperties(topKDecision.action());
            Map<String, Object> decisionAdditionalProperties = topKDecision.additionalProperties();

            // Extract and inline feature audit data if present
            if (decisionAdditionalProperties.containsKey("features")) {
                Map<String, Object> featureAuditEntry = (Map<String, Object>) decisionAdditionalProperties.get("features");
                ObjectNode featureAudit = objectMapper.createObjectNode();

                for (Map.Entry<String, Object> algoEntry : featureAuditEntry.entrySet()) {
                    String algorithmName = algoEntry.getKey();
                    Map<String, Object> features = (Map<String, Object>) algoEntry.getValue();

                    // Create algorithm node with features
                    ObjectNode algorithmNode = objectMapper.createObjectNode();
                    algorithmNode.putPOJO("features", features);
                    featureAudit.set(algorithmName, algorithmNode);
                }

                // Inline feature_audit into this result object
                result.set("feature_audit", featureAudit);

                // Remove from additional properties so it doesn't appear there too
                decisionAdditionalProperties = new HashMap<>(decisionAdditionalProperties);
                decisionAdditionalProperties.remove("features");
            }

            Map<String, Object> merged = mergeAdditionalProperties(
                    outcomeAdditionalProperties,
                    actionAdditionalProperties,
                    decisionAdditionalProperties);
            if (!merged.isEmpty()) {
                result.putPOJO("additional_properties", merged);
            }

            rankToReward.add(result);
        }

        root.set("result", rankToReward);
        return root;
    }

    /**
     * Extension point for adding custom fields to the root node.
     * Subclasses can override this method to add additional fields.
     */
    protected void addCustomFields(
            ObjectNode root,
            TopKExample<SHARED, ACTION, OUTCOME> ex,
            TopKResponse<ACTION> topKResult) {
        // No-op in base class
    }
}
