package com.hotvect.algorithmdemo;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.google.common.reflect.TypeToken;
import com.hotvect.api.algodefinition.AlgorithmInstance;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;
import com.hotvect.api.algorithms.InteractiveSearch;
import com.hotvect.api.algorithms.Ranker;
import com.hotvect.api.algorithms.Search;
import com.hotvect.api.codec.common.ExampleDecoder;
import com.hotvect.api.data.AvailableAction;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.data.ranking.OfflineRankingRequest;
import com.hotvect.api.data.ranking.RankingDecision;
import com.hotvect.api.data.ranking.RankingExample;
import com.hotvect.api.data.ranking.RankingOutcome;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.ranking.RankingResponse;
import com.hotvect.api.data.topk.InteractiveSearchResponse;
import com.hotvect.api.data.topk.OfflineTopKRequest;
import com.hotvect.api.data.topk.SearchFilter;
import com.hotvect.api.data.topk.SearchResponse;
import com.hotvect.api.data.topk.SearchSuggestions;
import com.hotvect.api.data.topk.TopKDecision;
import com.hotvect.api.data.topk.TopKExample;
import com.hotvect.api.data.topk.TopKOutcome;
import com.hotvect.serve.ContractViolationException;
import com.hotvect.serve.SelectedRuntime;
import com.hotvect.serve.ServeApplication;
import com.hotvect.utils.AlgorithmDefinitionReader;
import jakarta.servlet.http.HttpServletRequest;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.test.web.servlet.MockMvc;
import org.springframework.test.web.servlet.setup.MockMvcBuilders;

import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.TimeUnit;
import java.util.function.Function;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.nullable;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.when;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.get;
import static org.springframework.test.web.servlet.request.MockMvcRequestBuilders.post;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.jsonPath;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.content;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.header;
import static org.springframework.test.web.servlet.result.MockMvcResultMatchers.status;

class DemoUiExtensionTest {
    private static final ObjectMapper OM = new ObjectMapper();
    @TempDir Path temp;
    private DemoUiExtension extension;
    private MockMvc mvc;
    private ObjectNode originalPayload;
    private ObjectNode originalExample;
    private final List<JsonNode> executedPayloads = new ArrayList<>();
    private String runtimeId;
    private SelectedRuntime selected;
    private Ranker<JsonNode, String> ranker;
    private ServeApplication app;
    private Path examples;

    @BeforeEach
    @SuppressWarnings("unchecked")
    void setUp() throws Exception {
        originalPayload = (ObjectNode) OM.readTree("""
                {"customer_number":"customer-1",
                 "request_features":{"query":{"query_string":"original","language":"en"}},
                 "items":["one","two"]}
                """);
        originalExample = OM.createObjectNode().put("example_id", "example-1");
        originalExample.putObject("features").putObject("shared_features")
                .put("data", originalPayload.toString());
        originalExample.put("debug", """
                {"slot_assignments":{"search":{"variant_id":"7","algorithm":{
                "hyperparameterized_algorithm_id":{"algorithm_id":{
                "algorithm_name":"example-search-ranker","algorithm_version":"2.3.0"}},
                "parameter_id":"2000-10-27-aaaaaaaa"}}}}
                """);
        examples = Files.createDirectory(temp.resolve("examples"));
        Files.writeString(examples.resolve("example.json"), originalExample.toString());

        var definitionJson = OM.createObjectNode()
                .put("algorithm_name", "test-ranker")
                .put("algorithm_version", "1.0.0")
                .put("algorithm_factory_classname", "test.UnusedRankerFactory")
                .put("decoder_factory_classname", EmbeddedJsonDecoderFactory.class.getName());
        definitionJson.putObject("demo").putArray("request_controls")
                .addObject().put("id", "query").put("label", "Query").put("type", "text")
                .put("json_pointer", "/features/shared_features/data__json/request_features/query/query_string")
                .put("placement", "primary");
        var definition = new AlgorithmDefinitionReader().parse(definitionJson);
        ranker = mock(Ranker.class);
        when(ranker.rank(any())).thenAnswer(invocation -> {
            RankingRequest<JsonNode, String> request = invocation.getArgument(0);
            executedPayloads.add(request.shared());
            String query = request.shared().at("/request_features/query/query_string").asText();
            return RankingResponse.newResponse(List.of(RankingDecision.builder(query, 0, query).build()));
        });
        selected = new SelectedRuntime(
                new AlgorithmInstance<>(definition, null, ranker, new TypeToken<Ranker<JsonNode, String>>() {}),
                AlgorithmRuntimeId.leaf(ParameterizedAlgorithmId.from(definition, null)),
                getClass().getClassLoader());
        runtimeId = selected.identity().value();
        app = mock(ServeApplication.class);
        when(app.selectRuntime(nullable(String.class))).thenReturn(selected);
        when(app.runtimes()).thenReturn(List.of(selected));
        when(app.buildMetadata()).thenReturn(OM.createObjectNode()
                .put("algorithm_runtime_id", selected.identity().value()));
        when(app.readRequestBodyBytes(any())).thenAnswer(invocation ->
                ((HttpServletRequest) invocation.getArgument(0)).getInputStream().readAllBytes());

        startExtension();
    }

