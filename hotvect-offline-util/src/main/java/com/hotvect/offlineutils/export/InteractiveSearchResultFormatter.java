package com.hotvect.offlineutils.export;

import com.fasterxml.jackson.databind.node.ObjectNode;
import com.hotvect.api.data.topk.InteractiveSearchResponse;
import com.hotvect.api.data.topk.SearchSuggestions;
import com.hotvect.api.data.topk.TopKExample;
import com.hotvect.api.data.topk.TopKResponse;

/**
 * Formats {@link com.hotvect.api.algorithms.InteractiveSearch} predictions: the Search fields, the
 * {@code action_list_id} of a themed result, plus the ordered {@code suggestions}, waiting for them to complete, and
 * their diagnostics as {@code suggestion_additional_properties} when present.
 */
public class InteractiveSearchResultFormatter<SHARED, ACTION, OUTCOME>
        extends SearchResultFormatter<SHARED, ACTION, OUTCOME> {
    @Override
    protected void addCustomFields(
            ObjectNode root,
            TopKExample<SHARED, ACTION, OUTCOME> ex,
            TopKResponse<ACTION> topKResult) {
        super.addCustomFields(root, ex, topKResult);
        InteractiveSearchResponse<ACTION> search = (InteractiveSearchResponse<ACTION>) topKResult;
        search.themedTopK().ifPresent(theme -> root.put("action_list_id", theme.getActionListId()));
        SearchSuggestions suggestions = search.suggestions().join();
        root.set("suggestions", objectMapper.valueToTree(suggestions.suggestions()));
        if (!suggestions.filterUpdates().isEmpty()) {
            root.set("filters", objectMapper.valueToTree(suggestions.applyFilterUpdates(search.filters())));
        }
        if (!suggestions.additionalProperties().isEmpty()) {
            root.set("suggestion_additional_properties", objectMapper.valueToTree(suggestions.additionalProperties()));
        }
    }
}
