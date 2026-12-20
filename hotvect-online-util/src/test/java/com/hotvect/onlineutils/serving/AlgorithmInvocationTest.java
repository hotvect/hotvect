package com.hotvect.onlineutils.serving;

import static org.junit.jupiter.api.Assertions.assertSame;

import com.hotvect.api.algorithms.MultiThemedTopK;
import com.hotvect.api.algorithms.TopK;
import com.hotvect.api.data.topk.MultiThemedTopKResponse;
import com.hotvect.api.data.topk.ThemedTopKResponse;
import com.hotvect.api.data.topk.TopKRequest;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;

class AlgorithmInvocationTest {
    @Test
    void dispatchesGroupedTopKRequestsToMultiThemedTopK() {
        MultiThemedTopKResponse<String> expected = MultiThemedTopKResponse.newResponse(
                List.of(ThemedTopKResponse.newResponse("theme", List.of(), Map.of())));
        MultiThemedTopK<String, String> algorithm = request -> expected;
        TopKRequest<String> request = new TopKRequest<>("example", Instant.EPOCH, "shared", 10);

        MultiThemedTopKResponse<String> response = AlgorithmInvocation.invokeMultiThemedTopK(algorithm, request);

        assertSame(expected, response);
    }

    @Test
    void rejectsNonGroupedAlgorithmsForGroupedRequests() {
        TopK<String, String> ordinary = ignored -> null;
        TopKRequest<String> request = new TopKRequest<>("example", Instant.EPOCH, "shared", 10);

        org.junit.jupiter.api.Assertions.assertThrows(IllegalArgumentException.class,
                () -> AlgorithmInvocation.invokeMultiThemedTopK(ordinary, request));
    }
}
