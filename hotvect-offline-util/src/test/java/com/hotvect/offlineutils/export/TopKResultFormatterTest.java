package com.hotvect.offlineutils.export;

import com.hotvect.api.algorithms.InteractiveSearch;
import com.hotvect.api.algorithms.Search;
import com.hotvect.api.algorithms.TopK;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.data.topk.InteractiveSearchResponse;
import com.hotvect.api.data.topk.OfflineTopKRequest;
import com.hotvect.api.data.topk.SearchFilter;
import com.hotvect.api.data.topk.SearchResponse;
import com.hotvect.api.data.topk.SearchSuggestion;
import com.hotvect.api.data.topk.SearchSuggestions;
import com.hotvect.api.data.topk.ThemedTopKResponse;
import com.hotvect.api.data.topk.TopKDecision;
import com.hotvect.api.data.topk.TopKExample;
import com.hotvect.api.data.topk.TopKOutcome;
import com.hotvect.api.data.topk.TopKResponse;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

import java.nio.charset.StandardCharsets;
import java.util.List;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

class TopKResultFormatterTest {

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void allowsMissingRewardFactoryForUnlabelledExamples(boolean themed) {
        TopKResultFormatter<Void, String, Double> formatter = themed
                ? new ThemedTopKResultFormatter<>() : new TopKResultFormatter<>();
        var format = formatter.apply(null, themed ? themedTopKResponse() : constantTopKResponse());
        for (List<TopKOutcome<Double, String>> outcomes : List.of(
                List.<TopKOutcome<Double, String>>of(),
                List.of(new TopKOutcome<Double, String>(TopKDecision.builder("a", "A").build(), null)))) {
            var result = format.apply(new TopKExample<>("example_1",
                    OfflineTopKRequest.newOfflineTopKRequest("example_1", null, null, 3), outcomes));
            String json = new String(result.array(), StandardCharsets.UTF_8);
            assertFalse(json.contains("\"reward\""));
            assertTrue(json.contains("\"action_id\":\"a\""));
            if (themed) {
                assertTrue(json.contains("\"action_list_id\":\"theme_1\""));
            }
        }
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void rejectsLabelledExamplesWithoutARewardFactory(boolean themed) {
        TopKResultFormatter<Void, String, Double> formatter = themed
                ? new ThemedTopKResultFormatter<>() : new TopKResultFormatter<>();
        var format = formatter.apply(null, themed ? themedTopKResponse() : constantTopKResponse());
        var example = new TopKExample<Void, String, Double>("example_1",
                OfflineTopKRequest.newOfflineTopKRequest("example_1", null, null, 3),
                List.of(new TopKOutcome<>(TopKDecision.builder("a", "A").build(), 1.0)));

        var failure = assertThrows(IllegalArgumentException.class, () -> format.apply(example));
        assertTrue(failure.getMessage().contains("example_1"));
        assertTrue(failure.getMessage().contains("reward_function_factory_classname is not configured"));
    }

    @Test
    void given_missing_outcome_omits_reward() {
        var formatter = new TopKResultFormatter<Void, String, Double>()
                .apply(x -> x, constantTopKResponse());

        var actual = formatter.apply(
                new TopKExample<>(
                        "example_1",
                        OfflineTopKRequest.newOfflineTopKRequest("example_1", null, null, 3),
                        List.of(
                                new TopKOutcome<>(
                                        TopKDecision.builder("a", "A").withScore(0.9).build(),
                                        1.0
                                ),
                                new TopKOutcome<>(
                                        TopKDecision.builder("c", "C").withScore(0.7).build(),
                                        3.0
                                )
                        )
                )
        );

        assertEquals(
                "{\"example_id\":\"example_1\",\"result\":[{\"action_id\":\"a\",\"rank\":0,\"score\":0.9,\"reward\":1.0},{\"action_id\":\"b\",\"rank\":1,\"score\":0.8},{\"action_id\":\"c\",\"rank\":2,\"score\":0.7,\"reward\":3.0}]}\n",
                new String(actual.array(), StandardCharsets.UTF_8)
        );
    }

    @Test
    void themed_formatter_keeps_missing_reward_absent() {
        var formatter = new ThemedTopKResultFormatter<Void, String, Double>()
                .apply(x -> x, themedTopKResponse());

        var actual = formatter.apply(
                new TopKExample<>(
                        "example_1",
                        OfflineTopKRequest.newOfflineTopKRequest("example_1", null, null, 2),
                        List.of(
                                new TopKOutcome<>(
                                        TopKDecision.builder("a", "A").withScore(0.9).build(),
                                        1.0
                                )
                        )
                )
        );

        assertEquals(
                "{\"example_id\":\"example_1\",\"action_list_id\":\"theme_1\",\"action_list_metadata\":{\"slot\":{\"position\":1}},\"result\":[{\"action_id\":\"a\",\"rank\":0,\"score\":0.9,\"reward\":1.0},{\"action_id\":\"b\",\"rank\":1,\"score\":0.8}]}\n",
                new String(actual.array(), StandardCharsets.UTF_8)
        );
    }

    @Test
    void themed_formatter_handles_null_metadata_from_builder() {
        var formatter = new ThemedTopKResultFormatter<Void, String, Double>()
                .apply(x -> x, themedTopKResponseWithNullMetadata());

        var actual = formatter.apply(
                new TopKExample<>(
                        "example_1",
                        OfflineTopKRequest.newOfflineTopKRequest("example_1", null, null, 2),
                        List.of()
                )
        );

        assertEquals(
                "{\"example_id\":\"example_1\",\"action_list_id\":\"theme_1\",\"action_list_metadata\":{},\"result\":[{\"action_id\":\"a\",\"rank\":0,\"score\":0.9},{\"action_id\":\"b\",\"rank\":1,\"score\":0.8}]}\n",
                new String(actual.array(), StandardCharsets.UTF_8)
        );
    }

    @Test
    void search_formatter_writes_eligible_count_filters_and_metadata() {
        Search<Void, String> search = request -> SearchResponse.newResponse(
                List.of(TopKDecision.builder("a", "A").withScore(0.9).build()),
                40,
                List.of(new SearchFilter("brands", "Brand", List.of(),
                        List.of(new SearchFilter.Value("b1", "Brand 1", 40, null)), null)),
                Map.of("title", "Brand 1 shoes"),
                FeatureStoreResponseContainer.empty(),
                Map.of());

        var actual = new SearchResultFormatter<Void, String, Double>().apply(x -> x, search).apply(
                new TopKExample<>(
                        "example_1",
                        OfflineTopKRequest.newOfflineTopKRequest("example_1", null, null, 1),
                        List.of()));

        assertEquals(
                "{\"example_id\":\"example_1\",\"eligible_count\":40,\"filters\":[{\"control_id\":\"brands\",\"label\":\"Brand\",\"groups\":[],\"values\":[{\"value\":\"b1\",\"label\":\"Brand 1\",\"count\":40}]}],\"metadata\":{\"title\":\"Brand 1 shoes\"},\"result\":[{\"action_id\":\"a\",\"rank\":0,\"score\":0.9}]}\n",
                new String(actual.array(), StandardCharsets.UTF_8));
    }

    @Test
    void search_formatter_preserves_navigation_tree() throws Exception {
        var tree = new SearchFilter.Tree(List.of(new SearchFilter.Node("100", "Shoes", 40, null),
                new SearchFilter.Node("110", "Trainers", 12, "100")), List.of("110"));
        Search<Void, String> search = request -> SearchResponse.newResponse(List.of(), 40,
                List.of(new SearchFilter("categories", "Category", List.of(), List.of(), tree)),
                Map.of(), FeatureStoreResponseContainer.empty(), Map.of());
        var actual = new SearchResultFormatter<Void, String, Double>().apply(x -> x, search).apply(
                new TopKExample<>("example", OfflineTopKRequest.newOfflineTopKRequest("example", null, null, 0), List.of()));
        var mapper = new com.fasterxml.jackson.databind.ObjectMapper();
        var exported = mapper.readTree(actual.array()).path("filters").get(0).path("tree");
        assertEquals(mapper.valueToTree(tree), exported);
    }

    @Test
    void decision_metadata_is_exported_without_merging_diagnostics() throws Exception {
        var metadata = Map.<String, Object>of("price", 1299, "voucher", Map.of("code", "SALE"));
        TopK<Void, String> topK = request -> TopKResponse.newResponse(List.of(
                TopKDecision.builder("a", "A").withMetadata(metadata)
                        .withAdditionalProperties(Map.of("price", "debug-only")).build()));
        var actual = new TopKResultFormatter<Void, String, Double>().apply(null, topK).apply(
                new TopKExample<>("example", OfflineTopKRequest.newOfflineTopKRequest("example", null, null, 1),
                        List.of()));
        var mapper = new com.fasterxml.jackson.databind.ObjectMapper();
        var decision = mapper.readTree(actual.array()).path("result").get(0);

        assertEquals(mapper.valueToTree(metadata), decision.get("metadata"));
        assertEquals("{\"price\":\"debug-only\"}", decision.get("additional_properties").toString());
    }

    @Test
    void interactive_search_formatter_adds_suggestions_after_filters() throws Exception {
        InteractiveSearch<Void, String> search = request -> InteractiveSearchResponse.newResponse(List.of(), 40,
                List.of(), java.util.concurrent.CompletableFuture.completedFuture(new SearchSuggestions(
                        List.of(new SearchSuggestion("All coats", null,
                                Map.of("query", "coats", "categories", List.of()), 90)),
                        Map.of("source", "rules"))),
                Map.of(), FeatureStoreResponseContainer.empty(), Map.of());

        var actual = new InteractiveSearchResultFormatter<Void, String, Double>().apply(x -> x, search).apply(
                new TopKExample<>("example", OfflineTopKRequest.newOfflineTopKRequest("example", null, null, 0), List.of()));

        var json = new String(actual.array(), StandardCharsets.UTF_8);
        var mapper = new com.fasterxml.jackson.databind.ObjectMapper();
        assertEquals(mapper.readTree(
                "{\"example_id\":\"example\",\"eligible_count\":40,\"filters\":[],\"metadata\":{},\"suggestions\":[{\"label\":\"All coats\",\"assignments\":{\"categories\":[],\"query\":\"coats\"},\"count\":90}],\"suggestion_additional_properties\":{\"source\":\"rules\"},\"result\":[]}"),
                mapper.readTree(json));
        assertTrue(json.indexOf("\"filters\"") < json.indexOf("\"suggestions\""));
    }

    @Test
    void interactive_search_formatter_exports_completed_filter_updates() throws Exception {
        var value = new SearchFilter.Value("b1", "Brand 1", 40, null);
        var initial = new SearchFilter("brands", "Brand", List.of(), List.of(value), null);
        var updated = new SearchFilter("brands", "Brand", List.of(), List.of(value), null, null, List.of(value), null);
        InteractiveSearch<Void, String> search = request -> InteractiveSearchResponse.newResponse(List.of(), 40,
                List.of(initial), java.util.concurrent.CompletableFuture.completedFuture(
                        new SearchSuggestions(List.of(), Map.of(), List.of(updated))),
                Map.of(), FeatureStoreResponseContainer.empty(), Map.of());
        var actual = new InteractiveSearchResultFormatter<Void, String, Double>().apply(x -> x, search).apply(
                new TopKExample<>("example", OfflineTopKRequest.newOfflineTopKRequest("example", null, null, 0), List.of()));
        var json = new com.fasterxml.jackson.databind.ObjectMapper().readTree(actual.array());
        assertEquals("b1", json.path("filters").get(0).path("shortlist_values").get(0).path("value").asText());
    }

    @Test
    void interactive_search_formatter_exports_the_theme_identity() throws Exception {
        var theme = ThemedTopKResponse.newResponse("theme_1",
                List.of(TopKDecision.builder("a", "A").withScore(0.9).build()), Map.of("title", "Theme"));
        InteractiveSearch<Void, String> search = request -> InteractiveSearchResponse.newResponse(theme, 1, List.of(),
                java.util.concurrent.CompletableFuture.completedFuture(new SearchSuggestions(List.of(), Map.of())));
        var actual = new InteractiveSearchResultFormatter<Void, String, Double>().apply(x -> x, search).apply(
                new TopKExample<>("example", OfflineTopKRequest.newOfflineTopKRequest("example", null, null, 0), List.of()));
        var json = new com.fasterxml.jackson.databind.ObjectMapper().readTree(actual.array());
        assertEquals("theme_1", json.path("action_list_id").asText());
        assertEquals("Theme", json.path("metadata").path("title").asText());
    }

    @Test
    void given_null_outcome_omits_reward() {
        var formatter = new TopKResultFormatter<Void, String, Double>()
                .apply(x -> {
                    throw new AssertionError("rewardFunction should not be called for null outcomes");
                }, constantTopKResponse());

        var actual = formatter.apply(
                new TopKExample<>(
                        "example_1",
                        OfflineTopKRequest.newOfflineTopKRequest("example_1", null, null, 3),
                        List.of(
                                new TopKOutcome<>(
                                        TopKDecision.builder("a", "A").withScore(0.9).build(),
                                        null
                                )
                        )
                )
        );

        assertEquals(
                "{\"example_id\":\"example_1\",\"result\":[{\"action_id\":\"a\",\"rank\":0,\"score\":0.9},{\"action_id\":\"b\",\"rank\":1,\"score\":0.8},{\"action_id\":\"c\",\"rank\":2,\"score\":0.7}]}\n",
                new String(actual.array(), StandardCharsets.UTF_8)
        );
    }

    private static TopK<Void, String> constantTopKResponse() {
        return request -> TopKResponse.newResponse(List.of(
                TopKDecision.builder("a", "A").withScore(0.9).build(),
                TopKDecision.builder("b", "B").withScore(0.8).build(),
                TopKDecision.builder("c", "C").withScore(0.7).build()
        ));
    }

    private static TopK<Void, String> themedTopKResponse() {
        return request -> ThemedTopKResponse.newResponse(
                "theme_1",
                List.of(
                        TopKDecision.builder("a", "A").withScore(0.9).build(),
                        TopKDecision.builder("b", "B").withScore(0.8).build()
                ),
                Map.of("slot", Map.of("position", 1))
        );
    }

    private static TopK<Void, String> themedTopKResponseWithNullMetadata() {
        return request -> ThemedTopKResponse.<String>builder(
                        "theme_1",
                        List.of(
                                TopKDecision.builder("a", "A").withScore(0.9).build(),
                                TopKDecision.builder("b", "B").withScore(0.8).build()
                        ))
                .withActionListMetadata(null)
                .build();
    }
}
