package com.hotvect.api.data.topk;

import com.hotvect.api.data.FeatureStoreResponseContainer;

import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;
import java.util.concurrent.CompletableFuture;

/**
 * A {@link SearchResponse} plus the next searches the algorithm suggests beyond narrowing this request with its
 * filters. The results are complete when the response is returned; the suggestions may still be in progress, so
 * the application can show the results first and the suggestions when they complete.
 *
 * The result list can also be a {@link ThemedTopKResponse} with a stable identity and presentation metadata.
 * Equality includes that identity and the Search fields. Pending suggestions have no value identity.
 */
public final class InteractiveSearchResponse<ACTION> extends SearchResponse<ACTION> {
    private final CompletableFuture<SearchSuggestions> suggestions;
    private final String actionListId;

    private InteractiveSearchResponse(
            String actionListId, List<TopKDecision<ACTION>> decisions,
            int eligibleCount,
            List<SearchFilter> filters,
            CompletableFuture<SearchSuggestions> suggestions,
            Map<String, Object> metadata,
            FeatureStoreResponseContainer featureStoreResponseContainer,
            Map<String, Object> additionalProperties) {
        super(decisions, eligibleCount, filters, metadata, featureStoreResponseContainer, additionalProperties);
        this.actionListId = actionListId;
        this.suggestions = Objects.requireNonNull(suggestions, "suggestions cannot be null");
    }

    public static <ACTION> InteractiveSearchResponse<ACTION> newResponse(
            List<TopKDecision<ACTION>> decisions,
            int eligibleCount,
            List<SearchFilter> filters,
            CompletableFuture<SearchSuggestions> suggestions,
            Map<String, Object> metadata,
            FeatureStoreResponseContainer featureStoreResponseContainer,
            Map<String, Object> additionalProperties) {
        return new InteractiveSearchResponse<>(null, decisions, eligibleCount, filters, suggestions, metadata,
                featureStoreResponseContainer, additionalProperties);
    }

    /** Present the theme's decisions as an interactive result, sharing its list metadata and feature responses. */
    public static <ACTION> InteractiveSearchResponse<ACTION> newResponse(
            ThemedTopKResponse<ACTION> theme, int eligibleCount, List<SearchFilter> filters,
            CompletableFuture<SearchSuggestions> suggestions) {
        return new InteractiveSearchResponse<>(theme.getActionListId(), theme.decisions(), eligibleCount, filters,
                suggestions, theme.getActionListMetadata(), theme.featureStoreResponseContainer(), theme.additionalProperties());
    }

    /** The same ordered decisions as a named list when the algorithm selected a theme. */
    public Optional<ThemedTopKResponse<ACTION>> themedTopK() {
        return actionListId == null ? Optional.empty() : Optional.of(ThemedTopKResponse.newResponse(
                actionListId, decisions(), metadata(), featureStoreResponseContainer(), additionalProperties()));
    }

    /** Replace the result window after reranking while retaining its theme, filters, total and pending suggestions. */
    public InteractiveSearchResponse<ACTION> withDecisions(List<TopKDecision<ACTION>> decisions,
            FeatureStoreResponseContainer featureResponses, Map<String, Object> properties) {
        return withDecisions(decisions, metadata(), featureResponses, properties);
    }

    /** Replaces the decisions and the consumer metadata describing their new order. */
    public InteractiveSearchResponse<ACTION> withDecisions(List<TopKDecision<ACTION>> decisions,
            Map<String, Object> metadata, FeatureStoreResponseContainer featureResponses, Map<String, Object> properties) {
        return new InteractiveSearchResponse<>(actionListId, decisions, eligibleCount(), filters(), suggestions,
                metadata, featureResponses, properties);
    }

    @Override
    public boolean equals(Object other) {
        return super.equals(other) && Objects.equals(actionListId, ((InteractiveSearchResponse<?>) other).actionListId);
    }

    @Override
    public int hashCode() { return Objects.hash(super.hashCode(), actionListId); }

    /**
     * Completes with the suggestions, or exceptionally if they could not be produced; the results stay valid either
     * way. Each call returns a new dependent future, so completing or cancelling it does not affect the algorithm's
     * own work.
     */
    public CompletableFuture<SearchSuggestions> suggestions() {
        return suggestions.copy();
    }

    @Override
    public String toString() {
        return "InteractiveSearchResponse{search=" + super.toString() + '}';
    }
}
