package com.hotvect.onnx;

import com.hotvect.api.data.ranking.TransformedAction;
import com.hotvect.api.data.scoring.ScoringDecision;

import java.util.List;

public interface OnnxTransformedActionScorer<ACTION> {
    /** Synchronous batch operation; implementations must support concurrent callers and own batch-local scratch. */
    List<ScoringDecision<ACTION>> scoreTransformed(List<TransformedAction<ACTION>> transformed);

    /**
     * Scores independent batches and flattens decisions in input order. Implementations must
     * drain all work before returning or throwing. A sequential implementation satisfies this contract.
     */
    List<ScoringDecision<ACTION>> scoreTransformedBatches(List<List<TransformedAction<ACTION>>> batches);

    void close();
}
