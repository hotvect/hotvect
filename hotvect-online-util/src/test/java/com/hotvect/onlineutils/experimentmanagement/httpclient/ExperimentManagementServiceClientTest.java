package com.hotvect.onlineutils.experimentmanagement.httpclient;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;

import com.hotvect.onlineutils.experimentmanagement.SlotNotFoundException;
import com.hotvect.onlineutils.experimentmanagement.generated.GetDefaultVariantAndActiveExperimentsOperation;
import com.hotvect.onlineutils.experimentmanagement.generated.SlotActiveInfo;
import com.hotvect.onlineutils.experimentmanagement.generated.SlotActiveInfoAlgorithmResponse;
import com.hotvect.onlineutils.experimentmanagement.generated.SlotActiveInfoVariantResponse;
import com.hotvect.onlineutils.experimentmanagement.models.Slot;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.sun.net.httpserver.HttpExchange;
import com.sun.net.httpserver.HttpServer;
import java.io.IOException;
import java.io.OutputStream;
import java.net.InetAddress;
import java.net.InetSocketAddress;
import java.net.URI;
import java.nio.charset.StandardCharsets;
import java.time.Duration;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.function.Supplier;
import java.util.concurrent.atomic.AtomicReference;
import org.junit.jupiter.api.Test;

class ExperimentManagementServiceClientTest {

    private static final Duration EMS_CLIENT_CONNECT_TIMEOUT = Duration.ofSeconds(2);
    private static final Duration EMS_CLIENT_READ_TIMEOUT = Duration.ofSeconds(2);

    @Test
    void selectsIdentityAndRevisionsTogetherWhenLatestChangesAfterAlgorithmRead() throws Exception {
        try (TestEmsServer server = TestEmsServer.respondingPaths(Map.of(
                "/algorithms/shared/1", algorithmResponsePayload("shared", "REQUIRED"),
                "/algorithms/shared/1/latest-algorithm-parameter", """
                        {"algorithm_parameter_id":"p2","artifact_type":"snapshot","training_cutoff_time":"2000-10-18T10:15:00Z",
                         "algorithm":%s,"absolute_s3_path":"s3://test/shared-p2.zip","parameter_revisions":[]}
                        """.formatted(algorithmPayload("shared", "REQUIRED"))));
             var client = new ExperimentManagementServiceClient(server.baseUri(),
                     EMS_CLIENT_CONNECT_TIMEOUT, EMS_CLIENT_READ_TIMEOUT, () -> "token")) {
            var selected = client.getAlgorithm(new AlgorithmId("shared", "1"));
            assertEquals("p2", selected.metadata().latestAlgorithmParameter());
            assertEquals("s3://test/shared-p2.zip", selected.metadata().absoluteS3AlgorithmParameterPath());
            assertEquals("s3://test/shared.jar", selected.metadata().absoluteS3AlgorithmJarPath());
            assertEquals(List.of("p2"), selected.parameterRevisions().stream().map(r -> r.parameterId()).toList());
            assertEquals("/algorithms/shared/1/latest-algorithm-parameter", server.requestPath());
            assertEquals("Bearer token", server.header("Authorization"));
        }
    }

    @Test
    void legacyParameterUsesTheInferredCutoffWithItsOriginalIdAndPath() throws Exception {
        try (TestEmsServer server = TestEmsServer.respondingPaths(Map.of(
                "/algorithms/shared/1", algorithmResponsePayload("shared", "REQUIRED"),
                "/algorithms/shared/1/latest-algorithm-parameter", """
                        {"algorithm_parameter_id":"last_test_date_2000-10-18",
                         "training_cutoff_time":"2000-10-18T00:00:00Z","artifact_type":"snapshot",
                         "algorithm":%s,"absolute_s3_path":"s3://test/legacy.zip","parameter_revisions":[]}
                        """.formatted(algorithmPayload("shared", "REQUIRED"))));
             var client = new ExperimentManagementServiceClient(server.baseUri(),
                     EMS_CLIENT_CONNECT_TIMEOUT, EMS_CLIENT_READ_TIMEOUT, () -> null)) {
            var selected = client.getAlgorithm(new AlgorithmId("shared", "1"));
            assertEquals("last_test_date_2000-10-18", selected.metadata().latestAlgorithmParameter());
            assertEquals("s3://test/legacy.zip", selected.metadata().absoluteS3AlgorithmParameterPath());
            assertEquals(1, selected.parameterRevisions().size());
            assertEquals(Instant.parse("2000-10-18T00:00:00Z"),
                    selected.parameterRevisions().getFirst().trainingCutoffTime());
        }
    }

