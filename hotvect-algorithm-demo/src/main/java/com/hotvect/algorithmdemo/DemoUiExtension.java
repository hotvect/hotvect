package com.hotvect.algorithmdemo;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.PropertyNamingStrategies;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;
import com.hotvect.onlineutils.serving.SlotAssignment;
import com.hotvect.serve.ServeApplication;
import com.hotvect.serve.ContractViolationException;
import com.hotvect.serve.JsonFieldSupport;
import com.hotvect.serve.RequestBodyTooLargeException;
import com.hotvect.serve.ServerExtension;
import com.hotvect.serve.ValidationSupport;
import jakarta.servlet.http.HttpServletRequest;
import jakarta.servlet.http.HttpServletResponse;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import org.springframework.http.HttpStatus;
import org.springframework.http.CacheControl;
import org.springframework.http.MediaType;
import org.springframework.http.ResponseEntity;
import org.springframework.core.io.ClassPathResource;
import org.springframework.core.io.Resource;
import org.springframework.web.bind.annotation.GetMapping;
import org.springframework.web.bind.annotation.PathVariable;
import org.springframework.web.bind.annotation.PostMapping;
import org.springframework.web.bind.annotation.RequestParam;
import org.springframework.web.bind.annotation.RestController;

import java.io.IOException;
import java.io.OutputStream;
import java.net.URI;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.TreeMap;
import java.util.concurrent.BlockingQueue;
import java.util.concurrent.CompletionException;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.LinkedBlockingQueue;
import java.util.concurrent.TimeUnit;

@RestController
final class DemoUiExtension implements ServerExtension {
    private static final Logger log = LoggerFactory.getLogger(DemoUiExtension.class);
    private static final ObjectMapper OM = new ObjectMapper();
    private static final ObjectMapper SLOT_ASSIGNMENTS = new ObjectMapper()
            .setPropertyNamingStrategy(PropertyNamingStrategies.SNAKE_CASE);
    private static final int MAX_EXAMPLES_LISTED = 100;
    private static final long SUGGESTIONS_STREAM_TIMEOUT_SECONDS = 60;

    private final Options opts;
    private final URI uiStartLocation;
    private final DemoSqliteCache sqliteCache;
    private final ExamplesRepository examples;
    private final ActionMetadataRepository actionMetadata;
    private final Map<DecodedExampleIdCacheKey, String> decodedExampleIdCache = new ConcurrentHashMap<>();
    private OfflineExampleExecutor offlineExamples;
    private DemoComparisonService comparisonService;
    private ServeApplication runtime;
    private DemoWorkflow workflow;

    DemoUiExtension(Options opts) throws Exception {
        this.opts = Objects.requireNonNull(opts);
        ValidationSupport.requireArgument(opts.ui, "DemoUiExtension requires --ui");
        ValidationSupport.requireArgument(opts.sourcePath != null, "--source-path is required with --ui");
        ValidationSupport.requireArgument(
                opts.sourcePath.exists() && opts.sourcePath.isDirectory(),
                "--source-path must be a directory: %s",
                opts.sourcePath.getAbsolutePath());
        if (opts.uiStartQuery == null) {
            uiStartLocation = null;
        } else {
            ValidationSupport.requireArgument(!opts.uiStartQuery.isBlank(), "--ui-start-query must not be blank");
            ValidationSupport.requireArgument(!opts.uiStartQuery.startsWith("?"),
                    "--ui-start-query must omit the leading '?'");
            uiStartLocation = URI.create("/?" + opts.uiStartQuery);
            ValidationSupport.requireArgument(uiStartLocation.getRawFragment() == null,
                    "--ui-start-query must not contain a fragment");
        }
        if (opts.actionMetadataPath != null) {
            ValidationSupport.requireArgument(
                    opts.actionMetadataPath.exists() && opts.actionMetadataPath.isDirectory(),
                    "--action-metadata-path must be a directory: %s",
                    opts.actionMetadataPath.getAbsolutePath());
        }

        if (opts.slotAssignmentsJsonPath != null) {
            JsonInStringSupport.requireValidPath(opts.slotAssignmentsJsonPath);
        }

        this.examples = ExamplesRepository.loadFromDirectory(opts.sourcePath, MAX_EXAMPLES_LISTED);
        this.sqliteCache = DemoSqliteCache.openOrBuild(opts);
        this.actionMetadata = sqliteCache.actionMetadata();
    }

