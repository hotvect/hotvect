package com.hotvect.api.data.topk;

import com.google.common.collect.ImmutableMap;
import com.hotvect.api.data.FeatureStoreResponseContainer;

import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Set;

/**
 * Search results plus the number of distinct actions that satisfied every eligibility constraint
 * before the candidate window and result limit were applied, the ordered filters exposed for this request, and
 * metadata for the consuming application, such as a heading or a notice about how the query was answered.
 * Like {@link ThemedTopKResponse#getActionListMetadata()}, the metadata is part of the response contract; the
 * additional properties are diagnostics and not meant for consumers.
 * {@link InteractiveSearchResponse} adds next searches that change the request.
 */
public class SearchResponse<ACTION> extends TopKResponse<ACTION> {
    private final int eligibleCount;
    private final List<SearchFilter> filters;
    private final Map<String, Object> metadata;

    protected SearchResponse(
            List<TopKDecision<ACTION>> decisions,
            int eligibleCount,
            List<SearchFilter> filters,
            Map<String, Object> metadata,
            FeatureStoreResponseContainer featureStoreResponseContainer,
            Map<String, Object> additionalProperties) {
        super(Objects.requireNonNull(decisions, "decisions cannot be null"), featureStoreResponseContainer,
                additionalProperties);
        if (eligibleCount < decisions.size()) {
            throw new IllegalArgumentException(
                    "eligibleCount " + eligibleCount + " is smaller than the " + decisions.size() + " returned decisions");
        }
        this.filters = List.copyOf(Objects.requireNonNull(filters, "filters cannot be null"));
        Set<String> controlIds = new HashSet<>();
        for (SearchFilter filter : this.filters) {
            if (!controlIds.add(filter.controlId())) {
                throw new IllegalArgumentException("duplicate Search filter control id: " + filter.controlId());
            }
        }
        this.eligibleCount = eligibleCount;
        this.metadata = ImmutableMap.copyOf(Objects.requireNonNull(metadata, "metadata cannot be null"));
    }

    public static <ACTION> SearchResponse<ACTION> newResponse(
            List<TopKDecision<ACTION>> decisions,
            int eligibleCount,
            List<SearchFilter> filters,
            Map<String, Object> metadata,
            FeatureStoreResponseContainer featureStoreResponseContainer,
            Map<String, Object> additionalProperties) {
        return new SearchResponse<>(decisions, eligibleCount, filters, metadata, featureStoreResponseContainer,
                additionalProperties);
    }

    public int eligibleCount() {
        return eligibleCount;
    }

    public List<SearchFilter> filters() {
        return filters;
    }

    public Map<String, Object> metadata() {
        return metadata;
    }

    @Override
    public boolean equals(Object o) {
        return super.equals(o)
                && eligibleCount == ((SearchResponse<?>) o).eligibleCount
                && filters.equals(((SearchResponse<?>) o).filters)
                && metadata.equals(((SearchResponse<?>) o).metadata);
    }

    @Override
    public int hashCode() {
        return Objects.hash(super.hashCode(), eligibleCount, filters, metadata);
    }

    @Override
    public String toString() {
        return "SearchResponse{" +
                "eligibleCount=" + eligibleCount +
                ", filters=" + filters +
                ", metadata=" + metadata +
                ", decisions=" + decisions() +
                ", additionalProperties=" + additionalProperties() +
                ", featureStoreResponseContainer=" + featureStoreResponseContainer() +
                '}';
    }
}
