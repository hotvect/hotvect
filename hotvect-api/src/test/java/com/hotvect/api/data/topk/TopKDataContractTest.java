package com.hotvect.api.data.topk;

import com.hotvect.api.data.FeatureStoreResponseContainer;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertNotEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;

class TopKDataContractTest {

    @Test
    void themedSearchSharesTheResultWindowAndPreservesTheThemeThroughReranking() {
        var first = TopKDecision.builder("a", "a").build();
        var second = TopKDecision.builder("b", "b").build();
        var theme = ThemedTopKResponse.newResponse("purchase-boots", List.of(first, second), Map.of("title", "Boots"));
        var pending = new java.util.concurrent.CompletableFuture<SearchSuggestions>();
        var interactive = InteractiveSearchResponse.newResponse(theme, 5, List.of(), pending);
        assertEquals(theme, interactive.themedTopK().orElseThrow());
        var trimmed = interactive.withDecisions(List.of(second), FeatureStoreResponseContainer.empty(), Map.of());
        assertEquals("purchase-boots", trimmed.themedTopK().orElseThrow().getActionListId());
        assertEquals(trimmed.decisions(), trimmed.themedTopK().orElseThrow().decisions());
        assertEquals(5, trimmed.eligibleCount());
        assertFalse(trimmed.suggestions().isDone());
        var updated = trimmed.withDecisions(trimmed.decisions(), Map.of("title", "Rain boots"),
                trimmed.featureStoreResponseContainer(), Map.of("debug", "event"));
        assertEquals("Rain boots", updated.themedTopK().orElseThrow().getActionListMetadata().get("title"));
        assertEquals("Boots", trimmed.metadata().get("title"));
        assertEquals(Map.of("debug", "event"), updated.additionalProperties());
        var plain = InteractiveSearchResponse.newResponse(trimmed.decisions(), 5, List.of(), pending,
                trimmed.metadata(), FeatureStoreResponseContainer.empty(), Map.of());
        assertEquals(java.util.Optional.empty(), plain.themedTopK());
        assertNotEquals(trimmed, plain);
    }

    @Test
    void preservesOrderedShortlistsAndInferredValuesThroughJsonAndLateUpdates() throws Exception {
        var first = new SearchFilter.Value("a", "Alpha", 4, null);
        var second = new SearchFilter.Value("b", "Beta", 3, null);
        var initial = new SearchFilter("brands", "Brand", List.of(), List.of(first, second), null);
        var updated = new SearchFilter("brands", "Brand", List.of(), initial.values(), null, null,
                List.of(second, first), List.of(first));
        var mapper = new com.fasterxml.jackson.databind.ObjectMapper();
        assertEquals(updated, mapper.readValue(mapper.writeValueAsBytes(updated), SearchFilter.class));
        assertEquals(initial, mapper.readValue(mapper.writeValueAsBytes(initial), SearchFilter.class));
        var untouched = new SearchFilter("sort", "Sort", List.of(), List.of(), null);
        var completed = new SearchSuggestions(List.of(), Map.of(), List.of(updated));
        assertEquals(List.of(untouched, updated), completed.applyFilterUpdates(List.of(untouched, initial)));
        assertThrows(IllegalArgumentException.class, () -> completed.applyFilterUpdates(List.of(untouched)));
        assertThrows(IllegalArgumentException.class,
                () -> new SearchFilter("brands", "Brand", List.of(), List.of(first), null, null, List.of(second), List.of()));
        assertThrows(IllegalArgumentException.class, () -> new SearchSuggestions(List.of(), Map.of(), List.of(updated, updated)));
    }

    @Test
    void rejectsNullActionId() {
        IllegalArgumentException error = assertThrows(
                IllegalArgumentException.class,
                () -> TopKDecision.builder(null, "action").build());

        assertEquals("actionId cannot be null or blank", error.getMessage());
    }

    @Test
    void rejectsBlankActionId() {
        IllegalArgumentException error = assertThrows(
                IllegalArgumentException.class,
                () -> TopKDecision.builder(" ", "action").build());

        assertEquals("actionId cannot be null or blank", error.getMessage());
    }