    ActionMetadataLookup actionMetadata() {
        return actionMetadata;
    }

    @Override
    public void initialize(ServeApplication runtime) {
        this.runtime = Objects.requireNonNull(runtime);
        workflow = DemoWorkflow.of(runtime.runtimes());
        offlineExamples = new OfflineExampleExecutor(runtime, actionMetadata);
        comparisonService = new DemoComparisonService(runtime, actionMetadata, offlineExamples);
    }

    @Override
    public void addMetadata(ObjectNode root) {
        root.put("ui_enabled", true);
        root.put("json_in_string_auto", true);
        JsonFieldSupport.putStringOrNull(root, "default_select_json_path", normalizedDefaultSelectJsonPath());
        root.set("workflow", workflow.toJson());
        for (JsonNode node : root.path("runtimes")) {
            ObjectNode runtimeNode = (ObjectNode) node;
            runtimeNode.set("workflow", DemoWorkflow.of(
                    runtime.selectRuntime(runtimeNode.path("algorithm_runtime_id").textValue())).toJson());
        }
        JsonFieldSupport.putStringOrNull(root, "slot_assignments_json_path", opts.slotAssignmentsJsonPath);
        root.put("source_path", opts.sourcePath.getAbsolutePath());
        root.put("demo_sqlite_path", sqliteCache.dbPath().toAbsolutePath().toString());
        root.put("demo_sqlite_built_now", sqliteCache.builtNow());
        root.put("examples_count", examples.size());

        ObjectNode actionMetadataNode = root.putObject("action_metadata");
        actionMetadataNode.put("enabled", actionMetadata.isEnabled());
        actionMetadataNode.put("count", actionMetadata.size());
        if (opts.actionMetadataPath == null) {
            actionMetadataNode.putNull("path");
        } else {
            actionMetadataNode.put("path", opts.actionMetadataPath.getAbsolutePath());
        }
    }

    @Override
    public void onStarted(String baseUrl) {
        log.info("Demo UI enabled at {}", baseUrl);
        log.info("SQLite cache: {}", sqliteCache.dbPath());
        log.info("Examples loaded: {}", examples.size());
        log.info("Action metadata loaded: {}", actionMetadata.size());
    }

    @Override
    public void close() {
        sqliteCache.close();
    }

    @GetMapping("/")
    ResponseEntity<Resource> ui(HttpServletRequest request) {
        if (uiStartLocation != null && (request.getQueryString() == null || request.getQueryString().isEmpty())) {
            return ResponseEntity.status(HttpStatus.FOUND).location(uiStartLocation)
                    .cacheControl(CacheControl.noStore()).build();
        }
        return ResponseEntity.ok().contentType(MediaType.TEXT_HTML).cacheControl(CacheControl.noStore())
                .body(new ClassPathResource("public/index.html"));
    }

