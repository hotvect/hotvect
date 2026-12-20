package com.hotvect.core.transform.ranking;

import com.hotvect.api.algodefinition.ranking.RankingTransformer;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.ranking.TransformedAction;

import java.util.List;
import java.util.stream.Stream;

/**
 * A {@link RankingTransformer} that exposes a stream-based transformation API.
 *
 * <p>Implementations should provide {@link #transformStream(RankingRequest)} to return a stream of per-action transformations.
 * The default {@link #transform(RankingRequest)} collects the results into a list.
 * Callers may choose sequential or parallel execution on the returned stream via {@link Stream#parallel()}.</p>
 */
public interface StreamingRankingTransformer<SHARED, ACTION> extends RankingTransformer<SHARED, ACTION> {
    /**
     * Returns a stream of transformed actions, one per action in the request.
     *
     * <p>Implementations are expected to compute shared features once (per request) before per-action
     * streaming begins.</p>
     */
    Stream<TransformedAction<ACTION>> transformStream(RankingRequest<SHARED, ACTION> request);

    /**
     * Returns a batch stream together with any feature store responses collected during transformation.
     *
     * <p>Implementations that use feature stores should return actual responses in the result.</p>
     *
     * <p>The batch stream must preserve request action order and is closed by the consuming scorer.
     * Parallel consumption requires read-only shared transformation state and stateless intermediate
     * operations, as emitted by generated transformers. Complete stateful operations such as sorting
     * sequentially during preparation; parallel stateful stages can start work outside the scorer's
     * task lifetime. A splittable source enables parallel transformation of independent batches.</p>
     *
     * <p>Preparation and each batch transformation must finish their own work before returning or
     * throwing. Scorers must likewise finish all batch work before returning or propagating a failure.</p>
     */
    PreparedBatchStream<ACTION> prepareBatchStream(RankingRequest<SHARED, ACTION> request);

    @Override
    default List<TransformedAction<ACTION>> transform(RankingRequest<SHARED, ACTION> request) {
        List<TransformedAction<ACTION>> transformedActions = transformStream(request).toList();
        int requestActionCount = request.actions().size();
        if (transformedActions.size() != requestActionCount) {
            throw new IllegalArgumentException(
                    "RankingTransformer returned " + transformedActions.size() + " transformed actions for " + requestActionCount + " actions"
            );
        }
        return transformedActions;
    }
}