    private void startExtension() throws Exception {
        startExtension(null);
    }

    private void startExtension(String uiStartQuery) throws Exception {
        if (extension != null) {
            extension.close();
        }
        Options options = new Options();
        options.ui = true;
        options.sourcePath = examples.toFile();
        options.demoSqlitePath = temp.resolve("demo.db").toFile();
        options.slotAssignmentsJsonPath = ".debug__json.slot_assignments";
        options.uiStartQuery = uiStartQuery;
        extension = new DemoUiExtension(options);
        extension.initialize(app);
        mvc = MockMvcBuilders.standaloneSetup(extension).build();
    }

    @Test
    void startingStateRedirectsOnlyTheBareUiAndPreservesExplicitLinks() throws Exception {
        String query = "example=0&compare_example=0&control=query%3Dcoat";
        startExtension(query);
        mvc.perform(get("/")).andExpect(status().isFound())
                .andExpect(header().string("Location", "/?" + query))
                .andExpect(header().string("Cache-Control", "no-store"));
        mvc.perform(get("/").queryParam("example", "0")).andExpect(status().isOk())
                .andExpect(header().string("Cache-Control", "no-store"));
        startExtension();
        mvc.perform(get("/")).andExpect(status().isOk());
    }

    @ParameterizedTest
    @ValueSource(strings = {"", "?example=0", "example=0#fragment", "example=0\r\nLocation: /other"})
    void rejectsInvalidUiStartingQuery(String query) {
        Options options = new Options();
        options.ui = true;
        options.sourcePath = examples.toFile();
        options.uiStartQuery = query;
        assertThrows(IllegalArgumentException.class, () -> new DemoUiExtension(options));
    }

    @AfterEach
    void tearDown() {
        if (extension != null) {
            extension.close();
        }
    }

    @Test
    void browserAndCliControlsProduceTheSameExecutedRequest() throws Exception {
        startExtension();
        ObjectNode request = OM.createObjectNode();
        request.set("example_json", originalExample);
        request.putArray("controls").add("query=shoes");
        var result = mvc.perform(post("/api/demo/controls").contentType("application/json").content(request.toString()))
                .andExpect(status().isOk()).andReturn();
        JsonNode edited = OM.readTree(result.getResponse().getContentAsString());
        assertEquals("shoes", edited.at("/values/query").asText());
        ObjectNode compare = OM.createObjectNode().put("example_index", 0);
        compare.set("controls", request.get("controls"));
        mvc.perform(post("/api/demo/compare").contentType("application/json").content(compare.toString()))
                .andExpect(status().isOk());
        assertTrue(executedPayloads.stream().anyMatch(payload -> payload.at("/request_features/query/query_string").asText().equals("shoes")));
        assertEquals("en", executedPayloads.getLast().at("/request_features/query/language").asText());
    }


    @ParameterizedTest
    @ValueSource(strings = {"null", "[null]", "[123]", "[true]", "{}", "42", "\"query=shoes\""})
    void malformedControlListsAreBadRequestsAcrossEndpoints(String controls) throws Exception {
        for (String endpoint : List.of("controls", "run", "predict", "compare")) {
            ObjectNode request = OM.createObjectNode().put("example_index", 0);
            request.set("example_json", originalExample);
            request.set("controls", OM.readTree(controls));
            mvc.perform(post("/api/demo/" + endpoint).contentType("application/json").content(request.toString()))
                    .andExpect(status().isBadRequest());
        }
        assertTrue(executedPayloads.isEmpty());
    }

    @Test
    void metadataDescribesTheWorkflowOfTheLoadedRuntimes() {
        ObjectNode metadata = OM.createObjectNode();
        extension.addMetadata(metadata);

        assertEquals("ranker", metadata.at("/workflow/algorithm_type").asText());
        assertEquals(1, metadata.at("/workflow/request_controls").size());
    }