    @GetMapping("/api/demo/examples")
    ResponseEntity<JsonNode> examplesList(
            @RequestParam(name = "limit", required = false) String rawLimit,
            @RequestParam(name = "algorithm_runtime_id", required = false) String rawAlgorithmRuntimeId) {
        try {
            int limit = rawLimit == null ? MAX_EXAMPLES_LISTED : parseInt(rawLimit, "limit");
            if (limit < 1 || limit > MAX_EXAMPLES_LISTED) {
                throw new ContractViolationException("limit must be between 1 and " + MAX_EXAMPLES_LISTED, rawLimit);
            }
            int count = Math.min(limit, examples.size());
            String algorithmRuntimeId = JsonFieldSupport.blankToNull(rawAlgorithmRuntimeId);
            List<ExamplesRepository.ExampleSummary> shown = new ArrayList<>(count);
            for (int i = 0; i < count; i++) {
                ExamplesRepository.ExampleRecord record = examples.getByIndex(i);
                String exampleId = decodedExampleIdOrFallback(record, algorithmRuntimeId);
                shown.add(ExamplesRepository.ExampleSummary.of(record, exampleId));
            }
            ObjectNode node = OM.createObjectNode();
            node.put("count", examples.size());
            node.put("limit", limit);
            node.set("examples", OM.valueToTree(shown));
            return response(HttpStatus.OK, node);
        } catch (ContractViolationException e) {
            return response(HttpStatus.BAD_REQUEST, ServeApplication.error(e.getMessage(), e.getDetails()));
        } catch (Exception e) {
            log.error("Unhandled error", e);
            return response(HttpStatus.INTERNAL_SERVER_ERROR, ServeApplication.error("Unhandled error", e.getMessage()));
        }
    }

    @GetMapping("/api/demo/examples/{example_index}")
    ResponseEntity<JsonNode> example(
            @PathVariable("example_index") String rawExampleIndex,
            @RequestParam(name = "algorithm_runtime_id", required = false) String rawAlgorithmRuntimeId) {
        try {
            int exampleIndex = parseInt(rawExampleIndex, "example_index");
            ExamplesRepository.ExampleRecord record = examples.getByIndex(exampleIndex);
            if (record == null) {
                return response(
                        HttpStatus.NOT_FOUND,
                        ServeApplication.error("Unknown example_index: " + rawExampleIndex, null));
            }
            String algorithmRuntimeId = JsonFieldSupport.blankToNull(rawAlgorithmRuntimeId);
            ObjectNode node = OM.createObjectNode();
            node.put("example_index", record.exampleIndex());
            node.put("source", record.source());
            String exampleId = decodedExampleIdOrFallback(record, algorithmRuntimeId);
            JsonFieldSupport.putStringOrNull(node, "example_id", exampleId);
            ObjectNode raw = ExamplesRepository.parseExampleObjectOrThrow(record.source(), record.rawJson()).deepCopy();
            DemoComparisonService.ExampleViewData viewData = comparisonService.exampleViewData(raw);
            node.set("shown_candidates", viewData.shownCandidates());
            node.set("views", viewData.views());
            node.set("default_view_ids", OM.valueToTree(viewData.defaultViewIds()));
            ObjectNode json = raw.deepCopy();
            JsonInStringSupport.injectVirtualJsonFields(json);
            node.set("json", json);
            return response(HttpStatus.OK, node);
        } catch (ContractViolationException e) {
            return response(HttpStatus.BAD_REQUEST, ServeApplication.error(e.getMessage(), e.getDetails()));
        } catch (Exception e) {
            log.error("Unhandled error", e);
            return response(HttpStatus.INTERNAL_SERVER_ERROR, ServeApplication.error("Unhandled error", e.getMessage()));
        }
    }

    @GetMapping("/api/demo/action-metadata/{action_id}")
    ResponseEntity<JsonNode> actionMetadata(@PathVariable("action_id") String actionId) {
        if (!actionMetadata.isEnabled()) {
            return response(
                    HttpStatus.BAD_REQUEST,
                    ServeApplication.error(
                            "Action metadata is disabled (start Demo UI with --action-metadata-path)",
                            null));
        }
        try {
            JsonNode node = actionMetadata.getJsonOrFallbackIfEnabled(actionId);
            return response(HttpStatus.OK, node);
        } catch (ContractViolationException e) {
            return response(HttpStatus.NOT_FOUND, ServeApplication.error(e.getMessage(), e.getDetails()));
        } catch (Exception e) {
            return response(
                    HttpStatus.INTERNAL_SERVER_ERROR,
                    ServeApplication.error("Failed to load action metadata", e.getMessage()));
        }
    }