    @Test
    void readsAProductionEmsSnapshotByAlgorithmAndByParameterId() throws Exception {
        var parameter = productionParameter();
        String parameterPath = "/algorithm-parameters/2000-10-17-deadbeef";
        try (var server = TestEmsServer.respondingPaths(Map.of(
                "/slots/catalog/defaultVariantAndActiveExperiments", slotPayload(),
                "/algorithms/algo-a/1", algorithmResponsePayload("algo-a", "REQUIRED"),
                "/algorithms/algo-a/1/latest-algorithm-parameter", parameter.toString(),
                parameterPath, parameter.toString()));
             var client = new ExperimentManagementServiceClient(server.baseUri(),
                     EMS_CLIENT_CONNECT_TIMEOUT, EMS_CLIENT_READ_TIMEOUT, () -> null)) {
            var slot = client.getDefaultVariantAndActiveExperiments(null, "catalog");
            var selected = client.getAlgorithm(slot.defaultVariant().algorithm().algorithmId());
            var revision = client.getParameterRevision(selected.metadata().latestAlgorithmParameter());
            assertEquals(List.of(revision), selected.parameterRevisions());
            assertEquals("2000-10-17-deadbeef", revision.parameterId());
            assertEquals("s3://test/production.zip", revision.uri());
            assertEquals(revision.uri(), selected.metadata().absoluteS3AlgorithmParameterPath());
            assertEquals(Instant.parse("2000-10-18T00:00:00Z"), revision.trainingCutoffTime());
            assertEquals("snapshot", revision.artifactType());
            assertNull(revision.baseTrainingCutoffTime());
        }
    }

    @Test
    void rejectsIncompleteParameterContracts() throws Exception {
        var noCutoff = productionParameter();
        noCutoff.remove("training_cutoff_time");
        var noInventory = productionParameter().put("artifact_type", "patch");
        var noType = productionParameter();
        noType.putArray("parameter_revisions");
        var baseOnly = productionParameter().put("base_training_cutoff_time", "2000-10-17T00:00:00Z");
        var nullType = productionParameter().putNull("artifact_type");
        for (var invalid : List.of(noCutoff, noInventory, noType, baseOnly, nullType)) {
            try (var server = TestEmsServer.respondingPaths(Map.of(
                    "/algorithms/algo-a/1", algorithmResponsePayload("algo-a", "REQUIRED"),
                    "/algorithms/algo-a/1/latest-algorithm-parameter", invalid.toString()));
                 var client = new ExperimentManagementServiceClient(server.baseUri(),
                         EMS_CLIENT_CONNECT_TIMEOUT, EMS_CLIENT_READ_TIMEOUT, () -> null)) {
                assertThrows(IOException.class, () -> client.getAlgorithm(new AlgorithmId("algo-a", "1")));
            }
        }
    }

    private static ObjectNode productionParameter() throws Exception {
        return (ObjectNode) new ObjectMapper().readTree("""
                {"algorithm_parameter_id":"2000-10-17-deadbeef","algorithm":%s,
                 "created_at":"2000-10-18T01:00:00Z","evaluation_results":"{}",
                 "training_cutoff_time":"2000-10-18T00:00:00Z","absolute_s3_path":"s3://test/production.zip"}
                """.formatted(algorithmPayload("algo-a", "REQUIRED")));
    }

    @Test
    void parameterlessSharedAlgorithmDoesNotRequestAParameter() throws Exception {
        try (TestEmsServer server = TestEmsServer.respondingPaths(Map.of(
                "/algorithms/shared/1", algorithmResponsePayload("shared", "NONE")));
             var client = new ExperimentManagementServiceClient(server.baseUri(),
                     EMS_CLIENT_CONNECT_TIMEOUT, EMS_CLIENT_READ_TIMEOUT, () -> null)) {
            var selected = client.getAlgorithm(new AlgorithmId("shared", "1"));
            assertEquals(false, selected.metadata().hasParameter());
            assertEquals(List.of(), selected.parameterRevisions());
            assertEquals("/algorithms/shared/1", server.requestPath());
        }
    }

