package com.hotvect.api.data;

import com.hotvect.api.data.featurestore.SimpleFeatureStoreResponse;
import com.hotvect.api.data.ranking.FeatureStoreRankingRequest;
import com.hotvect.api.data.topk.FeatureStoreTopKRequest;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.*;

class FeatureStoreRequestTest {
    private static final Instant NOW = Instant.parse("2000-11-15T12:00:00Z");

    @Test
    void suppliedFeaturesDoNotGiveOnlineRequestsAnOfflineIdentity() {
        var features = features(1);
        Request<String> topk = new FeatureStoreTopKRequest<>("request", NOW, "shared", 3, features);
        Request<String> ranking = new FeatureStoreRankingRequest<>("request", NOW, "shared",
                List.of(AvailableAction.of("product", "action")), features, Map.of());
        for (var request : List.of(topk, ranking)) {
            assertFalse(request instanceof OfflineRequest<?>);
            assertSame(features, ((FeatureStoreRequest<?>) request).featureStoreResponseContainer());
            assertEquals(NOW, request.occurredAt());
        }
    }

    @Test
    void featureSnapshotsParticipateInRequestEquality() {
        var first = features(1);
        var second = features(2);
        var topk = new FeatureStoreTopKRequest<>("request", NOW, "shared", 3, first);
        assertEquals(topk, new FeatureStoreTopKRequest<>("request", NOW, "shared", 3, first));
        assertNotEquals(topk, new FeatureStoreTopKRequest<>("request", NOW, "shared", 3, second));
        var ranking = new FeatureStoreRankingRequest<>("request", NOW, "shared", List.of(), first, Map.of());
        assertEquals(ranking, new FeatureStoreRankingRequest<>("request", NOW, "shared", List.of(), first, Map.of()));
        assertNotEquals(ranking, new FeatureStoreRankingRequest<>("request", NOW, "shared", List.of(), second, Map.of()));
    }

    private static FeatureStoreResponseContainer features(int count) {
        return new FeatureStoreResponseContainer(Map.of("view_v1", SimpleFeatureStoreResponse.success(
                Map.of(Map.of("customer_number", "test-customer"), Map.of("count", count)))));
    }
}