    @GetMapping("/api/demo/runtime-metadata")
    ResponseEntity<JsonNode> runtimeMetadata(
            @RequestParam(name = "algorithm_runtime_id", required = false) String rawAlgorithmRuntimeId) {
        try {
            String algorithmRuntimeId = JsonFieldSupport.blankToNull(rawAlgorithmRuntimeId);
            return response(HttpStatus.OK, runtime.buildRuntimeDetails(algorithmRuntimeId));
        } catch (ContractViolationException e) {
            return response(HttpStatus.BAD_REQUEST, ServeApplication.error(e.getMessage(), e.getDetails()));
        } catch (Exception e) {
            log.error("Failed to load runtime metadata", e);
            return response(
                    HttpStatus.INTERNAL_SERVER_ERROR,
                    ServeApplication.error("Failed to load runtime metadata", e.getMessage()));
        }
    }

    @PostMapping("/api/demo/controls")
    ResponseEntity<JsonNode> editControls(HttpServletRequest request) {
        try {
            RunRequest req = readRunRequest(request);
            req.requireNoViewControls();
            if (!(req.exampleJson instanceof ObjectNode example)) {
                throw new ContractViolationException("example_json must be a JSON object", null);
            }
            List<RequestControl> controls = DemoWorkflow.of(
                    runtime.selectRuntime(JsonFieldSupport.blankToNull(req.algorithmRuntimeId))).requestControls();
            return response(HttpStatus.OK, RequestControls.edit(example, controls, req.controls));
        } catch (RequestBodyTooLargeException e) {
            return response(HttpStatus.PAYLOAD_TOO_LARGE, ServeApplication.error(e.getMessage(), e.getDetails()));
        } catch (ContractViolationException e) {
            return response(HttpStatus.BAD_REQUEST, ServeApplication.error(e.getMessage(), e.getDetails()));
        } catch (Exception e) {
            log.error("Failed to edit request controls", e);
            return response(HttpStatus.INTERNAL_SERVER_ERROR, ServeApplication.error("Failed to edit request controls", e.getMessage()));
        }
    }

    @PostMapping("/api/demo/run")
    ResponseEntity<JsonNode> run(HttpServletRequest request) {
        try {
            RunRequest req = readRunRequest(request);
            req.requireNoViewControls();
            DemoRunInput input = parseDemoRunInput(req);
            String expectedExampleId = JsonFieldSupport.nonEmptyStringField(input.exampleNode(), "example_id").orElse(null);
            ObjectNode response = offlineExamples.runExample(
                    input.exampleNode(),
                    expectedExampleId,
                    input.algorithmRuntimeId());
            if (input.exampleRecord() != null) {
                response.put("example_index", input.exampleRecord().exampleIndex());
                response.put("example_source", input.exampleRecord().source());
            }
            return response(HttpStatus.OK, response);
        } catch (Exception e) {
            return errorResponse(e);
        }
    }

    @PostMapping("/api/demo/predict")
    ResponseEntity<JsonNode> demoPredict(HttpServletRequest request) {
        try {
            RunRequest req = readRunRequest(request);
            req.requireNoViewControls();
            DemoRunInput input = parseDemoRunInput(req);
            ObjectNode response;
            if (input.viewIds().isEmpty()) {
                response = comparisonService.projectResponse(input.exampleNode(), input.algorithmRuntimeId());
            } else {
                ObjectNode compare = comparisonService.compareDeferred(
                        input.exampleNode(), null, input.viewIds(), Map.of()).root();
                JsonNode projected = compare.get("response");
                response = projected instanceof ObjectNode projectedObject
                        ? projectedObject.deepCopy()
                        : OM.createObjectNode();
            }
            return response(HttpStatus.OK, response);
        } catch (Exception e) {
            return errorResponse(e);
        }
    }

