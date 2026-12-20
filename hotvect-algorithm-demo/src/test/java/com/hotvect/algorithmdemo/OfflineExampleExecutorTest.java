package com.hotvect.algorithmdemo;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.google.common.reflect.TypeToken;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmInstance;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;
import com.hotvect.api.algorithms.Algorithm;
import com.hotvect.api.algorithms.InteractiveSearch;
import com.hotvect.api.algorithms.Ranker;
import com.hotvect.api.algorithms.Search;
import com.hotvect.api.algorithms.MultiThemedTopK;
import com.hotvect.api.algorithms.TopK;
import com.hotvect.api.codec.common.ExampleDecoder;
import com.hotvect.api.data.AvailableAction;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.data.ranking.OfflineRankingRequest;
import com.hotvect.api.data.ranking.RankingDecision;
import com.hotvect.api.data.ranking.RankingExample;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.ranking.RankingResponse;
import com.hotvect.api.data.topk.InteractiveSearchResponse;
import com.hotvect.api.data.topk.MultiThemedTopKResponse;
import com.hotvect.api.data.topk.OfflineTopKRequest;
import com.hotvect.api.data.topk.SearchFilter;
import com.hotvect.api.data.topk.SearchResponse;
import com.hotvect.api.data.topk.SearchSuggestion;
import com.hotvect.api.data.topk.SearchSuggestions;
import com.hotvect.api.data.topk.ThemedTopKResponse;
import com.hotvect.api.data.topk.TopKDecision;
import com.hotvect.api.data.topk.TopKExample;
import com.hotvect.api.data.topk.TopKRequest;
import com.hotvect.api.data.topk.TopKResponse;
import com.hotvect.api.transformation.Computing;
import com.hotvect.serve.ContractViolationException;
import com.hotvect.serve.SelectedRuntime;
import org.junit.jupiter.api.Test;

import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.Optional;
import java.util.function.Function;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;

class OfflineExampleExecutorTest {
    private static final AlgorithmId ALGORITHM_ID = new AlgorithmId("test-algorithm", "1.2.3");
    private static final String PARAMETER_ID = "parameter-2026-05-02";
    private static final Instant RAN_AT = Instant.parse("2026-05-02T10:15:30Z");

    @Test
    void runsRankerExamplesAndProjectsActionMetadata() throws Exception {
        SelectedRuntime selected = selectedRuntime(
                new TestRankerAlgorithm(),
                TestRankerDecoderFactory.class);
        OfflineExampleExecutor executor = new OfflineExampleExecutor(
                _ignored -> selected,
                actionMetadata("ranked-1", "Ranked candidate", "https://example/ranked-1.jpg"));

        JsonNode root = executor.runExample(
                JsonNodeFactory.instance.objectNode(),
                null,
                null);
        JsonNode decision = root.get("decisions").get(0);

        assertEquals("ranked-1", decision.get("action_id").asText());
        assertEquals("Ranked candidate", decision.get("action_name").asText());
        assertEquals("https://example/ranked-1.jpg", decision.get("action_image_url").asText());
        assertEquals(1, decision.get("additional_properties").get("rerank_rank").asInt());
        assertEquals("Debug ranker title", decision.get("additional_properties").get("action_name").asText());
        assertEquals(selected.identity().value(), root.get("algorithm_runtime_id").asText());

        JsonNode withoutMetadata = new OfflineExampleExecutor(_ignored -> selected, ActionMetadataLookup.empty())
                .runExample(JsonNodeFactory.instance.objectNode(), null, null).get("decisions").get(0);
        assertTrue(withoutMetadata.get("action_name").isNull());
        assertTrue(withoutMetadata.get("action_image_url").isNull());
    }