    @Test
    void missingRequiredOrWrongIdentityParameterRejectsTheSelection() throws Exception {
        ObjectNode missing = (ObjectNode) new ObjectMapper().readTree(algorithmResponsePayload("shared", "REQUIRED"));
        missing.putNull("latest_algorithm_parameter");
        try (TestEmsServer server = TestEmsServer.respondingPaths(Map.of(
                "/algorithms/shared/1", missing.toString()));
             var client = new ExperimentManagementServiceClient(server.baseUri(),
                     EMS_CLIENT_CONNECT_TIMEOUT, EMS_CLIENT_READ_TIMEOUT, () -> null)) {
            assertThrows(RuntimeException.class, () -> client.getAlgorithm(new AlgorithmId("shared", "1")));
        }
        try (TestEmsServer server = TestEmsServer.respondingPaths(Map.of(
                "/algorithms/shared/1", algorithmResponsePayload("shared", "REQUIRED"),
                "/algorithms/shared/1/latest-algorithm-parameter", """
                        {"algorithm_parameter_id":"p1","artifact_type":"snapshot","training_cutoff_time":"2000-10-18T10:05:00Z","algorithm":%s,"absolute_s3_path":"s3://test/wrong.zip","parameter_revisions":[]}
                        """.formatted(algorithmPayload("other", "REQUIRED"))));
             var client = new ExperimentManagementServiceClient(server.baseUri(),
                     EMS_CLIENT_CONNECT_TIMEOUT, EMS_CLIENT_READ_TIMEOUT, () -> null)) {
            assertThrows(IllegalArgumentException.class,
                    () -> client.getAlgorithm(new AlgorithmId("shared", "1")));
        }
    }

    @Test
    void latestParameterIncludesItsReconstructionRevisions() throws Exception {
        String algorithm = algorithmPayload("shared", "REQUIRED");
        String snapshot = """
                {"algorithm_parameter_id":"s1","artifact_type":"snapshot",
                 "training_cutoff_time":"2000-10-18T10:00:00Z","algorithm":%s,
                 "absolute_s3_path":"s3://test/snapshot.zip"}
                """.formatted(algorithm);
        String patch = """
                {"algorithm_parameter_id":"p1","artifact_type":"patch",
                 "training_cutoff_time":"2000-10-18T10:15:00Z",
                 "base_training_cutoff_time":"2000-10-18T10:00:00Z","algorithm":%s,
                 "absolute_s3_path":"s3://test/patch.zip"}
                """.formatted(algorithm);
        ObjectNode response = (ObjectNode) new ObjectMapper().readTree(patch);
        var revisions = response.putArray("parameter_revisions");
        revisions.add(new ObjectMapper().readTree(snapshot));
        try (TestEmsServer server = TestEmsServer.respondingPaths(Map.of(
                "/algorithms/shared/1", algorithmResponsePayload("shared", "REQUIRED"),
                "/algorithms/shared/1/latest-algorithm-parameter", response.toString()));
             var client = new ExperimentManagementServiceClient(server.baseUri(),
                     EMS_CLIENT_CONNECT_TIMEOUT, EMS_CLIENT_READ_TIMEOUT, () -> null)) {
            var selected = client.getAlgorithm(new AlgorithmId("shared", "1"));
            assertEquals("p1", selected.metadata().latestAlgorithmParameter());
            assertEquals(List.of("s1", "p1"), selected.parameterRevisions().stream().map(r -> r.parameterId()).toList());
            assertEquals("/algorithms/shared/1/latest-algorithm-parameter", server.requestPath());
        }
    }

    @Test
    void readsRegisteredPatchMetadataAndBoundedCatalogue() throws Exception {
        String payload = """
                {"algorithm_parameter_id":"training_cutoff_time_20001018T101500Z-patch",
                 "training_cutoff_time":"2000-10-18T10:15:00Z","artifact_type":"patch",
                 "base_training_cutoff_time":"2000-10-18T10:00:00Z",
                 "algorithm":%s,"absolute_s3_path":"s3://test/patch.zip"}
                """.formatted(algorithmPayload("shared", "REQUIRED"));
        try (TestEmsServer server = TestEmsServer.respondingPaths(Map.of(
                "/algorithm-parameters/training_cutoff_time_20001018T101500Z-patch", payload,
                "/algorithms/shared/1/parameter-revisions", "{\"algorithm_parameters\":[" + payload + "]}",
                "/algorithms/shared/1/latest-snapshot", payload.replace("\"artifact_type\":\"patch\"", "\"artifact_type\":\"snapshot\"")));
             var client = new ExperimentManagementServiceClient(server.baseUri(),
                     EMS_CLIENT_CONNECT_TIMEOUT, EMS_CLIENT_READ_TIMEOUT, () -> null)) {
            var patch = client.getParameterRevision("training_cutoff_time_20001018T101500Z-patch");
            assertEquals("patch", patch.artifactType());
            Instant base = Instant.parse("2000-10-18T10:00:00Z");
            Instant target = Instant.parse("2000-10-18T10:15:00Z");
            assertEquals(base, patch.baseTrainingCutoffTime());
            assertEquals(List.of(patch), client.getParameterRevisions(new AlgorithmId("shared", "1"), base, target));
            assertEquals("snapshot", client.getLatestSnapshot(new AlgorithmId("shared", "1"), target).artifactType());
        }
    }