    @PostMapping("/api/demo/compare")
    ResponseEntity<JsonNode> demoCompare(HttpServletRequest request) {
        try {
            RunRequest req = readRunRequest(request);
            DemoRunInput input = parseDemoRunInput(req);
            ObjectNode response = comparisonService.compare(
                    input.exampleNode(), input.exampleRecord(), input.viewIds(), req.viewControls);
            addRecordedSlotAssignments(response, input);
            return response(HttpStatus.OK, response);
        } catch (Exception e) {
            return errorResponse(e);
        }
    }

    /**
     * Like {@code /api/demo/compare}, but as NDJSON that does not wait for suggestions: the first line is the
     * comparison, whose pending runs have {@code suggestions_pending: true}; then, in completion order, one line per
     * pending run, either {@code {"view_id", "suggestions", "additional_properties"}} or {@code {"view_id", "error"}}.
     */
    @PostMapping("/api/demo/compare-stream")
    void demoCompareStream(HttpServletRequest request, HttpServletResponse response) throws Exception {
        DemoComparisonService.Comparison comparison;
        try {
            RunRequest req = readRunRequest(request);
            DemoRunInput input = parseDemoRunInput(req);
            comparison = comparisonService.compareDeferred(
                    input.exampleNode(), input.exampleRecord(), input.viewIds(), req.viewControls);
            addRecordedSlotAssignments(comparison.root(), input);
        } catch (Exception e) {
            ResponseEntity<JsonNode> error = errorResponse(e);
            response.setStatus(error.getStatusCode().value());
            response.setContentType(MediaType.APPLICATION_JSON_VALUE);
            OM.writeValue(response.getOutputStream(), error.getBody());
            return;
        }
        response.setStatus(HttpStatus.OK.value());
        response.setContentType("application/x-ndjson");
        response.setCharacterEncoding("UTF-8");
        OutputStream out = response.getOutputStream();
        writeNdjsonLine(out, comparison.root());

        BlockingQueue<ObjectNode> completed = new LinkedBlockingQueue<>();
        comparison.suggestionsByViewId().forEach((viewId, suggestions) -> suggestions.whenComplete((done, error) -> {
            ObjectNode line = OM.createObjectNode().put("view_id", viewId);
            if (error == null) {
                line.setAll(done);
            } else {
                Throwable cause = error instanceof CompletionException && error.getCause() != null
                        ? error.getCause()
                        : error;
                log.error("Suggestions failed for view {}", viewId, cause);
                line.setAll(ServeApplication.error("Suggestions failed", String.valueOf(cause.getMessage())));
            }
            completed.add(line);
        }));
        if (comparison.inputChangesOrNull() != null) {
            comparison.inputChangesOrNull().whenComplete((changes, error) -> {
                ObjectNode line = OM.createObjectNode()
                        .put("type", "input_changes")
                        .put("view_id", comparison.inputChangesViewId());
                if (error == null) {
                    line.set("input_changes", changes);
                } else {
                    Throwable cause = error instanceof CompletionException && error.getCause() != null
                            ? error.getCause()
                            : error;
                    log.error("Input comparison failed for view {}", comparison.inputChangesViewId(), cause);
                    line.setAll(ServeApplication.error("Input comparison failed", String.valueOf(cause.getMessage())));
                    line.put("type", "input_changes");
                    line.put("view_id", comparison.inputChangesViewId());
                }
                completed.add(line);
            });
        }
        int pendingLines = comparison.suggestionsByViewId().size()
                + (comparison.inputChangesOrNull() == null ? 0 : 1);
        for (int i = 0; i < pendingLines; i++) {
            ObjectNode line = completed.poll(SUGGESTIONS_STREAM_TIMEOUT_SECONDS, TimeUnit.SECONDS);
            if (line == null) {
                throw new IllegalStateException(
                        "Comparison updates did not complete within " + SUGGESTIONS_STREAM_TIMEOUT_SECONDS + " seconds");
            }
            writeNdjsonLine(out, line);
        }
    }