    @Test
    void runsTopKExamplesAndProjectsActionMetadata() throws Exception {
        SelectedRuntime selected = selectedRuntime(
                new TestTopKAlgorithm(),
                TestTopKDecoderFactory.class);
        OfflineExampleExecutor executor = new OfflineExampleExecutor(
                _ignored -> selected,
                actionMetadata("topk-1", "TopK candidate", "https://example/topk-1.jpg"));

        JsonNode root = executor.runExample(
                JsonNodeFactory.instance.objectNode(),
                null,
                null);
        JsonNode decision = root.get("decisions").get(0);

        assertEquals("topk-1", decision.get("action_id").asText());
        assertEquals("TopK candidate", decision.get("action_name").asText());
        assertEquals("https://example/topk-1.jpg", decision.get("action_image_url").asText());
        assertEquals(1, decision.get("additional_properties").get("semantic_rank").asInt());
        assertEquals("Debug TopK title", decision.get("additional_properties").get("action_name").asText());

        JsonNode withoutMetadata = new OfflineExampleExecutor(_ignored -> selected, ActionMetadataLookup.empty())
                .runExample(JsonNodeFactory.instance.objectNode(), null, null).get("decisions").get(0);
        assertTrue(withoutMetadata.get("action_name").isNull());
        assertTrue(withoutMetadata.get("action_image_url").isNull());
    }

    @Test
    void runsMultiThemedTopKExamplesAsThemesWithActionMetadata() throws Exception {
        SelectedRuntime selected = selectedRuntime(new TestMultiThemedTopKAlgorithm(), TestTopKDecoderFactory.class);
        OfflineExampleExecutor executor = new OfflineExampleExecutor(
                _ignored -> selected,
                actionMetadata("topk-1", "TopK candidate", "https://example/topk-1.jpg"));

        JsonNode root = executor.runExample(JsonNodeFactory.instance.objectNode(), null, null);

        assertEquals("multi_themed_topk", root.get("type").asText());
        assertFalse(root.has("decisions"));
        JsonNode theme = root.get("themes").get(1);
        assertEquals("second", theme.get("action_list_id").asText());
        assertEquals("Second", theme.get("action_list_metadata").get("title").asText());
        assertEquals("TopK candidate", theme.get("decisions").get(0).get("action_name").asText());
    }

    @Test
    void runsSearchExamplesWithTheirEligibleCountAndOrderedFilters() throws Exception {
        SelectedRuntime selected = selectedRuntime(new TestSearchAlgorithm(), TestTopKDecoderFactory.class);
        OfflineExampleExecutor executor = new OfflineExampleExecutor(_ignored -> selected, ActionMetadataLookup.empty());

        JsonNode root = executor.runExample(JsonNodeFactory.instance.objectNode(), null, null);

        assertEquals("search", root.get("type").asText());
        assertEquals(12, root.get("eligible_count").asInt());
        assertEquals("[{\"control_id\":\"brands\",\"label\":\"Brand\",\"groups\":[],\"values\":[{\"value\":\"b1\",\"label\":\"Brand 1\",\"count\":12}]}]",
                root.get("filters").toString());
        assertEquals("{\"title\":\"Brand 1\"}", root.get("metadata").toString());
        assertFalse(root.has("suggestions"));
        JsonNode decision = root.get("decisions").get(0);
        assertEquals("sku-1", decision.get("action_id").asText());
        assertEquals("Consumer title", decision.get("action_name").asText());
        assertEquals("https://example/sku-1.jpg", decision.get("action_image_url").asText());
        assertEquals(1299, decision.get("metadata").get("price").intValue());
        assertEquals("Premium", decision.get("metadata").get("action_label").asText());
        assertEquals("Debug title", decision.get("additional_properties").get("action_name").asText());
        assertFalse(decision.get("metadata").has("retrieval_rank"));
    }

    @Test
    void rejectsMalformedActionLabelsAtTheDemoBoundary() throws Exception {
        for (Object label : List.of(17, " ")) {
            SelectedRuntime selected = selectedRuntime(new TestSearchAlgorithm(label), TestTopKDecoderFactory.class);
            OfflineExampleExecutor executor = new OfflineExampleExecutor(_ignored -> selected, ActionMetadataLookup.empty());
            ContractViolationException error = assertThrows(ContractViolationException.class,
                    () -> executor.runExample(JsonNodeFactory.instance.objectNode(), null, null));
            assertEquals("Decision sku-1 metadata.action_label must be a nonblank string", error.getMessage());
        }
    }