    @Test
    void runtimesWithDifferentSharedRequestControlsCannotShareOneDemo() throws Exception {
        var definition = new AlgorithmDefinitionReader().parse(OM.readTree("""
                {"algorithm_name":"test-ranker", "algorithm_version":"2.0.0",
                 "algorithm_factory_classname":"test.UnusedRankerFactory",
                 "demo":{"request_controls":[{"id":"query", "label":"Query", "type":"text",
                   "json_pointer":"/shared/query", "placement":"primary"}]}}
                """));
        var other = new SelectedRuntime(
                new AlgorithmInstance<>(definition, null, ranker,
                        new TypeToken<Ranker<JsonNode, String>>() {}),
                AlgorithmRuntimeId.leaf(ParameterizedAlgorithmId.from(definition, null)),
                getClass().getClassLoader());
        when(app.runtimes()).thenReturn(List.of(selected, other));

        IllegalArgumentException failure = assertThrows(IllegalArgumentException.class, () -> startExtension());
        assertTrue(failure.getMessage().startsWith("Demo runtimes must share one algorithm type and shared request_controls"));
    }

    @Test
    void searchRuntimesDeclareAndValidateTheirOwnFilterControls() throws Exception {
        List<String> views = startSearchComparison();
        ObjectNode metadata = app.buildMetadata().deepCopy();
        extension.addMetadata(metadata);
        assertEquals("filter", metadata.at("/runtimes/0/workflow/request_controls/1/placement").asText());
        assertEquals("refinement", metadata.at("/runtimes/1/workflow/request_controls/1/placement").asText());

        ObjectNode request = OM.createObjectNode().put("algorithm_runtime_id", views.get(1));
        request.set("example_json", originalExample);
        request.putArray("controls").add("choices=[\"two\"]");
        mvc.perform(post("/api/demo/controls").contentType("application/json").content(request.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.values.choices[0]").value("two"));
        request.put("algorithm_runtime_id", views.get(0));
        mvc.perform(post("/api/demo/controls").contentType("application/json").content(request.toString()))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.error.message").value("Unknown request control: choices"));
    }

    @Test
    void comparisonAppliesSharedInputAndEachViewsFiltersWithoutChangingTheExample() throws Exception {
        List<String> views = startSearchComparison();
        ObjectNode request = OM.createObjectNode().put("example_index", 0);
        request.putArray("view_ids").add(views.get(0)).add(views.get(1));
        request.putArray("controls").add("query=shoes");
        ObjectNode viewControls = request.putObject("view_controls");
        viewControls.putArray(views.get(0)).add("items=[\"one\"]");
        viewControls.putArray(views.get(1)).add("choices=[\"two\"]");
        mvc.perform(post("/api/demo/compare").contentType("application/json").content(request.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.runs[0].decisions[0].action_id").value("shoes:one"))
                .andExpect(jsonPath("$.runs[1].decisions[0].action_id").value("shoes:two"))
                .andExpect(jsonPath("$.runs[0].filters[0].control_id").value("items"))
                .andExpect(jsonPath("$.runs[1].filters[0].control_id").value("choices"))
                .andExpect(jsonPath("$.input_changes.algorithm_runtime_id").value(views.get(0)));

        request.remove("controls");
        request.remove("view_controls");
        mvc.perform(post("/api/demo/compare").contentType("application/json").content(request.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.runs[0].eligible_count").value(2))
                .andExpect(jsonPath("$.runs[1].eligible_count").value(2))
                .andExpect(jsonPath("$.runs[0].decisions[0].action_id").value("original:one"))
                .andExpect(jsonPath("$.runs[1].decisions[1].action_id").value("original:two"))
                .andExpect(jsonPath("$.input_changes").doesNotExist());
    }

    @Test
    void viewControlsRejectSharedControlsForeignControlsAndUnselectedViews() throws Exception {
        List<String> views = startSearchComparison();
        ObjectNode request = OM.createObjectNode().put("example_index", 0);
        request.putArray("view_ids").add(views.get(0));
        for (String edit : List.of("query=private", "choices=[\"two\"]", "items=invalid")) {
            request.putObject("view_controls").putArray(views.get(0)).add(edit);
            mvc.perform(post("/api/demo/compare").contentType("application/json").content(request.toString()))
                    .andExpect(status().isBadRequest());
        }
        for (String view : List.of("unknown", "online.impression", views.get(1))) {
            request.putObject("view_controls").putArray(view).add("items=[]");
            mvc.perform(post("/api/demo/compare").contentType("application/json").content(request.toString()))
                    .andExpect(status().isBadRequest())
                    .andExpect(jsonPath("$.error.message").value("view_controls must name a selected algorithm view"));
        }
        assertTrue(executedPayloads.isEmpty());
    }

    @Test
    void recordedReferenceAndFilteredLiveViewDoNotShareAnEditedExecution() throws Exception {
        List<String> views = startSearchComparison();
        ObjectNode request = OM.createObjectNode();
        request.set("example_json", originalExample.deepCopy().put("recorded_rank", 0));
        request.putArray("view_ids").add("online.impression").add(views.get(0));
        request.putObject("view_controls").putArray(views.get(0)).add("items=[\"two\"]");
        mvc.perform(post("/api/demo/compare").contentType("application/json").content(request.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.runs[0].kind").value("online"))
                .andExpect(jsonPath("$.runs[1].eligible_count").value(1))
                .andExpect(jsonPath("$.runs[1].decisions[0].action_id").value("original:two"));
        assertEquals(List.of(2, 1), executedPayloads.stream().map(payload -> payload.path("items").size()).toList());
    }

    @ParameterizedTest
    @ValueSource(strings = {"null", "[]", "{\"view\":null}", "{\"view\":{}}", "{\"view\":[123]}"})
    void malformedViewControlsAreBadRequests(String controls) throws Exception {
        ObjectNode request = OM.createObjectNode().put("example_index", 0);
        request.set("view_controls", OM.readTree(controls));
        mvc.perform(post("/api/demo/compare").contentType("application/json").content(request.toString()))
                .andExpect(status().isBadRequest());
        assertTrue(executedPayloads.isEmpty());
    }

    private List<String> startSearchComparison() throws Exception {
        List<SelectedRuntime> runtimes = List.of(
                searchRuntime("1.0.0", "items", "filter"),
                searchRuntime("2.0.0", "choices", "refinement"));
        when(app.runtimes()).thenReturn(runtimes);
        when(app.selectRuntime(nullable(String.class))).thenAnswer(invocation -> {
            String id = invocation.getArgument(0);
            return id == null ? runtimes.getFirst() : runtimes.stream()
                    .filter(candidate -> candidate.identity().value().equals(id)).findFirst()
                    .orElseThrow(() -> new ContractViolationException("Unknown runtime", id));
        });
        ObjectNode metadata = OM.createObjectNode();
        var nodes = metadata.putArray("runtimes");
        for (SelectedRuntime runtime : runtimes) {
            nodes.addObject().put("algorithm_runtime_id", runtime.identity().value());
        }
        when(app.buildMetadata()).thenReturn(metadata);
        startExtension();
        return runtimes.stream().map(runtime -> runtime.identity().value()).toList();
    }

    private SelectedRuntime searchRuntime(String version, String filterId, String placement) throws Exception {
        return searchRuntime(version, filterId, placement, null);
    }

    private SelectedRuntime searchRuntime(
            String version, String filterId, String placement,
            CompletableFuture<SearchSuggestions> suggestionsOrNull) throws Exception {
        ObjectNode raw = (ObjectNode) selected.algorithmInstance().algorithmDefinition().rawAlgorithmDefinition();
        raw.put("algorithm_version", version);
        raw.put("decoder_factory_classname", EmbeddedSearchDecoderFactory.class.getName());
        ((com.fasterxml.jackson.databind.node.ArrayNode) raw.at("/demo/request_controls")).addObject()
                .put("id", filterId).put("label", "Items").put("type", "string_list")
                .put("json_pointer", "/features/shared_features/data__json/items").put("placement", placement);
        var definition = new AlgorithmDefinitionReader().parse(raw);
        Search<JsonNode, String> search = request -> {
            JsonNode payload = request.shared();
            executedPayloads.add(payload);
            String query = payload.at("/request_features/query/query_string").asText();
            List<TopKDecision<String>> decisions = new ArrayList<>();
            for (JsonNode item : payload.path("items")) {
                String actionId = query + ":" + item.asText();
                decisions.add(TopKDecision.builder(actionId, actionId).build());
            }
            return SearchResponse.newResponse(decisions, decisions.size(),
                    List.of(new SearchFilter(filterId, "Items", List.of(), List.of(
                            new SearchFilter.Value("one", "One", 1, null),
                            new SearchFilter.Value("two", "Two", 1, null)), null)),
                    Map.of(), FeatureStoreResponseContainer.empty(), Map.of());
        };
        if (suggestionsOrNull != null) {
            InteractiveSearch<JsonNode, String> interactive = request -> {
                SearchResponse<String> results = search.search(request);
                return InteractiveSearchResponse.newResponse(results.decisions(), results.eligibleCount(),
                        results.filters(), suggestionsOrNull, results.metadata(),
                        FeatureStoreResponseContainer.empty(), Map.of());
            };
            return new SelectedRuntime(new AlgorithmInstance<>(definition, null, interactive,
                    new TypeToken<InteractiveSearch<JsonNode, String>>() {}),
                    AlgorithmRuntimeId.leaf(ParameterizedAlgorithmId.from(definition, null)),
                    getClass().getClassLoader());
        }
        return new SelectedRuntime(new AlgorithmInstance<>(definition, null, search,
                new TypeToken<Search<JsonNode, String>>() {}),
                AlgorithmRuntimeId.leaf(ParameterizedAlgorithmId.from(definition, null)), getClass().getClassLoader());
    }

    @Test
    void compareStreamSendsResultsBeforeSuggestionsAndThenEachViewsSuggestionsOrError() throws Exception {
        CompletableFuture<SearchSuggestions> succeeding = new CompletableFuture<>();
        CompletableFuture<SearchSuggestions> failing = new CompletableFuture<>();
        List<SelectedRuntime> runtimes = List.of(
                searchRuntime("1.0.0", "items", "filter", succeeding),
                searchRuntime("2.0.0", "choices", "refinement", failing));
        when(app.runtimes()).thenReturn(runtimes);
        when(app.selectRuntime(nullable(String.class))).thenAnswer(invocation -> runtimes.stream()
                .filter(candidate -> candidate.identity().value().equals(invocation.getArgument(0)))
                .findFirst().orElseThrow());
        ObjectNode metadata = OM.createObjectNode();
        var nodes = metadata.putArray("runtimes");
        runtimes.forEach(runtime -> nodes.addObject().put("algorithm_runtime_id", runtime.identity().value()));
        when(app.buildMetadata()).thenReturn(metadata);
        startExtension();
        List<String> views = runtimes.stream().map(runtime -> runtime.identity().value()).toList();
        ObjectNode request = OM.createObjectNode().put("example_index", 0);
        request.putArray("view_ids").add(views.get(0)).add(views.get(1));

        var executor = java.util.concurrent.Executors.newSingleThreadScheduledExecutor();
        try {
            executor.schedule(() -> failing.completeExceptionally(new IllegalStateException("Decisions timed out")),
                    100, TimeUnit.MILLISECONDS);
            executor.schedule(() -> succeeding.complete(new SearchSuggestions(List.of(), Map.of("source", "test"))),
                    200, TimeUnit.MILLISECONDS);
            String body = mvc.perform(post("/api/demo/compare-stream").contentType("application/json")
                            .content(request.toString()))
                    .andExpect(status().isOk())
                    .andExpect(content().contentType("application/x-ndjson;charset=UTF-8"))
                    .andReturn().getResponse().getContentAsString();
            List<JsonNode> lines = new ArrayList<>();
            for (String line : body.split("\n")) lines.add(OM.readTree(line));

            assertEquals(3, lines.size());
            JsonNode first = lines.get(0).at("/runs/0");
            assertTrue(first.get("suggestions_pending").asBoolean());
            assertFalse(first.has("suggestions"));
            assertEquals("original:one", first.at("/decisions/0/action_id").asText());
            assertEquals(views.get(1), lines.get(1).get("view_id").asText());
            assertEquals("Decisions timed out", lines.get(1).at("/error/details").asText());
            assertEquals(views.get(0), lines.get(2).get("view_id").asText());
            assertEquals("[]", lines.get(2).get("suggestions").toString());
            assertEquals("test", lines.get(2).at("/additional_properties/source").asText());
        } finally {
            executor.shutdownNow();
        }
    }

    @Test
    void filterPlacementDoesNotSpecializeNonSearchWorkflows() throws Exception {
        var definition = new AlgorithmDefinitionReader().parse(OM.readTree("""
                {"algorithm_name":"test-ranker", "algorithm_version":"2.0.0",
                 "algorithm_factory_classname":"test.UnusedRankerFactory",
                 "demo":{"request_controls":[{"id":"brands", "label":"Brand", "type":"string_list",
                   "json_pointer":"/shared/brands", "placement":"filter"}]}}
                """));
        var filterRanker = new SelectedRuntime(
                new AlgorithmInstance<>(definition, null, ranker,
                        new TypeToken<Ranker<JsonNode, String>>() {}),
                AlgorithmRuntimeId.leaf(ParameterizedAlgorithmId.from(definition, null)),
                getClass().getClassLoader());
        when(app.runtimes()).thenReturn(List.of(filterRanker));

        startExtension();
    }

    @ParameterizedTest
    @ValueSource(strings = {"run", "predict", "compare"})
    void partialVirtualEditPreservesSiblingsAndReplacesArrays(String route) throws Exception {
        ObjectNode patch = OM.createObjectNode();
        ObjectNode virtual = patch.putObject("features").putObject("shared_features").putObject("data__json");
        virtual.putObject("request_features").putObject("query").put("query_string", "changed");
        virtual.putArray("items").add("replacement");
        ObjectNode expected = originalPayload.deepCopy();
        ((ObjectNode) expected.at("/request_features/query")).put("query_string", "changed");
        expected.putArray("items").add("replacement");

        execute(route, OM.createObjectNode().put("example_index", 0).put("override_json", patch.toString()), expected);

        // A subsequent run still sees the unedited stored example.
        executedPayloads.clear();
        execute(route, OM.createObjectNode().put("example_index", 0), originalPayload);
    }

    @Test
    void editsObjectRunsAgainstOriginalInputAndReturnsRankChanges() throws Exception {
        ObjectNode edits = OM.createObjectNode();
        edits.putObject("features").putObject("shared_features").putObject("data__json")
                .putObject("request_features").putObject("query").put("query_string", "edited");

        var result = mvc.perform(post("/api/demo/compare").contentType("application/json")
                        .content(OM.createObjectNode().put("example_index", 0).set("edits", edits).toString()))
                .andExpect(status().isOk())
                        .andExpect(jsonPath("$.input_changes.changes[0].movement").value("removed"))
                        .andExpect(jsonPath("$.input_changes.changes[1].movement").value("new"))
                .andReturn();

        assertEquals("edited", OM.readTree(result.getResponse().getContentAsString())
                .at("/runs/0/decisions/0/action_id").asText());
        assertEquals(List.of("edited", "original"), executedPayloads.stream()
                .map(payload -> payload.at("/request_features/query/query_string").asText())
                .toList());
    }

    @Test
    void compareStreamReturnsEditedResultsBeforeOriginalInputRankChanges() throws Exception {
        ObjectNode edits = OM.createObjectNode();
        edits.putObject("features").putObject("shared_features").putObject("data__json")
                .putObject("request_features").putObject("query").put("query_string", "edited");
        ObjectNode request = OM.createObjectNode().put("example_index", 0).set("edits", edits);
        request.putArray("view_ids").add(runtimeId);

        String body = mvc.perform(post("/api/demo/compare-stream").contentType("application/json")
                        .content(request.toString()))
                .andExpect(status().isOk())
                .andExpect(content().contentType("application/x-ndjson;charset=UTF-8"))
                .andReturn().getResponse().getContentAsString();
        List<JsonNode> lines = new ArrayList<>();
        for (String line : body.split("\n")) lines.add(OM.readTree(line));

        assertEquals(2, lines.size());
        assertTrue(lines.getFirst().get("input_changes_pending").asBoolean());
        assertFalse(lines.getFirst().has("input_changes"));
        assertEquals("edited", lines.getFirst().at("/runs/0/decisions/0/action_id").asText());
        assertEquals("input_changes", lines.get(1).get("type").asText());
        assertEquals(runtimeId, lines.get(1).get("view_id").asText());
        assertEquals("new", lines.get(1).at("/input_changes/changes/1/movement").asText());
        assertEquals(List.of("edited", "original"), executedPayloads.stream()
                .map(payload -> payload.at("/request_features/query/query_string").asText())
                .toList());
    }

    @Test
    void recordedAndLiveViewsShareOneExecution() throws Exception {
        ObjectNode recorded = originalExample.deepCopy().put("recorded_rank", 0);
        ObjectNode body = OM.createObjectNode().set("example_json", recorded);
        body.putArray("view_ids").add("online.impression").add(runtimeId);

        mvc.perform(post("/api/demo/compare").contentType("application/json").content(body.toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.runs[0].kind").value("online"))
                .andExpect(jsonPath("$.runs[1].kind").value("algorithm"))
                .andExpect(jsonPath("$.runs[1].decisions[0].action_id").value("original"));

        assertEquals(1, executedPayloads.size());
    }

    @Test
    void editedExampleIdStillComparesAgainstTheOriginalExample() throws Exception {
        mvc.perform(post("/api/demo/compare").contentType("application/json")
                        .content(OM.createObjectNode().put("example_index", 0)
                                .set("edits", OM.createObjectNode().put("example_id", "edited-id")).toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.input_changes.changes[0].movement").value("same"));
    }

    @Test
    void compareReportsRecordedSlotAssignmentsFromTheExample() throws Exception {
        mvc.perform(post("/api/demo/compare").contentType("application/json")
                        .content(OM.createObjectNode().put("example_index", 0).toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.recorded_slot_assignments.length()").value(1))
                .andExpect(jsonPath("$.recorded_slot_assignments[0].slot").value("search"))
                .andExpect(jsonPath("$.recorded_slot_assignments[0].variant_id").value("7"))
                .andExpect(jsonPath("$.recorded_slot_assignments[0].algorithm_id").value("example-search-ranker@2.3.0"))
                .andExpect(jsonPath("$.recorded_slot_assignments[0].parameter_id").value("2000-10-27-aaaaaaaa"));

        ObjectNode unrecorded = originalExample.deepCopy();
        unrecorded.remove("debug");
        mvc.perform(post("/api/demo/compare").contentType("application/json")
                        .content(OM.createObjectNode().set("example_json", unrecorded).toString()))
                .andExpect(status().isOk())
                .andExpect(jsonPath("$.recorded_slot_assignments").value(org.hamcrest.Matchers.nullValue()));

        ObjectNode malformed = originalExample.deepCopy().put("debug", "{\"slot_assignments\":{\"search\":{\"variant\":1}}}");
        mvc.perform(post("/api/demo/compare").contentType("application/json")
                        .content(OM.createObjectNode().set("example_json", malformed).toString()))
                .andExpect(status().isBadRequest());
    }

    @ParameterizedTest
    @ValueSource(strings = {"run", "predict", "compare"})
    void directStringEditIsNotShadowedByVirtualFields(String route) throws Exception {
        ObjectNode replacement = originalPayload.deepCopy();
        ((ObjectNode) replacement.at("/request_features/query")).put("query_string", "raw edit");
        replacement.remove("items");
        ObjectNode patch = OM.createObjectNode();
        patch.putObject("features").putObject("shared_features").put("data", replacement.toString());

        execute(route, OM.createObjectNode().put("example_index", 0).put("override_json", patch.toString()), replacement);
    }

    @ParameterizedTest
    @ValueSource(strings = {"run", "predict", "compare"})
    void fullVirtualPayloadIsCollapsedBeforeExecution(String route) throws Exception {
        ObjectNode replacement = originalPayload.deepCopy();
        ((ObjectNode) replacement.at("/request_features/query")).put("query_string", "full edit");
        ObjectNode example = originalExample.deepCopy();
        ((ObjectNode) example.at("/features/shared_features")).set("data__json", replacement);

        execute(route, OM.createObjectNode().set("example_json", example), replacement);
    }

    @ParameterizedTest
    @ValueSource(strings = {"run", "predict", "compare"})
    void invalidFullVirtualPayloadFailsOnEveryRoute(String route) throws Exception {
        ObjectNode replacement = originalPayload.deepCopy();
        replacement.remove("customer_number");
        ObjectNode example = originalExample.deepCopy();
        ((ObjectNode) example.at("/features/shared_features")).set("data__json", replacement);

        mvc.perform(post("/api/demo/" + route).contentType("application/json")
                        .content(OM.createObjectNode().set("example_json", example).toString()))
                .andExpect(status().isBadRequest())
                .andExpect(jsonPath("$.error.details").value("Missing customer_number"));
    }

    @Test
    void omittedLimitDefaultsTo100() throws Exception {
        mvc.perform(get("/api/demo/examples"))
                .andExpect(status().isOk()).andExpect(jsonPath("$.limit").value(100));
    }

    @ParameterizedTest
    @ValueSource(strings = {"1", "100"})
    void acceptsLimitsAtBothBounds(String limit) throws Exception {
        mvc.perform(get("/api/demo/examples").param("limit", limit))
                .andExpect(status().isOk()).andExpect(jsonPath("$.limit").value(Integer.parseInt(limit)));
    }

    @ParameterizedTest
    @ValueSource(strings = {"not-a-number", "", " ", "1.5", "2147483648"})
    void rejectsMalformedLimits(String limit) throws Exception {
        mvc.perform(get("/api/demo/examples").param("limit", limit))
                .andExpect(status().isBadRequest()).andExpect(jsonPath("$.error.message").value("limit must be an integer"));
    }

    @ParameterizedTest
    @ValueSource(strings = {"0", "-1", "101", "500"})
    void rejectsOutOfRangeLimits(String limit) throws Exception {
        mvc.perform(get("/api/demo/examples").param("limit", limit))
                .andExpect(status().isBadRequest()).andExpect(jsonPath("$.error.message").value("limit must be between 1 and 100"));
    }

    private void execute(String route, ObjectNode body, JsonNode expectedPayload) throws Exception {
        var result = mvc.perform(post("/api/demo/" + route).contentType("application/json").content(body.toString()))
                .andExpect(status().isOk()).andReturn();
        String resultPath = switch (route) {
            case "run" -> "/decisions/0/action_id";
            case "predict" -> "/processed_candidates/0/id";
            case "compare" -> "/runs/0/decisions/0/action_id";
            default -> throw new IllegalArgumentException(route);
        };
        assertEquals(expectedPayload.at("/request_features/query/query_string"),
                OM.readTree(result.getResponse().getContentAsString()).at(resultPath));
        assertEquals(expectedPayload, executedPayloads.getFirst());
        if (route.equals("compare") && body.has("example_index") && !expectedPayload.equals(originalPayload)) {
            assertEquals(originalPayload, executedPayloads.get(1));
        } else {
            assertEquals(1, executedPayloads.size());
        }
    }

    public static final class EmbeddedJsonDecoderFactory implements Function<Optional<JsonNode>, ExampleDecoder<?>> {
        @Override
        public ExampleDecoder<?> apply(Optional<JsonNode> ignored) {
            return input -> {
                try {
                    JsonNode example = OM.readTree(input);
                    JsonNode shared = example.at("/features/shared_features");
                    if (shared.has("data__json")) {
                        throw new IllegalArgumentException("Virtual field reached decoder");
                    }
                    JsonNode payload = OM.readTree(shared.get("data").asText());
                    if (!payload.has("customer_number")) {
                        throw new IllegalArgumentException("Missing customer_number");
                    }
                    String exampleId = example.get("example_id").asText();
                    List<RankingOutcome<RecordedOutcome, String>> outcomes = new ArrayList<>();
                    if (example.has("recorded_rank")) {
                        outcomes.add(new RankingOutcome<>(
                                RankingDecision.builder("action-1", 0, "action-1").build(),
                                new RecordedOutcome(Map.of("online", Map.of(
                                        "impression", Map.of("rank", example.get("recorded_rank").asInt()))))));
                    }
                    return List.of(new RankingExample<>(exampleId, OfflineRankingRequest.ofAvailableActions(
                            exampleId, payload, List.of(AvailableAction.of("action-1", "action-1"))), outcomes));
                } catch (java.io.IOException e) {
                    throw new IllegalArgumentException(e);
                }
            };
        }
    }

    public static final class EmbeddedSearchDecoderFactory implements Function<Optional<JsonNode>, ExampleDecoder<?>> {
        @Override
        public ExampleDecoder<?> apply(Optional<JsonNode> ignored) {
            return input -> {
                try {
                    JsonNode example = OM.readTree(input);
                    JsonNode payload = OM.readTree(example.at("/features/shared_features/data").asText());
                    String exampleId = example.path("example_id").asText();
                    List<TopKOutcome<RecordedOutcome, String>> outcomes = new ArrayList<>();
                    if (example.has("recorded_rank")) {
                        outcomes.add(new TopKOutcome<>(TopKDecision.builder("recorded", "recorded").build(),
                                new RecordedOutcome(Map.of("online", Map.of(
                                        "impression", Map.of("rank", example.get("recorded_rank").asInt()))))));
                    }
                    return List.of(new TopKExample<>(exampleId, OfflineTopKRequest.newOfflineTopKRequest(
                            exampleId, Instant.EPOCH, payload, 10), outcomes));
                } catch (java.io.IOException e) {
                    throw new IllegalArgumentException(e);
                }
            };
        }
    }

    public record RecordedOutcome(Map<String, Object> additionalProperties) {
    }
}
