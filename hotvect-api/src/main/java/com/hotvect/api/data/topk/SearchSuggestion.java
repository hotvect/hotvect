package com.hotvect.api.data.topk;

import com.fasterxml.jackson.annotation.JsonInclude;
import com.fasterxml.jackson.annotation.JsonProperty;

import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Objects;

/**
 * A complete next search an {@link com.hotvect.api.algorithms.InteractiveSearch} proposes.
 * Assignments map every primary and filter control id to its complete new value in stored request units, such as
 * {@code []} to clear a list or JSON {@code null} to clear a nullable number. A suggestion may keep or change the
 * query and any filters; no earlier selection carries over. The count is the number of eligible results of the
 * suggested search, when known. An optional placement distinguishes an additive filter recommendation from an
 * alternative search; omitted placement means an alternative. Styling belongs to the consuming application.
 */
public record SearchSuggestion(
        String label,
        @JsonInclude(JsonInclude.Include.NON_NULL) String detail,
        Map<String, Object> assignments,
        @JsonInclude(JsonInclude.Include.NON_NULL) Integer count,
        @JsonInclude(JsonInclude.Include.NON_NULL) Placement placement) {
    public enum Placement {
        @JsonProperty("filter") FILTER,
        @JsonProperty("alternative") ALTERNATIVE
    }

    public SearchSuggestion(String label, String detail, Map<String, Object> assignments, Integer count) {
        this(label, detail, assignments, count, null);
    }

    public SearchSuggestion {
        if (label == null || label.isBlank()) {
            throw new IllegalArgumentException("Search suggestion needs a label");
        }
        if (detail != null && detail.isBlank()) {
            throw new IllegalArgumentException("Search suggestion " + label + " has a blank detail");
        }
        Objects.requireNonNull(assignments, "Search suggestion assignments must not be null");
        if (assignments.isEmpty()) {
            throw new IllegalArgumentException("Search suggestion " + label + " assigns no request control");
        }
        for (String controlId : assignments.keySet()) {
            if (controlId == null || controlId.isBlank()) {
                throw new IllegalArgumentException("Search suggestion " + label + " assigns a blank control id");
            }
        }
        // Map.copyOf rejects the null values that clear nullable controls.
        assignments = Collections.unmodifiableMap(new LinkedHashMap<>(assignments));
        if (count != null && count < 0) {
            throw new IllegalArgumentException("Search suggestion " + label + " has a negative count");
        }
    }
}