    @Test
    void runsInteractiveSearchExamplesWithTheirSuggestions() throws Exception {
        SelectedRuntime selected = selectedRuntime(new TestInteractiveSearchAlgorithm(), TestTopKDecoderFactory.class);
        OfflineExampleExecutor executor = new OfflineExampleExecutor(_ignored -> selected, ActionMetadataLookup.empty());
        ObjectNode example = JsonNodeFactory.instance.objectNode();
        example.putObject("shared").putArray("brands");

        JsonNode root = executor.runExample(example, null, null);

        assertEquals("interactive_search", root.get("type").asText());
        assertEquals("brand-1", root.get("action_list_id").asText());
        assertEquals(12, root.get("eligible_count").asInt());
        assertEquals("[{\"label\":\"Brand 1\",\"assignments\":{\"brands\":[\"b1\"]},\"count\":12}]",
                root.get("suggestions").toString());
        assertEquals("{\"source\":\"test\"}", root.get("suggestion_additional_properties").toString());
    }

    @Test
    void executeReturnsResultsBeforeSuggestionsComplete() throws Exception {
        CompletableFuture<SearchSuggestions> pending = new CompletableFuture<>();
        SelectedRuntime selected =
                selectedRuntime(new TestInteractiveSearchAlgorithm(pending), TestTopKDecoderFactory.class);
        OfflineExampleExecutor executor = new OfflineExampleExecutor(_ignored -> selected, ActionMetadataLookup.empty());
        ObjectNode example = JsonNodeFactory.instance.objectNode();
        example.putObject("shared").putArray("brands");

        OfflineExampleExecutor.Execution execution = executor.execute(example, null, null);

        assertEquals(12, execution.response().get("eligible_count").asInt());
        assertFalse(execution.response().has("suggestions"));
        assertFalse(execution.suggestionsOrNull().isDone());
        pending.completeExceptionally(new IllegalStateException("Decisions timed out"));
        assertEquals("Decisions timed out", assertThrows(IllegalStateException.class,
                () -> OfflineExampleExecutor.awaitSuggestions(execution.suggestionsOrNull())).getMessage());
    }

    @Test
    void publishesCompletedFilterShortlistsInStreamingAndSynchronousResults() throws Exception {
        var pending = new CompletableFuture<SearchSuggestions>();
        SelectedRuntime selected = selectedRuntime(new TestInteractiveSearchAlgorithm(pending), TestTopKDecoderFactory.class);
        var executor = new OfflineExampleExecutor(_ignored -> selected, ActionMetadataLookup.empty());
        var example = JsonNodeFactory.instance.objectNode();
        example.putObject("shared").putArray("brands");
        var execution = executor.execute(example, null, null);
        assertFalse(execution.response().path("filters").get(0).has("shortlist_values"));
        var value = new SearchFilter.Value("b1", "Brand 1", 12, null);
        var updated = new SearchFilter("brands", "Brand", List.of(), List.of(value), null, null, List.of(value), null);
        pending.complete(new SearchSuggestions(List.of(), Map.of(), List.of(updated)));
        var completed = OfflineExampleExecutor.awaitSuggestions(execution.suggestionsOrNull());
        assertEquals("b1", completed.path("filters").get(0).path("shortlist_values").get(0).path("value").asText());
        assertEquals(completed.path("filters"), executor.runExample(example, null, null).path("filters"));
    }

