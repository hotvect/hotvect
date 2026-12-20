package com.hotvect.api.data.topk;

import com.fasterxml.jackson.annotation.JsonInclude;
import com.fasterxml.jackson.annotation.JsonProperty;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Set;

/**
 * The ordered next searches an {@link com.hotvect.api.algorithms.InteractiveSearch} suggests for one request, plus
 * diagnostics about how they were chosen. Like {@link TopKResponse#additionalProperties()}, the additional properties
 * are not meant for consumers. Suggestion labels are unique.
 */
public record SearchSuggestions(List<SearchSuggestion> suggestions, Map<String, Object> additionalProperties,
        @JsonProperty("filter_updates") @JsonInclude(JsonInclude.Include.NON_EMPTY) List<SearchFilter> filterUpdates) {
    public SearchSuggestions(List<SearchSuggestion> suggestions, Map<String, Object> additionalProperties) {
        this(suggestions, additionalProperties, List.of());
    }

    public SearchSuggestions {
        suggestions = List.copyOf(Objects.requireNonNull(suggestions, "suggestions cannot be null"));
        additionalProperties = Map.copyOf(
                Objects.requireNonNull(additionalProperties, "additionalProperties cannot be null"));
        filterUpdates = filterUpdates == null ? List.of() : List.copyOf(filterUpdates);
        if (filterUpdates.stream().map(SearchFilter::controlId).distinct().count() != filterUpdates.size()) {
            throw new IllegalArgumentException("Filter updates must have distinct control ids");
        }
        Set<String> labels = new HashSet<>();
        for (SearchSuggestion suggestion : suggestions) {
            if (!labels.add(suggestion.label())) {
                throw new IllegalArgumentException("duplicate Search suggestion label: " + suggestion.label());
            }

        }
    }

    /** Replaces only existing filters, preserving their outer display order and every untouched filter. */
    public List<SearchFilter> applyFilterUpdates(List<SearchFilter> filters) {
        var updates = new java.util.HashMap<String, SearchFilter>();
        filterUpdates.forEach(filter -> updates.put(filter.controlId(), filter));
        var result = filters.stream().map(filter -> updates.containsKey(filter.controlId())
                ? updates.remove(filter.controlId()) : filter).toList();
        if (!updates.isEmpty()) {
            throw new IllegalArgumentException("Updates name unexposed filters: " + updates.keySet());
        }
        return result;
    }
}