    private static void writeNdjsonLine(OutputStream out, JsonNode line) throws IOException {
        out.write(OM.writeValueAsBytes(line));
        out.write('\n');
        out.flush();
    }

    private void addRecordedSlotAssignments(ObjectNode response, DemoRunInput input) throws Exception {
        if (opts.slotAssignmentsJsonPath != null) {
            response.set("recorded_slot_assignments", recordedSlotAssignments(input.exampleNode()));
        }
    }

    private static ResponseEntity<JsonNode> errorResponse(Exception e) {
        if (e instanceof RequestBodyTooLargeException tooLarge) {
            return response(HttpStatus.PAYLOAD_TOO_LARGE, ServeApplication.error(tooLarge.getMessage(), tooLarge.getDetails()));
        }
        if (e instanceof ExampleNotFoundException) {
            return response(HttpStatus.NOT_FOUND, ServeApplication.error(e.getMessage(), null));
        }
        if (e instanceof ContractViolationException violation) {
            return response(HttpStatus.BAD_REQUEST, ServeApplication.error(violation.getMessage(), violation.getDetails()));
        }
        log.error("Unhandled error", e);
        return response(HttpStatus.INTERNAL_SERVER_ERROR, ServeApplication.error("Unhandled error", e.getMessage()));
    }

    private RunRequest readRunRequest(HttpServletRequest request) throws Exception {
        try {
            RunRequest parsed = OM.readerFor(RunRequest.class)
                    .with(com.fasterxml.jackson.databind.DeserializationFeature.FAIL_ON_TRAILING_TOKENS)
                    .readValue(runtime.readRequestBodyBytes(request));
            if (parsed == null) throw new ContractViolationException("Request body must be a JSON object", null);
            return parsed;
        } catch (RequestBodyTooLargeException e) {
            throw e;
        } catch (JsonProcessingException e) {
            throw new ContractViolationException("Invalid JSON request body", e.getOriginalMessage());
        } catch (Exception e) {
            throw new ContractViolationException("Invalid request body", e.getMessage());
        }
    }

    private DemoRunInput parseDemoRunInput(RunRequest req) throws Exception {
        ExamplesRepository.ExampleRecord exampleRecord = null;
        if (req.exampleIndex != null) {
            exampleRecord = examples.getByIndex(req.exampleIndex);
            if (exampleRecord == null) {
                throw new ExampleNotFoundException("Unknown example_index: " + req.exampleIndex);
            }
        } else if (req.exampleJson == null) {
            throw new ContractViolationException("Missing required field: example_json or example_index", null);
        }

        if (req.exampleJson != null && (req.edits != null || (req.overrideJson != null && !req.overrideJson.isBlank()))) {
            throw new ContractViolationException("Cannot set example_json together with edits or override_json", null);
        }
        if (req.edits != null && req.overrideJson != null && !req.overrideJson.isBlank()) {
            throw new ContractViolationException("Cannot set both edits and override_json", null);
        }

        ObjectNode exampleNode;
        if (req.exampleJson != null) {
            if (!req.exampleJson.isObject()) {
                throw new ContractViolationException(
                        "example_json must be a JSON object",
                        "got " + req.exampleJson.getNodeType().name().toLowerCase());
            }
            exampleNode = ((ObjectNode) req.exampleJson).deepCopy();
        } else {
            exampleNode = ExamplesRepository.parseExampleObjectOrThrow(exampleRecord.source(), exampleRecord.rawJson()).deepCopy();
        }

        if (req.edits != null) {
            if (!req.edits.isObject()) {
                throw new ContractViolationException("edits must be a JSON object", req.edits.getNodeType().name().toLowerCase());
            }
            JsonInStringSupport.mergeOverride(exampleNode, (ObjectNode) req.edits);
        } else if (req.overrideJson != null && !req.overrideJson.isBlank()) {
            JsonNode overrideNode;
            try {
                overrideNode = OM.readTree(req.overrideJson);
            } catch (JsonProcessingException e) {
                throw new ContractViolationException("override_json is not valid JSON", e.getOriginalMessage());
            } catch (Exception e) {
                throw new ContractViolationException("override_json is not valid JSON", e.getMessage());
            }
            if (!overrideNode.isObject()) {
                throw new ContractViolationException(
                        "override_json must be a JSON object",
                        "got " + overrideNode.getNodeType().name().toLowerCase());
            }
            JsonInStringSupport.mergeOverride(exampleNode, (ObjectNode) overrideNode);
        }
        if (!req.controls.isEmpty()) {
            List<RequestControl> controls = DemoWorkflow.of(
                    runtime.selectRuntime(JsonFieldSupport.blankToNull(req.algorithmRuntimeId))).requestControls();
            exampleNode = (ObjectNode) RequestControls.edit(exampleNode, controls, req.controls).get("example_json");
        }
        JsonInStringSupport.collapseVirtualJsonFields(exampleNode);

        String algorithmRuntimeId = JsonFieldSupport.blankToNull(req.algorithmRuntimeId);
        return new DemoRunInput(
                exampleNode,
                exampleRecord,
                algorithmRuntimeId,
                req.normalizedViewIds());
    }