    @Test
    void searchSuggestionsAssignACompleteNewSearch() {
        var query = new RequestControl("query", "Query", RequestControl.Type.TEXT,
                "/shared/query", List.of(), 1, RequestControl.Placement.PRIMARY);
        var k = new RequestControl("k", "Results", RequestControl.Type.INTEGER,
                "/k", List.of(), 1, RequestControl.Placement.ADVANCED);
        var categories = new RequestControl("categories", "Category", RequestControl.Type.INTEGER_LIST,
                "/shared/categories", List.of(), 1, RequestControl.Placement.FILTER);
        var lower = new RequestControl("min_price", "Price", RequestControl.Type.INTEGER,
                "/shared/min_price", List.of(), 100, RequestControl.Placement.FILTER,
                new RequestControl.RangeBinding("max_price", null));
        var upper = new RequestControl("max_price", "Maximum price", RequestControl.Type.INTEGER,
                "/shared/max_price", List.of(), 100, RequestControl.Placement.FILTER);
        var controls = List.of(query, k, categories, lower, upper);
        ObjectNode example = JsonNodeFactory.instance.objectNode().put("k", 20);
        example.putObject("shared").put("query", "coat").put("min_price", 5000).putNull("max_price")
                .putArray("categories").add(110);
        var pivotAssignments = new java.util.LinkedHashMap<String, Object>();
        pivotAssignments.put("query", "ankle boots");
        pivotAssignments.put("categories", List.of(240));
        pivotAssignments.put("min_price", null);
        pivotAssignments.put("max_price", null);

        var relaxedAssignments = new java.util.LinkedHashMap<>(pivotAssignments);
        relaxedAssignments.put("query", "coat");
        relaxedAssignments.put("categories", List.of(100));
        relaxedAssignments.put("min_price", 5000);
        DemoWorkflow.validateSearchSuggestions(List.of(
                new SearchSuggestion("All coats", null, relaxedAssignments, 40),
                new SearchSuggestion("Ankle boots", "Goes with coats", pivotAssignments, 12)), controls, example);

        assertEquals("Interactive Search suggestion New search must assign every primary and filter control; missing [categories, min_price, max_price]",
                assertThrows(IllegalArgumentException.class, () -> DemoWorkflow.validateSearchSuggestions(List.of(
                        new SearchSuggestion("New search", null,
                                Map.of("query", "boots"), null)), controls, example)).getMessage());
        assertEquals("Interactive Search suggestion Boots must assign every primary and filter control; missing [min_price, max_price]",
                assertThrows(IllegalArgumentException.class, () -> DemoWorkflow.validateSearchSuggestions(List.of(
                        new SearchSuggestion("Boots", null,
                                Map.of("query", "boots", "categories", List.of()), null)), controls, example)).getMessage());
        var withK = new java.util.LinkedHashMap<>(pivotAssignments);
        withK.put("k", 5);
        assertThrows(IllegalArgumentException.class, () -> DemoWorkflow.validateSearchSuggestions(List.of(
                new SearchSuggestion("Boots", null, withK, null)), controls, example));
        var invalidCategory = new java.util.LinkedHashMap<>(pivotAssignments);
        invalidCategory.put("categories", List.of("coats"));
        assertThrows(IllegalArgumentException.class, () -> DemoWorkflow.validateSearchSuggestions(List.of(
                new SearchSuggestion("Text category", null, invalidCategory, null)), controls, example));
        var invertedPrice = new java.util.LinkedHashMap<>(relaxedAssignments);
        invertedPrice.put("min_price", 5000);
        invertedPrice.put("max_price", 1000);
        assertEquals("Interactive Search suggestion Inverted price assigns an invalid value: Price lower bound must not exceed its upper bound",
                assertThrows(IllegalArgumentException.class, () -> DemoWorkflow.validateSearchSuggestions(List.of(
                        new SearchSuggestion("Inverted price", null, invertedPrice, null)), controls, example)).getMessage());
    }

    @Test
    void searchFilterResponseMustRetainSelectedValues() {
        var control = new RequestControl("brands", "Brand", RequestControl.Type.STRING_LIST,
                "/shared/filters/brands", List.of(), 1, RequestControl.Placement.FILTER);
        ObjectNode example = JsonNodeFactory.instance.objectNode();
        example.putObject("shared").putObject("filters").putArray("brands").add("BRAND_A");
        var filter = new SearchFilter("brands", "Brand", List.of(), List.of(new SearchFilter.Value("BRAND_A", "Example Brand A", 4, null)), null);

        DemoWorkflow.validateSearchFilters(List.of(filter), List.of(control), example);

        IllegalArgumentException error = assertThrows(IllegalArgumentException.class,
                () -> DemoWorkflow.validateSearchFilters(List.of(), List.of(control), example));
        assertEquals("Search response omitted active filter control brands", error.getMessage());
    }

