package com.hotvect.api.data.topk;

import com.google.common.collect.ImmutableMap;
import com.hotvect.api.data.Decision;

import java.util.Map;
import java.util.Objects;

import static com.google.common.base.Preconditions.checkArgument;

/**
 * A record representing a TopK decision, including an actionId,
 * optional score and probability, the ACTION, consumer-facing metadata, and diagnostic additional properties.
 * Metadata carries application-owned output fields such as labels or display text without changing ACTION.
 * Like {@link ThemedTopKResponse#getActionListMetadata()}, values may be structured or numeric.
 *
 * @param <ACTION> the type associated with the decision
 */
public record TopKDecision<ACTION>(
        String actionId,
        Double score,
        ACTION action,
        Double probability,
        Map<String, Object> metadata,
        Map<String, Object> additionalProperties
) implements Decision<ACTION> {

    public TopKDecision {
        checkArgument(actionId != null && !actionId.isBlank(), "actionId cannot be null or blank");
        metadata = ImmutableMap.copyOf(Objects.requireNonNull(metadata, "metadata cannot be null"));
        Objects.requireNonNull(additionalProperties, "additionalProperties cannot be null");
    }

    public TopKDecision(String actionId, Double score, ACTION action, Double probability,
            Map<String, Object> additionalProperties) {
        this(actionId, score, action, probability, ImmutableMap.of(), additionalProperties);
    }

    @Deprecated(forRemoval = true)
    public String getActionId() {
        return actionId;
    }

    @Deprecated(forRemoval = true)
    public Double getScore() {
        return score;
    }

    @Deprecated(forRemoval = true)
    public ACTION getAction() {
        return action;
    }

    @Deprecated(forRemoval = true)
    public Double getProbability() {
        return probability;
    }

    @Deprecated(forRemoval = true)
    public Map<String, Object> getAdditionalProperties() {
        return additionalProperties;
    }

    // -------------------------------------------------------------------------
    // Builder pattern
    // -------------------------------------------------------------------------
    public static <ACTION> TopKDecisionBuilder<ACTION> builder(String actionId, ACTION action) {
        return new TopKDecisionBuilder<>(actionId, action);
    }

    public static class TopKDecisionBuilder<ACTION> {
        private final String actionId;
        private final ACTION action;
        private Double score;
        private Double probability;
        private Map<String, Object> metadata = ImmutableMap.of();
        private Map<String, Object> additionalProperties = ImmutableMap.of();

        private TopKDecisionBuilder(String actionId, ACTION action) {
            this.actionId = actionId;
            this.action = action;
        }

        public TopKDecisionBuilder<ACTION> withScore(Double score) {
            this.score = score;
            return this;
        }

        public TopKDecisionBuilder<ACTION> withProbability(Double probability) {
            this.probability = probability;
            return this;
        }

        public TopKDecisionBuilder<ACTION> withMetadata(Map<String, Object> metadata) {
            this.metadata = metadata;
            return this;
        }

        public TopKDecisionBuilder<ACTION> withAdditionalProperties(Map<String, Object> additionalProperties) {
            this.additionalProperties = additionalProperties;
            return this;
        }

        public TopKDecision<ACTION> build() {
            return new TopKDecision<>(this.actionId, this.score, this.action, this.probability, this.metadata,
                    this.additionalProperties);
        }
    }
}