    @Test
    void decisionMetadataKeepsConsumerValuesSeparateFromDiagnostics() {
        var metadata = new java.util.LinkedHashMap<String, Object>();
        metadata.put("price", 1299);
        metadata.put("voucher", Map.of("code", "SALE"));
        var decision = TopKDecision.builder("sku-1", "action")
                .withMetadata(metadata).withAdditionalProperties(Map.of("price", "debug-only")).build();
        metadata.put("price", 9999);

        assertEquals(Map.of("price", 1299, "voucher", Map.of("code", "SALE")), decision.metadata());
        assertEquals(Map.of("price", "debug-only"), decision.additionalProperties());
        assertNotEquals(decision, TopKDecision.builder("sku-1", "action")
                .withAdditionalProperties(decision.additionalProperties()).build());
        assertThrows(NullPointerException.class, () -> TopKDecision.builder("sku-1", "action")
                .withMetadata(null).build());
    }

    @Test
    void builderNormalizesNullActionListMetadata() {
        ThemedTopKResponse<String> response = ThemedTopKResponse
                .builder("featured", List.of(TopKDecision.builder("sku-1", "action").build()))
                .withActionListMetadata(null)
                .build();

        assertEquals(Map.of(), response.getActionListMetadata());
    }

    @Test
    void searchResponseRejectsAnEligibleCountBelowTheReturnedDecisions() {
        IllegalArgumentException error = assertThrows(
                IllegalArgumentException.class,
                () -> SearchResponse.newResponse(
                        List.of(TopKDecision.builder("sku-1", "action").build()),
                        0,
                        List.of(),
                        Map.of(),
                        FeatureStoreResponseContainer.empty(),
                        Map.of()));

        assertEquals("eligibleCount 0 is smaller than the 1 returned decisions", error.getMessage());
    }

    @Test
    void searchResponsePreservesFilterOrderAndRejectsDuplicateControls() {
        var first = new SearchFilter("brands", "Brand", List.of(), List.of(), null);
        var second = new SearchFilter("categories", "Category", List.of(), List.of(), null);
        var response = SearchResponse.newResponse(
                List.of(), 0, List.of(first, second), Map.of(), FeatureStoreResponseContainer.empty(), Map.of());
        assertEquals(List.of(first, second), response.filters());

        assertThrows(IllegalArgumentException.class, () -> SearchResponse.newResponse(
                List.of(), 0, List.of(first, first), Map.of(), FeatureStoreResponseContainer.empty(), Map.of()));
    }

    @Test
    void searchResponseMetadataIsAnOrderedConsumerContractSeparateFromAdditionalProperties() {
        var metadata = new java.util.LinkedHashMap<String, Object>();
        metadata.put("title", "Boots");
        metadata.put("notice", Map.of("severity", "info", "count", 3));
        var response = SearchResponse.newResponse(List.of(), 0, List.of(), metadata,
                FeatureStoreResponseContainer.empty(), Map.of("debug", 1));

        assertEquals(List.of("title", "notice"), List.copyOf(response.metadata().keySet()));
        assertEquals(Map.of("severity", "info", "count", 3), response.metadata().get("notice"));
        assertEquals(Map.of("debug", 1), response.additionalProperties());
        assertNotEquals(response, SearchResponse.newResponse(List.of(), 0, List.of(), Map.of(),
                FeatureStoreResponseContainer.empty(), Map.of("debug", 1)));
        assertThrows(NullPointerException.class, () -> SearchResponse.newResponse(List.of(), 0, List.of(), null,
                FeatureStoreResponseContainer.empty(), Map.of()));
    }