    @Test
    void singleSelectCanExposeOneInferredDeclaredOption() {
        var control = new RequestControl("choice", "Choice", RequestControl.Type.SINGLE_SELECT,
                "/shared/choice", List.of(new RequestControl.Option("auto", "Automatic"),
                        new RequestControl.Option("one", "One")), 1, RequestControl.Placement.FILTER);
        ObjectNode example = JsonNodeFactory.instance.objectNode();
        example.putObject("shared").put("choice", "auto");
        var inferred = new SearchFilter.Value("one", "One", 3, null);
        DemoWorkflow.validateSearchFilters(List.of(new SearchFilter("choice", "Choice", List.of(), List.of(),
                null, null, List.of(), List.of(inferred))), List.of(control), example);
        assertThrows(IllegalArgumentException.class, () -> DemoWorkflow.validateSearchFilters(
                List.of(new SearchFilter("choice", "Choice", List.of(), List.of(), null, null, List.of(),
                        List.of(new SearchFilter.Value("other", "Other", 1, null)))), List.of(control), example));
        assertThrows(IllegalArgumentException.class, () -> DemoWorkflow.validateSearchFilters(
                List.of(new SearchFilter("choice", "Choice", List.of(), List.of(), null, null, List.of(),
                        List.of(inferred, new SearchFilter.Value("auto", "Automatic", 1, null)))),
                List.of(control), example));
    }

    @Test
    void keyedSearchFilterMustRetainSelectedValuesInTheirGroup() {
        var control = new RequestControl("sizes", "Size", RequestControl.Type.KEYED_STRING_LIST,
                "/shared/filters/sizes", List.of(), 1, RequestControl.Placement.FILTER);
        ObjectNode example = JsonNodeFactory.instance.objectNode();
        ObjectNode shoes = example.putObject("shared").putObject("filters").putArray("sizes").addObject();
        shoes.put("key", "shoes");
        shoes.putArray("value").add("38");
        var groups = List.of(new SearchFilter.Group("shoes", "Shoes"), new SearchFilter.Group("tops", "Tops"));

        DemoWorkflow.validateSearchFilters(List.of(new SearchFilter("sizes", "Size", groups,
                List.of(new SearchFilter.Value("38", "38", 2, "shoes")), null)), List.of(control), example);

        IllegalArgumentException error = assertThrows(IllegalArgumentException.class,
                () -> DemoWorkflow.validateSearchFilters(List.of(new SearchFilter("sizes", "Size", groups,
                        List.of(new SearchFilter.Value("38", "38", 2, "tops")), null)), List.of(control), example));
        assertEquals("Search filter sizes omitted selected value 38 in group shoes", error.getMessage());
        assertThrows(IllegalArgumentException.class,
                () -> DemoWorkflow.validateSearchFilters(List.of(new SearchFilter("sizes", "Size", List.of(),
                        List.of(new SearchFilter.Value("38", "38", 2, null)), null)), List.of(control), example));
    }

    @Test
    void searchTreeMustEditAFlatListAndRetainItsSelections() {
        var control = new RequestControl("categories", "Category", RequestControl.Type.INTEGER_LIST,
                "/shared/categories", List.of(), 1, RequestControl.Placement.FILTER);
        ObjectNode example = JsonNodeFactory.instance.objectNode();
        example.putObject("shared").putArray("categories").add(110);
        var values = List.of(new SearchFilter.Value("110", "Trainers", 0, null));
        var root = new SearchFilter.Node("100", "Shoes", 3, null);
        var tree = new SearchFilter.Tree(List.of(root, new SearchFilter.Node("110", "Trainers", 0, "100")), List.of("110"));
        DemoWorkflow.validateSearchFilters(
                List.of(new SearchFilter("categories", "Category", List.of(), values, tree)), List.of(control), example);

        assertThrows(IllegalArgumentException.class, () -> DemoWorkflow.validateSearchFilters(
                List.of(new SearchFilter("categories", "Category", List.of(), values,
                        new SearchFilter.Tree(List.of(root), List.of()))), List.of(control), example));
        assertThrows(IllegalArgumentException.class, () -> DemoWorkflow.validateSearchFilters(
                List.of(new SearchFilter("categories", "Category", List.of(), values,
                        new SearchFilter.Tree(List.of(new SearchFilter.Node("not-an-integer", "Invalid", 0, null)), List.of()))),
                List.of(control), example));
        var numberControl = new RequestControl("categories", "Category", RequestControl.Type.INTEGER,
                "/shared/categories", List.of(), 1, RequestControl.Placement.FILTER);
        assertThrows(IllegalArgumentException.class, () -> DemoWorkflow.validateSearchFilters(
                List.of(new SearchFilter("categories", "Category", List.of(), List.of(), tree)),
                List.of(numberControl), example));
    }

