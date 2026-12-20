package com.hotvect.offlineutils.export;

import static org.junit.jupiter.api.Assertions.assertEquals;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.api.algorithms.MultiThemedTopK;
import com.hotvect.api.data.topk.MultiThemedTopKResponse;
import com.hotvect.api.data.topk.OfflineTopKRequest;
import com.hotvect.api.data.topk.ThemedTopKResponse;
import com.hotvect.api.data.topk.TopKDecision;
import com.hotvect.api.data.topk.TopKExample;
import com.hotvect.api.data.topk.TopKOutcome;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;

class MultiThemedTopKResultFormatterTest {
    @Test
    void predictsEveryThemeInDisplayOrderWithConsumerMetadata() throws Exception {
        MultiThemedTopK<Void, String> algorithm = request -> MultiThemedTopKResponse.newResponse(List.of(
                ThemedTopKResponse.newResponse("first", List.of(
                        TopKDecision.builder("sku-1", "one").withScore(0.9).withMetadata(Map.of("price", 1200)).build()),
                        Map.of("title", "First"), Map.of("theme", "one")),
                ThemedTopKResponse.newResponse("second", List.of(
                        TopKDecision.builder("sku-2", "two").withScore(0.8).build()),
                        Map.of("title", "Second"), Map.of("theme", "two"))), Map.of("trace", "root"));
        var example = new TopKExample<Void, String, Double>("example",
                OfflineTopKRequest.newOfflineTopKRequest("example", null, null, 2),
                List.of(new TopKOutcome<>(TopKDecision.builder("sku-2", "two").build(), 3.0)));

        byte[] output = new MultiThemedTopKResultFormatter<Void, String, Double>()
                .format(value -> value * 2, algorithm).apply(example).toJsonLine().array();
        var json = new ObjectMapper().readTree(output);

        assertEquals("example", json.path("example_id").asText());
        assertEquals("root", json.path("additional_properties").path("trace").asText());
        assertEquals(2, json.path("themes").size());
        assertEquals("first", json.path("themes").get(0).path("action_list_id").asText());
        assertEquals("First", json.path("themes").get(0).path("action_list_metadata").path("title").asText());
        assertEquals("one", json.path("themes").get(0).path("additional_properties").path("theme").asText());
        assertEquals("sku-1", json.path("themes").get(0).path("result").get(0).path("action_id").asText());
        assertEquals(1200, json.path("themes").get(0).path("result").get(0).path("metadata").path("price").asInt());
        assertEquals("second", json.path("themes").get(1).path("action_list_id").asText());
        var secondResult = json.required("themes").required(1).required("result").required(0);
        assertEquals("sku-2", secondResult.required("action_id").textValue());
        assertEquals(0, secondResult.required("rank").intValue());
        assertEquals(6.0, secondResult.required("reward").doubleValue());
    }
}