    @Test
    void noEligibleSnapshotIsEmptyButUnknownAlgorithmStillFails() throws Exception {
        try (var server = TestEmsServer.responding(204, "");
             var client = new ExperimentManagementServiceClient(server.baseUri(),
                     EMS_CLIENT_CONNECT_TIMEOUT, EMS_CLIENT_READ_TIMEOUT, () -> null)) {
            assertEquals(null, client.getLatestSnapshot(new AlgorithmId("shared", "1"), Instant.EPOCH));
        }
        try (var server = TestEmsServer.responding(404, "unknown algorithm");
             var client = new ExperimentManagementServiceClient(server.baseUri(),
                     EMS_CLIENT_CONNECT_TIMEOUT, EMS_CLIENT_READ_TIMEOUT, () -> null)) {
            assertThrows(RuntimeException.class,
                    () -> client.getLatestSnapshot(new AlgorithmId("missing", "1"), Instant.EPOCH));
        }
    }

    private static String algorithmPayload(String name, String mode) {
        return """
                {"algorithm_name":"%s","algorithm_version":"1","state":"ACTIVE",
                 "absolute_s3_jar_path":"s3://test/shared.jar","algorithm_training_image_name":"training:1",
                 "parameter_mode":"%s"}
                """.formatted(name, mode);
    }

    private static String algorithmResponsePayload(String name, String mode) throws Exception {
        ObjectNode result = (ObjectNode) new ObjectMapper().readTree(algorithmPayload(name, mode));
        if (mode.equals("REQUIRED")) {
            ObjectNode parameter = result.putObject("latest_algorithm_parameter");
            parameter.put("algorithm_parameter_id", "p1");
            parameter.put("absolute_s3_algorithm_parameter_path", "s3://test/shared-p1.zip");
        } else {
            result.putNull("latest_algorithm_parameter");
        }
        return result.toString();
    }

    @Test
    void generatedServingOperationDefinesMethodResponseAndEncodedUri() {
        assertEquals("GET", GetDefaultVariantAndActiveExperimentsOperation.HTTP_METHOD);
        assertEquals(SlotActiveInfo.class, GetDefaultVariantAndActiveExperimentsOperation.RESPONSE_TYPE);
        assertEquals(
                URI.create("https://ems.example/slots/catalog%20relevance%2Fblue/defaultVariantAndActiveExperiments"),
                GetDefaultVariantAndActiveExperimentsOperation.resolve(
                        URI.create("https://ems.example"),
                        "catalog relevance/blue"));
    }

    @Test
    void fetchesSlotPayloadAndSendsExpectedHeaders() throws Exception {
        try (TestEmsServer server = TestEmsServer.responding(200, slotPayload())) {
            final ExperimentManagementServiceClient emsClient = new ExperimentManagementServiceClient(
                    server.baseUri(),
                    EMS_CLIENT_CONNECT_TIMEOUT,
                    EMS_CLIENT_READ_TIMEOUT,
                    () -> "test-token");

            final Slot slot = emsClient.getDefaultVariantAndActiveExperiments("catalog relevance");

            assertEquals("salt-1", slot.slotSalt());
            assertEquals(100, slot.totalNumberOfShards());
            assertEquals(
                    "/slots/catalog%20relevance/defaultVariantAndActiveExperiments",
                    server.requestPath());
            assertEquals("GET", server.requestMethod());
            assertEquals("application/json", server.header("Accept"));
            assertEquals("Bearer test-token", server.header("Authorization"));
        }
    }