    @Test
    void numericRangeIsOneFilterAndRetainsAnActiveUpperBound() {
        var lower = new RequestControl("lower", "Range", RequestControl.Type.INTEGER,
                "/low", List.of(), 100, RequestControl.Placement.FILTER,
                new RequestControl.RangeBinding("upper", null));
        var upper = new RequestControl("upper", "Maximum", RequestControl.Type.INTEGER,
                "/high", List.of(), 100, RequestControl.Placement.FILTER);
        var controls = List.of(lower, upper);
        ObjectNode example = JsonNodeFactory.instance.objectNode().putNull("low").put("high", 2000);
        var range = new SearchFilter.Range(List.of(new SearchFilter.Bucket(1000, 3000, 5)));
        var filter = new SearchFilter("lower", "Range", List.of(), List.of(), null, range);
        DemoWorkflow.validateSearchFilters(List.of(filter), controls, example);
        DemoWorkflow.validateSearchFilters(List.of(new SearchFilter("lower", "Range", List.of(), List.of(),
                null, new SearchFilter.Range(List.of()))), controls, example);
        assertThrows(IllegalArgumentException.class,
                () -> DemoWorkflow.validateSearchFilters(List.of(), controls, example));
        assertThrows(IllegalArgumentException.class, () -> DemoWorkflow.validateSearchFilters(
                List.of(new SearchFilter("lower", "Range", List.of(), List.of(), null)), controls, example));
        assertThrows(IllegalArgumentException.class, () -> DemoWorkflow.validateSearchFilters(
                List.of(filter, new SearchFilter("upper", "Maximum", List.of(), List.of(), null)), controls, example));
        var unpaired = new RequestControl("lower", "Range", RequestControl.Type.INTEGER,
                "/low", List.of(), 100, RequestControl.Placement.FILTER);
        assertThrows(IllegalArgumentException.class,
                () -> DemoWorkflow.validateSearchFilters(List.of(filter), List.of(unpaired, upper), example));
        assertThrows(IllegalArgumentException.class,
                () -> new SearchFilter.Range(List.of(new SearchFilter.Bucket(1, 2, 1),
                        new SearchFilter.Bucket(3, 4, 1))));
    }

    @Test
    void searchResponseMayOmitSingleSelectFilterLeftAtItsResetValue() {
        var control = new RequestControl("audience", "For", RequestControl.Type.SINGLE_SELECT, "/shared/audience",
                List.of(new RequestControl.Option("WOMEN", "Women")), 1, RequestControl.Placement.FILTER, null,
                List.of(), "AUTO", null);
        ObjectNode example = JsonNodeFactory.instance.objectNode();
        example.putObject("shared").put("audience", "AUTO");
        DemoWorkflow.validateSearchFilters(List.of(), List.of(control), example);

        ((ObjectNode) example.get("shared")).put("audience", "WOMEN");
        assertEquals("Search response omitted active filter control audience", assertThrows(
                IllegalArgumentException.class,
                () -> DemoWorkflow.validateSearchFilters(List.of(), List.of(control), example)).getMessage());
    }

    @Test
    void refinementControlsAreExposableFlatLists() {
        var control = new RequestControl("sports", "Sport", RequestControl.Type.STRING_LIST,
                "/shared/sports", List.of(), 1, RequestControl.Placement.REFINEMENT);
        ObjectNode example = JsonNodeFactory.instance.objectNode();
        example.putObject("shared").putArray("sports").add("football");
        var values = List.of(new SearchFilter.Value("football", "Football", 3, null));

        DemoWorkflow.validateSearchFilters(
                List.of(new SearchFilter("sports", "Sport", List.of(), values, null)), List.of(control), example);

        assertEquals("Search response omitted active filter control sports", assertThrows(IllegalArgumentException.class,
                () -> DemoWorkflow.validateSearchFilters(List.of(), List.of(control), example)).getMessage());
        assertEquals("Search refinement sports must be a flat list without groups or tree",
                assertThrows(IllegalArgumentException.class, () -> DemoWorkflow.validateSearchFilters(
                        List.of(new SearchFilter("sports", "Sport", List.of(new SearchFilter.Group("a", "A")),
                                List.of(new SearchFilter.Value("football", "Football", 3, "a")), null)),
                        List.of(control), example)).getMessage());
        assertThrows(IllegalArgumentException.class, () -> new RequestControl("sizes", "Size",
                RequestControl.Type.KEYED_STRING_LIST, "/shared/sizes", List.of(), 1, RequestControl.Placement.REFINEMENT));
    }