    /** The EMS slot assignments logged with the example, or null when the example does not record them. */
    private JsonNode recordedSlotAssignments(ObjectNode example) throws IOException {
        String path = opts.slotAssignmentsJsonPath;
        JsonNode recorded = JsonInStringSupport.readPath(example, path).orElse(null);
        if (recorded == null || recorded.isNull()) {
            return OM.nullNode();
        }
        Map<String, SlotAssignment> assignments;
        try {
            assignments = SLOT_ASSIGNMENTS.convertValue(recorded, new TypeReference<TreeMap<String, SlotAssignment>>() {
            });
        } catch (IllegalArgumentException e) {
            throw new ContractViolationException(
                    "Example value at --slot-assignments-json-path " + path + " is not a slot-assignment map",
                    e.getMessage());
        }
        ArrayNode out = OM.createArrayNode();
        assignments.forEach((slot, assignment) -> {
            ParameterizedAlgorithmId algorithm = assignment.algorithm();
            ObjectNode node = out.addObject();
            node.put("slot", slot);
            JsonFieldSupport.putStringOrNull(node, "variant_id", assignment.variantId());
            node.put("algorithm_id", algorithm.algorithmId().value());
            JsonFieldSupport.putStringOrNull(
                    node, "hyperparameter_version", algorithm.hyperparameterizedAlgorithmId().hyperparameterVersion());
            node.put("parameter_id", algorithm.parameterId());
        });
        return out;
    }

    private String normalizedDefaultSelectJsonPath() {
        return JsonFieldSupport.blankToNull(
                opts.defaultSelectJsonPath == null ? null : opts.defaultSelectJsonPath.trim());
    }

    private String decodedExampleIdOrFallback(
            ExamplesRepository.ExampleRecord record,
            String algorithmRuntimeIdOrNull) {
        if (record == null) {
            return null;
        }
        DecodedExampleIdCacheKey cacheKey = new DecodedExampleIdCacheKey(
                record.exampleIndex(),
                offlineExamples.selectedRuntimeId(algorithmRuntimeIdOrNull));
        String cached = decodedExampleIdCache.get(cacheKey);
        if (cached != null) {
            return cached;
        }
        String exampleId;
        try {
            exampleId = offlineExamples.tryDecodeExampleIdOrNull(record.rawJson(), algorithmRuntimeIdOrNull);
        } catch (Exception error) {
            throw new ContractViolationException("Failed to create example decoder", error.getMessage());
        }
        if (exampleId == null && record.exampleId() != null && !record.exampleId().isBlank()) {
            exampleId = record.exampleId();
        }
        if (exampleId == null) {
            exampleId = JsonFieldSupport.blankToNull(topLevelTextOrNull(record.rawJson(), "relevance_id"));
        }
        if (exampleId == null) {
            exampleId = topLevelTextOrNull(record.rawJson(), "flow_id");
        }
        if (exampleId != null) {
            decodedExampleIdCache.putIfAbsent(cacheKey, exampleId);
        }
        return exampleId;
    }