    @Test
    void fetchesProjectScopedSlotPayloadWhenProjectIsProvided() throws Exception {
        try (TestEmsServer server = TestEmsServer.responding(200, slotPayload())) {
            final ExperimentManagementServiceClient emsClient = new ExperimentManagementServiceClient(
                    server.baseUri(),
                    EMS_CLIENT_CONNECT_TIMEOUT,
                    EMS_CLIENT_READ_TIMEOUT,
                    () -> "test-token");

            final Slot slot = emsClient.getDefaultVariantAndActiveExperiments("proposal-001", "catalog relevance");

            assertEquals("salt-1", slot.slotSalt());
            assertEquals(
                    "/projects/proposal-001/slots/catalog%20relevance/defaultVariantAndActiveExperiments",
                    server.requestPath());
            assertEquals("GET", server.requestMethod());
            assertEquals("Bearer test-token", server.header("Authorization"));
        }
    }

    @Test
    void missingProjectCannotResolveToAnExistingGlobalSlot() throws Exception {
        try (var server = TestEmsServer.respondingPaths(Map.of(
                "/slots/catalog/defaultVariantAndActiveExperiments", slotPayload()));
             var client = new ExperimentManagementServiceClient(server.baseUri(),
                     EMS_CLIENT_CONNECT_TIMEOUT, EMS_CLIENT_READ_TIMEOUT, () -> null)) {
            var missing = assertThrows(SlotNotFoundException.class,
                    () -> client.getDefaultVariantAndActiveExperiments("proposal-1-0-0", "catalog"));
            assertEquals("proposal-1-0-0/catalog", missing.slotName());
            assertEquals("/projects/proposal-1-0-0/slots/catalog/defaultVariantAndActiveExperiments",
                    server.requestPath());
        }
    }

    @Test
    void fetchesCanonicalSlotDocumentForSnapshotExport() throws Exception {
        try (TestEmsServer server = TestEmsServer.responding(200, slotPayload())) {
            final ExperimentManagementServiceClient emsClient = new ExperimentManagementServiceClient(
                    server.baseUri(),
                    EMS_CLIENT_CONNECT_TIMEOUT,
                    EMS_CLIENT_READ_TIMEOUT,
                    () -> "snapshot-token");

            final SlotActiveInfo document = emsClient.getDefaultVariantAndActiveExperimentsDocument("catalog");

            assertEquals("salt-1", document.slotSalt());
            assertEquals("algo-a", document.defaultVariant().algorithm().algorithmName());
            assertEquals("Bearer snapshot-token", server.header("Authorization"));
            assertEquals(server.baseUri(), emsClient.baseUri());
        }
    }

    @Test
    void generatedVariantAcceptsTheRequiredSingletonAlgorithm() {
        final SlotActiveInfoAlgorithmResponse first = activeAlgorithm("algo-a", "1.0.0");

        final SlotActiveInfoVariantResponse singleton =
                new SlotActiveInfoVariantResponse(1, first, Instant.EPOCH, true, true, 100);

        assertEquals(first, singleton.algorithm());
    }

    @Test
    void generatedVariantRejectsMissingAlgorithm() {
        assertThrows(
                NullPointerException.class,
                () -> new SlotActiveInfoVariantResponse(1, null, Instant.EPOCH, true, true, 100));
    }

    @Test
    void omitsAuthorizationHeaderWhenTokenIsBlank() throws Exception {
        try (TestEmsServer server = TestEmsServer.responding(200, slotPayload())) {
            final Supplier<String> blankTokenSupplier = () -> " ";
            final ExperimentManagementServiceClient emsClient = new ExperimentManagementServiceClient(
                    server.baseUri(),
                    EMS_CLIENT_CONNECT_TIMEOUT,
                    EMS_CLIENT_READ_TIMEOUT,
                    blankTokenSupplier);

            emsClient.getDefaultVariantAndActiveExperiments("catalog");

            assertEquals(List.of(), server.headers().getOrDefault("Authorization", List.of()));
        }
    }

    @Test
    void throwsWhenEmsReturnsNonSuccessStatus() throws Exception {
        try (TestEmsServer server = TestEmsServer.responding(500, "{\"message\":\"bad slot\"}")) {
            final ExperimentManagementServiceClient emsClient = new ExperimentManagementServiceClient(
                    server.baseUri(),
                    EMS_CLIENT_CONNECT_TIMEOUT,
                    EMS_CLIENT_READ_TIMEOUT,
                    () -> "test-token");

            final RuntimeException exception = assertThrows(
                    RuntimeException.class,
                    () -> emsClient.getDefaultVariantAndActiveExperiments("missing-slot"));

            assertEquals(
                    "Call to EMS failed with error message: {\"message\":\"bad slot\"}",
                    exception.getMessage());
        }
    }