    private static ActionMetadataLookup actionMetadata(String id, String name, String imageUrl) {
        var lookup = mock(ActionMetadataLookup.class);
        when(lookup.getAllIfEnabled(List.of(id))).thenReturn(
                Map.of(id, new ActionMetadataLookup.ActionMetadata(id, name, imageUrl)));
        return lookup;
    }

    private static SelectedRuntime selectedRuntime(
            Algorithm algorithm,
            Class<? extends Function<Optional<JsonNode>, ExampleDecoder<?>>> decoderFactoryClass) {
        ObjectNode raw = JsonNodeFactory.instance.objectNode();
        raw.put("algorithm_name", ALGORITHM_ID.algorithmName());
        raw.put("algorithm_version", ALGORITHM_ID.algorithmVersion());
        raw.put("hyperparameter_version", "hp-v4");
        raw.put("decoder_factory_classname", decoderFactoryClass.getName());
        if (algorithm instanceof Search<?, ?>) {
            var controls = JsonNodeFactory.instance.arrayNode();
            controls.addObject().put("id", "brands").put("label", "Brand").put("type", "string_list")
                    .put("json_pointer", "/shared/brands").put("placement", "filter");
            raw.putObject("demo").set("request_controls", controls);
        }
        AlgorithmDefinition definition = new AlgorithmDefinition(
                raw,
                ALGORITHM_ID,
                Map.of(),
                null,
                decoderFactoryClass.getName(),
                null,
                null,
                null,
                null,
                null,
                Optional.empty(),
                Optional.empty(),
                Optional.empty(),
                Optional.empty(),
                Optional.empty());
        AlgorithmParameterMetadata parameterMetadata = new AlgorithmParameterMetadata(
                ALGORITHM_ID,
                PARAMETER_ID,
                RAN_AT,
                Optional.of(RAN_AT));
        AlgorithmInstance<?> instance = new AlgorithmInstance<>(
                definition,
                parameterMetadata,
                algorithm,
                new TypeToken<Algorithm>() {});
        return new SelectedRuntime(
                instance,
                AlgorithmRuntimeId.leaf(ParameterizedAlgorithmId.from(definition, parameterMetadata)),
                decoderFactoryClass.getClassLoader());
    }

    public static final class TestRankerDecoderFactory
            implements Function<Optional<JsonNode>, ExampleDecoder<?>> {
        @Override
        public ExampleDecoder<?> apply(Optional<JsonNode> ignored) {
            return input -> List.of(new RankingExample<>(
                    "rank-example-1",
                    OfflineRankingRequest.ofAvailableActions(
                            "rank-example-1",
                            "shared",
                            List.of(AvailableAction.of(
                                    "ranked-1",
                                    "raw-ranked-action",
                                    Map.of(
                                            "action_name", "Ranked candidate",
                                            "action_image_url", "https://example/ranked-1.jpg")))),
                    List.of()));
        }
    }

    public static final class TestRankerAlgorithm implements Algorithm, Ranker<String, String> {
        @Override
        public RankingResponse<String> rank(RankingRequest<String, String> request) {
            return RankingResponse.newResponse(
                    List.of(RankingDecision.builder(
                                    request.actions().getFirst().actionId(),
                                    0,
                                    request.actions().getFirst().action())
                            .withScore(1.0)
                            .withAdditionalProperties(Map.of("rerank_rank", 1, "action_name", "Debug ranker title",
                                    "action_image_url", "https://debug/ranked.jpg"))
                            .build()),
                    Map.of());
        }
    }

