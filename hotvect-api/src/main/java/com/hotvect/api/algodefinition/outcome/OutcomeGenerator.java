package com.hotvect.api.algodefinition.outcome;

import com.hotvect.api.algorithms.Algorithm;
import com.hotvect.api.data.OfflineRequest;
import java.util.Map;
import java.util.stream.Stream;

/**
 * Generates typed offline outcomes for requested {@code (exampleId, actionId)} pairs.
 *
 * <p>Pairwise reuse contract: each outcome must depend only on the request, the action ID, and
 * historical feature state selected for that request — independent of prediction rank or which
 * other actions appear in the same item or run.
 */
public interface OutcomeGenerator<REQ extends OfflineRequest, OUTCOME> extends Algorithm {
    /**
     * Generates an outcome for every {@code (item.exampleId(), actionId)} pair in the bounded
     * stream and writes each via {@code sink.write(...)}.
     *
     * @param items bounded stream of requests paired with the distinct action IDs needing outcomes
     * @param sink thread-safe sink receiving generated outcomes
     * @return optional generator-specific metadata (may be {@code null} or immutable)
     */
    Map<String, Object> generate(Stream<OutcomeGenerationItem<REQ>> items, OutcomeSink<OUTCOME> sink)
            throws Exception;
}
