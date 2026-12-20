package com.hotvect.onnx;

import io.opentelemetry.instrumentation.annotations.SpanAttribute;
import io.opentelemetry.instrumentation.annotations.WithSpan;
import com.hotvect.api.algorithms.BulkScorer;
import com.hotvect.api.data.AvailableAction;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.data.featurestore.FeatureStoreResponse;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.scoring.BulkScoreResponse;
import com.hotvect.api.data.scoring.ScoringDecision;
import com.hotvect.core.transform.ranking.PreparedBatchStream;
import com.hotvect.core.transform.ranking.StreamingRankingTransformer;
import com.hotvect.onlineutils.concurrency.JoinedTasks;

import java.util.*;
import java.util.function.Function;

import static com.google.common.base.Preconditions.checkArgument;
import static com.hotvect.utils.AdditionalProperties.mergeAdditionalProperties;

public class OnnxStreamingBulkScorer<SHARED, ACTION> implements BulkScorer<SHARED, ACTION> {
    private final StreamingRankingTransformer<SHARED, ACTION> transformer;
    private final OnnxTransformedActionScorer<ACTION> transformedActionScorer;
    private final boolean parallelFeatureTransform;
    private final Function<Map<String, FeatureStoreResponse>, FeatureStoreResponseContainer> featureStoreResponseContainerProvider;

    public OnnxStreamingBulkScorer(
            StreamingRankingTransformer<SHARED, ACTION> transformer,
            OnnxTransformedActionScorer<ACTION> transformedActionScorer
    ) {
        this(transformer, transformedActionScorer, true, _responses -> FeatureStoreResponseContainer.empty());
    }

    /**
     * Uses the shared {@link StreamingRankingTransformer} batch-stream contract and
     * {@link JoinedTasks} execution. All batch work finishes before this invocation returns or throws.
     * The algorithm factory must configure transformer batches no larger than the model's maximum;
     * this scorer consumes those batches unchanged. The host must finish invocations before closing.
     */
    public OnnxStreamingBulkScorer(
            StreamingRankingTransformer<SHARED, ACTION> transformer,
            OnnxTransformedActionScorer<ACTION> transformedActionScorer,
            boolean parallelFeatureTransform,
            Function<Map<String, FeatureStoreResponse>, FeatureStoreResponseContainer> featureStoreResponseContainerProvider
    ) {
        this.transformer = Objects.requireNonNull(transformer, "transformer");
        this.transformedActionScorer = Objects.requireNonNull(transformedActionScorer, "transformedActionScorer");
        this.featureStoreResponseContainerProvider = Objects.requireNonNull(
                featureStoreResponseContainerProvider,
                "featureStoreResponseContainerProvider cannot be null"
        );
        this.parallelFeatureTransform = parallelFeatureTransform;
    }

    @WithSpan("onnx_bulk_score")
    @Override
    public BulkScoreResponse<ACTION> score(RankingRequest<SHARED, ACTION> rankingRequest) {
        if (rankingRequest.actions().isEmpty()) {
            return BulkScoreResponse.of(Collections.emptyList(), FeatureStoreResponseContainer.empty());
        }
        PreparedBatchStream<ACTION> prepared = prepareBatchStream(rankingRequest);
        List<ScoringDecision<ACTION>> decisions = transformAndScoreBatches(prepared, parallelFeatureTransform);
        List<ScoringDecision<ACTION>> mergedDecisions = mergeRequestAdditionalProperties(
                decisions, rankingRequest.actions());
        FeatureStoreResponseContainer container = buildFeatureStoreResponseContainer(prepared);
        return BulkScoreResponse.of(mergedDecisions, container);
    }

    @WithSpan("prepare_batch_stream")
    private PreparedBatchStream<ACTION> prepareBatchStream(RankingRequest<SHARED, ACTION> rankingRequest) {
        return transformer.prepareBatchStream(rankingRequest);
    }

    @WithSpan("transform_and_score_batches")
    private List<ScoringDecision<ACTION>> transformAndScoreBatches(
            PreparedBatchStream<ACTION> prepared,
            @SpanAttribute("parallel_feature_transform") boolean parallel
    ) {
        return JoinedTasks.flatMap(prepared.batchStream(), parallel, transformedActionScorer::scoreTransformed);
    }

    @WithSpan("merge_request_additional_properties")
    private List<ScoringDecision<ACTION>> mergeRequestAdditionalProperties(
            List<ScoringDecision<ACTION>> decisions,
            List<AvailableAction<ACTION>> actions
    ) {
        checkArgument(
                decisions.size() == actions.size(),
                "ONNX scorer returned %s decisions for %s actions",
                decisions.size(),
                actions.size()
        );

        List<ScoringDecision<ACTION>> ret = new ArrayList<>(decisions.size());
        for (int i = 0; i < decisions.size(); i++) {
            ScoringDecision<ACTION> decision = decisions.get(i);
            AvailableAction<ACTION> action = actions.get(i);
            checkArgument(
                    decision.actionId().equals(action.actionId()),
                    "ONNX scorer returned action id %s at position %s, expected %s",
                    decision.actionId(),
                    i,
                    action.actionId()
            );
            ret.add(ScoringDecision.of(
                    decision.actionId(),
                    decision.action(),
                    decision.score(),
                    mergeAdditionalProperties(action.additionalProperties(), decision.additionalProperties())
            ));
        }
        return ret;
    }

    @WithSpan("build_feature_store_response_container")
    private FeatureStoreResponseContainer buildFeatureStoreResponseContainer(PreparedBatchStream<ACTION> prepared) {
        return featureStoreResponseContainerProvider.apply(prepared.featureStoreResponses());
    }

    @Override
    @Deprecated(forRemoval = true)
    public List<ScoringDecision<ACTION>> bulkScore(RankingRequest<SHARED, ACTION> rankingRequest) {
        return score(rankingRequest).decisions();
    }

    /** Delegates directly; the host must finish all score invocations before closing. */
    @Override
    public void close() throws Exception {
        transformedActionScorer.close();
    }

}
