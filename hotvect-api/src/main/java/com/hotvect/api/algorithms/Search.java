package com.hotvect.api.algorithms;

import com.hotvect.api.data.topk.SearchResponse;
import com.hotvect.api.data.topk.TopKRequest;

/**
 * A TopK that retrieves actions for a query carried in the application-owned shared input.
 *
 * <p>The query, retrieval mode, filters and sorts belong to {@code SHARED}; {@link TopKRequest#k()} is the
 * result limit. Implementations may retrieve a larger candidate window and rerank it, but must apply every
 * eligibility constraint before that window is bounded. The response reports how many distinct actions were
 * eligible.</p>
 */
public interface Search<SHARED, ACTION> extends TopK<SHARED, ACTION> {
    SearchResponse<ACTION> search(TopKRequest<SHARED> request);

    @Override
    default SearchResponse<ACTION> apply(TopKRequest<SHARED> request) {
        return search(request);
    }
}