    public static final class TestTopKDecoderFactory
            implements Function<Optional<JsonNode>, ExampleDecoder<?>> {
        @Override
        public ExampleDecoder<?> apply(Optional<JsonNode> ignored) {
            return input -> List.of(new TopKExample<>(
                    "topk-example-1",
                    OfflineTopKRequest.newOfflineTopKRequest(
                            "topk-example-1",
                            RAN_AT,
                            "shared",
                            1),
                    List.of()));
        }
    }

    public static final class TestSearchAlgorithm implements Algorithm, Search<String, String> {
        private final Object actionLabel;

        public TestSearchAlgorithm() {
            this("Premium");
        }

        TestSearchAlgorithm(Object actionLabel) {
            this.actionLabel = actionLabel;
        }

        @Override
        public SearchResponse<String> search(TopKRequest<String> request) {
            return SearchResponse.newResponse(
                    List.of(TopKDecision.builder("sku-1", "sku-1").withScore(0.5)
                            .withMetadata(Map.of("price", 1299, "action_name", "Consumer title",
                                    "action_image_url", "https://example/sku-1.jpg", "action_label", actionLabel))
                            .withAdditionalProperties(Map.of("action_name", "Debug title", "retrieval_rank", 0))
                            .build()),
                    12,
                    List.of(new SearchFilter("brands", "Brand", List.of(),
                            List.of(new SearchFilter.Value("b1", "Brand 1", 12, null)), null)),
                    Map.of("title", "Brand 1"),
                    FeatureStoreResponseContainer.empty(),
                    Map.of());
        }
    }

    public static final class TestInteractiveSearchAlgorithm implements Algorithm, InteractiveSearch<String, String> {
        private final CompletableFuture<SearchSuggestions> suggestions;

        TestInteractiveSearchAlgorithm() {
            this(CompletableFuture.completedFuture(new SearchSuggestions(
                    List.of(new SearchSuggestion("Brand 1", null, Map.of("brands", List.of("b1")), 12)),
                    Map.of("source", "test"))));
        }

        TestInteractiveSearchAlgorithm(CompletableFuture<SearchSuggestions> suggestions) {
            this.suggestions = suggestions;
        }

        @Override
        public InteractiveSearchResponse<String> search(TopKRequest<String> request) {
            SearchResponse<String> search = new TestSearchAlgorithm().search(request);
            return InteractiveSearchResponse.newResponse(
                    ThemedTopKResponse.newResponse("brand-1", search.decisions(), search.metadata()),
                    search.eligibleCount(), search.filters(), suggestions);
        }
    }

    public static final class TestMultiThemedTopKAlgorithm
            implements MultiThemedTopK<String, com.hotvect.api.data.topk.AvailableAction<String>> {
        @Override
        public MultiThemedTopKResponse<com.hotvect.api.data.topk.AvailableAction<String>> apply(
                TopKRequest<String> request) {
            var decisions = new TestTopKAlgorithm().apply(request).decisions();
            return MultiThemedTopKResponse.newResponse(List.of(
                    ThemedTopKResponse.newResponse("first", decisions, Map.of("title", "First")),
                    ThemedTopKResponse.newResponse("second", decisions, Map.of("title", "Second"))));
        }
    }

    public static final class TestTopKAlgorithm implements Algorithm,
            TopK<String, com.hotvect.api.data.topk.AvailableAction<String>> {
        @Override
        public TopKResponse<com.hotvect.api.data.topk.AvailableAction<String>> apply(
                TopKRequest<String> request) {
            com.hotvect.api.data.topk.AvailableAction<String> action =
                    new com.hotvect.api.data.topk.AvailableAction<>(
                            "topk-1",
                            Computing.builder("raw-topk-action").build(),
                            Map.of(
                                    "action_name", "TopK candidate",
                                    "action_image_url", "https://example/topk-1.jpg"));
            return TopKResponse.newResponse(
                    List.of(TopKDecision.builder("topk-1", action)
                            .withScore(0.9)
                            .withAdditionalProperties(Map.of("semantic_rank", 1, "action_name", "Debug TopK title",
                                    "action_image_url", "https://debug/topk.jpg"))
                            .build()),
                    Map.of());
        }
    }
}
