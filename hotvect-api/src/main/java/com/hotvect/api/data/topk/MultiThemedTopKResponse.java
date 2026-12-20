package com.hotvect.api.data.topk;

import java.util.List;
import java.util.Map;
import java.util.Objects;

/**
 * The themes a {@link com.hotvect.api.algorithms.MultiThemedTopK} chose, in display order, each with its actions.
 */
public final class MultiThemedTopKResponse<ACTION> {
    private final List<ThemedTopKResponse<ACTION>> themes;
    private final Map<String, Object> additionalProperties;

    private MultiThemedTopKResponse(List<ThemedTopKResponse<ACTION>> themes, Map<String, Object> additionalProperties) {
        this.themes = List.copyOf(themes);
        this.additionalProperties = Map.copyOf(additionalProperties);
    }

    public static <ACTION> MultiThemedTopKResponse<ACTION> newResponse(List<ThemedTopKResponse<ACTION>> themes) {
        return new MultiThemedTopKResponse<>(themes, Map.of());
    }

    public static <ACTION> MultiThemedTopKResponse<ACTION> newResponse(List<ThemedTopKResponse<ACTION>> themes,
            Map<String, Object> additionalProperties) {
        return new MultiThemedTopKResponse<>(themes, additionalProperties);
    }

    public List<ThemedTopKResponse<ACTION>> themes() {
        return themes;
    }

    public Map<String, Object> additionalProperties() {
        return additionalProperties;
    }

    @Override
    public boolean equals(Object o) {
        if (!(o instanceof MultiThemedTopKResponse<?> that)) return false;
        return themes.equals(that.themes) && additionalProperties.equals(that.additionalProperties);
    }

    @Override
    public int hashCode() {
        return Objects.hash(themes, additionalProperties);
    }

    @Override
    public String toString() {
        return "MultiThemedTopKResponse{themes=" + themes + ", additionalProperties=" + additionalProperties + '}';
    }
}