    @Test
    void interactiveSearchSuggestionsKeepClearingNullsAndSerializeCompleteAssignments() throws Exception {
        var assignments = new java.util.LinkedHashMap<String, Object>();
        assignments.put("query", "boots");
        assignments.put("sort", "RELEVANCE");
        assignments.put("categories", List.of());
        assignments.put("min_price", null);
        var suggestion = new SearchSuggestion("Boots", null, assignments, 3);
        var pending = new java.util.concurrent.CompletableFuture<SearchSuggestions>();
        var response = InteractiveSearchResponse.newResponse(
                List.of(), 0, List.of(), pending, Map.of(), FeatureStoreResponseContainer.empty(), Map.of());
        response.suggestions().cancel(true);
        assertFalse(pending.isDone(), "a consumer cancelling its copy must not cancel the algorithm's work");
        pending.complete(new SearchSuggestions(List.of(suggestion), Map.of("source", "test")));
        assertEquals(List.of(suggestion), response.suggestions().join().suggestions());
        assertNotEquals(SearchResponse.newResponse(List.of(), 0, List.of(), Map.of(),
                FeatureStoreResponseContainer.empty(), Map.of()), InteractiveSearchResponse.newResponse(List.of(), 0,
                List.of(), new java.util.concurrent.CompletableFuture<>(), Map.of(),
                FeatureStoreResponseContainer.empty(), Map.of()));
        assertEquals("{\"label\":\"Boots\",\"assignments\":{\"query\":\"boots\",\"sort\":\"RELEVANCE\",\"categories\":[],\"min_price\":null},\"count\":3}",
                new com.fasterxml.jackson.databind.ObjectMapper().writeValueAsString(suggestion));
        var filter = new SearchSuggestion("Brand: Example Brand A", null, assignments, 3, SearchSuggestion.Placement.FILTER);
        var mapper = new com.fasterxml.jackson.databind.ObjectMapper();
        assertEquals("filter", mapper.readTree(mapper.writeValueAsString(filter)).get("placement").asText());
        assertEquals(SearchSuggestion.Placement.FILTER,
                mapper.readValue(mapper.writeValueAsString(filter), SearchSuggestion.class).placement());

        assertThrows(IllegalArgumentException.class,
                () -> new SearchSuggestions(List.of(suggestion, suggestion), Map.of()));
        assertThrows(IllegalArgumentException.class,
                () -> new SearchSuggestion("Nothing", null, Map.of(), null));
        assertThrows(IllegalArgumentException.class,
                () -> new SearchSuggestion("Negative", null, Map.of("brands", List.of()), -1));
    }

    @Test
    void searchFilterValuesAreUniqueWithinTheirDeclaredGroup() {
        var shoes = new SearchFilter.Group("shoes", "Shoes");
        var tops = new SearchFilter.Group("tops", "Tops");
        var sizes = new SearchFilter("sizes", "Size", List.of(shoes, tops), List.of(
                new SearchFilter.Value("38", "38", 3, "shoes"), new SearchFilter.Value("38", "38", 1, "tops")), null);
        assertEquals(2, sizes.values().size());

        assertThrows(IllegalArgumentException.class, () -> new SearchFilter("sizes", "Size", List.of(shoes),
                List.of(new SearchFilter.Value("38", "38", 3, "shoes"), new SearchFilter.Value("38", "38", 1, "shoes")), null));
        assertThrows(IllegalArgumentException.class, () -> new SearchFilter("sizes", "Size", List.of(shoes),
                List.of(new SearchFilter.Value("M", "M", 3, "tops")), null));
        assertThrows(IllegalArgumentException.class, () -> new SearchFilter("sizes", "Size", List.of(shoes),
                List.of(new SearchFilter.Value("M", "M", 3, null)), null));
        assertThrows(IllegalArgumentException.class, () -> new SearchFilter("brands", "Brand", List.of(),
                List.of(new SearchFilter.Value("BRAND_A", "Example Brand A", 3, "shoes")), null));
        assertThrows(IllegalArgumentException.class, () -> new SearchFilter("sizes", "Size", List.of(shoes, shoes),
                List.of(), null));
    }

    @Test
    void searchTreeRequiresOrderedParentsUniqueNodesAndKnownFocus() throws Exception {
        var parent = new SearchFilter.Node("100", "Shoes", 7, null);
        var child = new SearchFilter.Node("110", "Trainers", 3, "100");
        var tree = new SearchFilter.Tree(List.of(parent, child), List.of("110"));
        var filter = new SearchFilter("categories", "Category", List.of(), List.of(), tree);
        var mapper = new com.fasterxml.jackson.databind.ObjectMapper();
        assertEquals(filter, mapper.readValue(mapper.writeValueAsBytes(filter), SearchFilter.class));
        assertThrows(IllegalArgumentException.class,
                () -> new SearchFilter.Tree(List.of(child, parent), List.of()));
        assertThrows(IllegalArgumentException.class,
                () -> new SearchFilter.Tree(List.of(parent, parent), List.of()));
        assertThrows(IllegalArgumentException.class,
                () -> new SearchFilter.Tree(List.of(parent), List.of("110")));
        assertThrows(IllegalArgumentException.class,
                () -> new SearchFilter("categories", "Category", List.of(new SearchFilter.Group("g", "Group")),
                        List.of(), tree));
    }
}