    @Test
    void reportsAnUnknownSlotAsNotFoundRatherThanAGenericFailure() throws Exception {
        try (TestEmsServer server = TestEmsServer.responding(404, "{\"message\":\"no such slot\"}")) {
            final ExperimentManagementServiceClient emsClient = new ExperimentManagementServiceClient(
                    server.baseUri(),
                    EMS_CLIENT_CONNECT_TIMEOUT,
                    EMS_CLIENT_READ_TIMEOUT,
                    () -> "test-token");

            final SlotNotFoundException exception = assertThrows(
                    SlotNotFoundException.class,
                    () -> emsClient.getDefaultVariantAndActiveExperiments("missing-slot"));

            assertEquals("missing-slot", exception.slotName());
        }
    }

    private static String slotPayload() {
        return """
                {
                  "slot_salt": "salt-1",
                  "total_number_of_shards": 100,
                  "default_variant": {
                    "variant_id": 1,
                    "algorithm": {
                      "algorithm_name": "algo-a",
                      "algorithm_version": "1",
                      "latest_algorithm_parameter": "param-1",
                      "absolute_s3_algorithm_jar_path": "s3://bucket/algo-a.jar",
                      "absolute_s3_algorithm_parameter_path": "s3://bucket/param-1.zip"
                    },
                    "created_at": "2000-04-11T10:15:30Z",
                    "is_control": true,
                    "is_default": true,
                    "shard_allocation_ratio": 100
                  },
                  "experiments": [],
                  "user_forced_assignments": []
                }
                """;
    }

    private static SlotActiveInfoAlgorithmResponse activeAlgorithm(String name, String version) {
        return new SlotActiveInfoAlgorithmResponse(
                name,
                version,
                "parameter",
                "s3://bucket/algorithm.jar",
                "s3://bucket/parameter.zip");
    }

    private static final class TestEmsServer implements AutoCloseable {
        private final HttpServer server;
        private final AtomicReference<CapturedRequest> request = new AtomicReference<>();

        private TestEmsServer(final HttpServer server) {
            this.server = server;
        }

        private static TestEmsServer responding(final int statusCode, final String responseBody) throws Exception {
            final HttpServer server = HttpServer.create(
                    new InetSocketAddress(InetAddress.getLoopbackAddress(), 0),
                    0);
            final TestEmsServer testServer = new TestEmsServer(server);
            server.createContext("/", exchange -> testServer.handle(exchange, statusCode, responseBody));
            server.start();
            return testServer;
        }

        private static TestEmsServer respondingPaths(Map<String, String> documents) throws Exception {
            final HttpServer server = HttpServer.create(new InetSocketAddress(InetAddress.getLoopbackAddress(), 0), 0);
            final TestEmsServer testServer = new TestEmsServer(server);
            server.createContext("/", exchange -> {
                String body = documents.get(exchange.getRequestURI().getRawPath());
                testServer.handle(exchange, body == null ? 404 : 200, body == null ? "missing" : body);
            });
            server.start();
            return testServer;
        }

        private void handle(
                final HttpExchange exchange,
                final int statusCode,
                final String responseBody) throws java.io.IOException {
            request.set(new CapturedRequest(
                    exchange.getRequestMethod(),
                    exchange.getRequestURI().getRawPath(),
                    Map.copyOf(exchange.getRequestHeaders())));
            final byte[] responseBytes = responseBody.getBytes(StandardCharsets.UTF_8);
            exchange.getResponseHeaders().set("Content-Type", "application/json");
            exchange.sendResponseHeaders(statusCode, responseBytes.length);
            try (OutputStream responseStream = exchange.getResponseBody()) {
                responseStream.write(responseBytes);
            }
        }

        private URI baseUri() {
            return URI.create("http://" + server.getAddress().getHostString() + ":" + server.getAddress().getPort());
        }

        private String requestMethod() {
            return request.get().method();
        }

        private String requestPath() {
            return request.get().path();
        }

        private String header(final String name) {
            final List<String> values = headers().get(name);
            return values == null || values.isEmpty() ? null : values.getFirst();
        }

        private Map<String, List<String>> headers() {
            return request.get().headers();
        }

        @Override
        public void close() {
            server.stop(0);
        }
    }

    private record CapturedRequest(String method, String path, Map<String, List<String>> headers) {
    }
}
