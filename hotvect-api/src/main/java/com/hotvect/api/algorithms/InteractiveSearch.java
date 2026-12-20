package com.hotvect.api.algorithms;

import com.hotvect.api.data.topk.InteractiveSearchResponse;
import com.hotvect.api.data.topk.TopKRequest;

/**
 * A {@link Search} that also suggests next searches which change the request, such as relaxing a filter or pivoting
 * to a different query.
 *
 * <p>A plain Search only answers the request: results, the eligible count and filters that narrow it. An interactive
 * search's {@link com.hotvect.api.data.topk.SearchSuggestion}s assign new request control values; the application
 * presents them and issues the suggested search when one is chosen.</p>
 */
public interface InteractiveSearch<SHARED, ACTION> extends Search<SHARED, ACTION> {
    @Override
    InteractiveSearchResponse<ACTION> search(TopKRequest<SHARED> request);

    @Override
    default InteractiveSearchResponse<ACTION> apply(TopKRequest<SHARED> request) {
        return search(request);
    }
}