    private static String topLevelTextOrNull(String rawJson, String field) {
        try {
            JsonNode node = OM.readTree(rawJson);
            if (node == null || !node.isObject()) {
                return null;
            }
            return JsonFieldSupport.textFieldOrNull(node, field);
        } catch (Exception ignored) {
            return null;
        }
    }

    private static int parseInt(String s, String field) {
        try {
            return Integer.parseInt(s);
        } catch (NumberFormatException e) {
            throw new ContractViolationException(field + " must be an integer", s);
        }
    }

    private static ResponseEntity<JsonNode> response(HttpStatus status, JsonNode body) {
        return ResponseEntity.status(status).body(body);
    }

    private record DecodedExampleIdCacheKey(int exampleIndex, String algorithmRuntimeId) {
    }

    private record DemoRunInput(
            ObjectNode exampleNode,
            ExamplesRepository.ExampleRecord exampleRecord,
            String algorithmRuntimeId,
            List<String> viewIds
    ) {
    }

    private static final class ExampleNotFoundException extends RuntimeException {
        private ExampleNotFoundException(String message) {
            super(message);
        }
    }

    private static final class RunRequest {
        @com.fasterxml.jackson.annotation.JsonProperty("example_index")
        public Integer exampleIndex;
        @com.fasterxml.jackson.annotation.JsonProperty("override_json")
        public String overrideJson;
        @com.fasterxml.jackson.annotation.JsonProperty("edits")
        public JsonNode edits;
        @com.fasterxml.jackson.annotation.JsonProperty("example_json")
        public JsonNode exampleJson;
        @com.fasterxml.jackson.annotation.JsonProperty("algorithm_runtime_id")
        public String algorithmRuntimeId;
        @com.fasterxml.jackson.annotation.JsonProperty("view_ids")
        public List<String> viewIds;
        private List<String> controls = List.of();
        private Map<String, List<String>> viewControls = Map.of();

        @com.fasterxml.jackson.annotation.JsonSetter("controls")
        public void setControls(JsonNode node) {
            controls = controlList(node, "controls");
        }

        @com.fasterxml.jackson.annotation.JsonSetter("view_controls")
        public void setViewControls(JsonNode node) {
            if (!node.isObject()) {
                throw new IllegalArgumentException("view_controls must be an object keyed by view_id");
            }
            Map<String, List<String>> parsed = new LinkedHashMap<>();
            node.properties().forEach(entry ->
                    parsed.put(entry.getKey(), controlList(entry.getValue(), "view_controls." + entry.getKey())));
            viewControls = Map.copyOf(parsed);
        }

        void requireNoViewControls() {
            if (!viewControls.isEmpty()) {
                throw new ContractViolationException("view_controls is only supported by /api/demo/compare", null);
            }
        }

        private static List<String> controlList(JsonNode node, String field) {
            if (!node.isArray()) {
                throw new IllegalArgumentException(field + " must be an array of ID=VALUE strings");
            }
            List<String> parsed = new ArrayList<>();
            for (JsonNode value : node) {
                if (!value.isTextual()) {
                    throw new IllegalArgumentException(field + " must be an array of ID=VALUE strings");
                }
                parsed.add(value.textValue());
            }
            return List.copyOf(parsed);
        }

        List<String> normalizedViewIds() {
            List<String> out = new ArrayList<>();
            if (viewIds != null) {
                for (String value : viewIds) {
                    if (value == null || value.isBlank()) {
                        throw new ContractViolationException("view_ids must be an array of non-empty strings", null);
                    }
                    out.add(value);
                }
            }
            return List.copyOf(out);
        }
    }
}
