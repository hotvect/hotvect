package com.hotvect.api.data;

import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;
import com.hotvect.api.algodefinition.HyperparameterizedAlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.data.ranking.OfflineRankingRequest;
import com.hotvect.api.data.topk.OfflineTopKRequest;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.*;

class RecordedRuntimeIdTest {
    private static AlgorithmRuntimeId recorded() {
        return AlgorithmRuntimeId.leaf(new ParameterizedAlgorithmId(
                new HyperparameterizedAlgorithmId(new AlgorithmId("state", "1"), null), "first"));
    }

    @Test
    void rankingPreservesRecordedIdentityAndIncludesItInEquality() {
        var recorded = recorded();
        var request = OfflineRankingRequest.ofAvailableActions("row", "shared", List.of(),
                FeatureStoreResponseContainer.empty(), Map.of(), null, recorded);
        assertSame(recorded, request.recordedRuntimeId());
        assertNull(request.occurredAt());
        assertNotEquals(request, OfflineRankingRequest.ofAvailableActions("row", "shared", List.of()));
        assertEquals(request, OfflineRankingRequest.ofAvailableActions("row", "shared", List.of(),
                FeatureStoreResponseContainer.empty(), Map.of(), null, recorded()));
    }

    @Test
    void topKExposesOccurredAtThroughRequestAndSupportsExplicitLoggedIdentities() {
        var request = OfflineTopKRequest.newOfflineTopKRequest("row", Instant.EPOCH, "shared", 1);
        Request<String> commonRequest = request;
        assertEquals(Instant.EPOCH, commonRequest.occurredAt());
        assertNull(request.recordedRuntimeId());
        var selection = recorded();
        var logged = OfflineTopKRequest.newOfflineTopKRequest("row", Instant.EPOCH, "shared", 1,
                FeatureStoreResponseContainer.empty(), selection);
        assertSame(selection, logged.recordedRuntimeId());
        assertEquals(request.occurredAt(), logged.occurredAt());
        assertNotEquals(request, logged);
        assertNull(OfflineTopKRequest.newOfflineTopKRequest("row", null, "shared", 1).occurredAt());
    }

    @Test
    void occurredAtIsIndependentOfLoggedSelection() {
        var first = OfflineRankingRequest.ofAvailableActions("row", "shared", List.of(), Map.of(), Instant.EPOCH);
        var second = OfflineRankingRequest.ofAvailableActions("row", "shared", List.of(), Map.of(), Instant.EPOCH.plusSeconds(1));
        assertEquals(Instant.EPOCH, first.occurredAt());
        assertNull(first.recordedRuntimeId());
        assertNotEquals(first, second);
    }

    @Test
    void existingRequestImplementationsCanOmitTime() {
        Request<String> request = new Request<>() {
            public String exampleId() { return "row"; }
            public String shared() { return "shared"; }
        };
        assertNull(request.occurredAt());
        assertNull(OfflineRankingRequest.ofAvailableActions("row", "shared", List.of()).occurredAt());
    }
}
