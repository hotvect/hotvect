package com.hotvect.api.algorithms;

import com.hotvect.api.data.topk.MultiThemedTopKResponse;
import com.hotvect.api.data.topk.TopKRequest;

import java.util.function.Function;

/**
 * Chooses several themes and the actions shown under each, such as the carousels of a page.
 *
 * <p>{@link TopKRequest#k()} is the most themes to return; a non-positive value lets the algorithm choose. How many
 * actions each theme holds belongs to {@code SHARED} or to the algorithm.</p>
 */
public interface MultiThemedTopK<SHARED, ACTION>
        extends Function<TopKRequest<SHARED>, MultiThemedTopKResponse<ACTION>>, Algorithm {
    @Override
    MultiThemedTopKResponse<ACTION> apply(TopKRequest<SHARED> request);
}
