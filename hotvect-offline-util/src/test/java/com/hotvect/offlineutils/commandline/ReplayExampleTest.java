package com.hotvect.offlineutils.commandline;

import com.hotvect.api.data.AvailableAction;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.api.algodefinition.HyperparameterizedAlgorithmId;
import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;
import com.hotvect.api.data.ranking.OfflineRankingRequest;
import com.hotvect.api.data.ranking.RankingExample;
import com.hotvect.api.data.topk.OfflineTopKRequest;
import com.hotvect.api.data.topk.TopKExample;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.*;

class ReplayExampleTest {
    private static final Instant TIME = Instant.parse("2000-10-26T00:30:00Z");
    private static final AlgorithmRuntimeId DECODED = AlgorithmRuntimeId.leaf(identity("decoder", "decoded"));
    private static final AlgorithmRuntimeId RECORDED = new AlgorithmRuntimeId(identity("ranker", "model"), Map.of(
            "inventory", AlgorithmRuntimeId.leaf(identity("inventory", "recorded"))));

    private static ParameterizedAlgorithmId identity(String name, String parameterId) {
        return new ParameterizedAlgorithmId(new HyperparameterizedAlgorithmId(new AlgorithmId(name, "1"), null), parameterId);
    }

    @Test
    void rankingReplayPreservesTheDecodedRequestAndAttachesTheRecordedTree() {
        var request = OfflineRankingRequest.ofAvailableActions("request-id", "shared",
                List.of(AvailableAction.of("action-id", "article")), FeatureStoreResponseContainer.empty(),
                Map.of("context", "value"), TIME, DECODED);
        var example = new RankingExample<>("example-id", request, List.of());
        var replayed = PredictTask.withRecordedRuntimeId(example, RECORDED);
        assertEquals(example.exampleId(), replayed.exampleId());
        assertSame(example.outcomes(), replayed.outcomes());
        assertEquals(request.exampleId(), replayed.request().exampleId());
        assertEquals(request.shared(), replayed.request().shared());
        assertEquals(request.actions(), replayed.request().actions());
        assertEquals(request.additionalProperties(), replayed.request().additionalProperties());
        assertEquals(TIME, replayed.request().occurredAt());
        assertSame(request.featureStoreResponseContainer(), replayed.request().featureStoreResponseContainer());
        assertSame(RECORDED, replayed.request().recordedRuntimeId());
        assertEquals(DECODED, request.recordedRuntimeId());
        assertSame(example, PredictTask.withRecordedRuntimeId(example, null));
    }

    @Test
    void topKReplayPreservesKAndNullableTime() {
        for (Instant time : new Instant[]{TIME, null}) {
            var request = OfflineTopKRequest.newOfflineTopKRequest("request-id", time, "shared", -1,
                    FeatureStoreResponseContainer.empty(), DECODED);
            var example = new TopKExample<>("example-id", request, List.of());
            var replayed = PredictTask.withRecordedRuntimeId(example, RECORDED);
            assertEquals(example.exampleId(), replayed.exampleId());
            assertSame(example.outcomes(), replayed.outcomes());
            assertEquals(request.exampleId(), replayed.request().exampleId());
            assertEquals(request.shared(), replayed.request().shared());
            assertEquals(-1, replayed.request().k());
            assertEquals(time, replayed.request().occurredAt());
            assertSame(request.featureStoreResponseContainer(), replayed.request().featureStoreResponseContainer());
            assertSame(RECORDED, replayed.request().recordedRuntimeId());
        }
    }
}
