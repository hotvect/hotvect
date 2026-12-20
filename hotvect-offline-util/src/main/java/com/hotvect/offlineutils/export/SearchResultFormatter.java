package com.hotvect.offlineutils.export;

import com.fasterxml.jackson.databind.node.ObjectNode;
import com.hotvect.api.data.topk.SearchResponse;
import com.hotvect.api.data.topk.TopKExample;
import com.hotvect.api.data.topk.TopKResponse;

/** Formats {@link com.hotvect.api.algorithms.Search} predictions, whose responses are always {@link SearchResponse}. */
public class SearchResultFormatter<SHARED, ACTION, OUTCOME> extends TopKResultFormatter<SHARED, ACTION, OUTCOME> {
    @Override
    protected void addCustomFields(
            ObjectNode root,
            TopKExample<SHARED, ACTION, OUTCOME> ex,
            TopKResponse<ACTION> topKResult) {
        SearchResponse<ACTION> search = (SearchResponse<ACTION>) topKResult;
        root.put("eligible_count", search.eligibleCount());
        root.set("filters", objectMapper.valueToTree(search.filters()));
        root.set("metadata", objectMapper.valueToTree(search.metadata()));
    }
}
