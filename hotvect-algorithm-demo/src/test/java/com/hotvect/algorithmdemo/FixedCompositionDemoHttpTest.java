package com.hotvect.algorithmdemo;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.AlgorithmInstance;
import com.hotvect.api.algodefinition.common.CompositeAlgorithmFactory;
import com.hotvect.api.codec.common.ExampleDecoder;
import com.hotvect.api.data.AvailableAction;
import com.hotvect.api.data.ranking.OfflineRankingRequest;
import com.hotvect.api.data.ranking.RankingDecision;
import com.hotvect.api.data.ranking.RankingExample;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.ranking.RankingResponse;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.execution.InputSemantic;
import com.hotvect.onlineutils.experimentmanagement.algodownload.ArtifactUriAlgorithmDownloadClient;
import com.hotvect.onlineutils.serving.FixedCompositionRuntime;
import com.hotvect.serve.ServeApplication;
import com.hotvect.serve.ServerExtension;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import java.io.InputStream;
import java.net.ServerSocket;
import java.net.URI;
import java.net.http.HttpClient;
import java.net.http.HttpRequest;
import java.net.http.HttpResponse;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.TreeSet;
import java.util.jar.JarEntry;
import java.util.jar.JarOutputStream;
import java.util.zip.ZipEntry;
import java.util.zip.ZipOutputStream;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertTrue;

/** Exercises the browser-demo HTTP boundary with the same complete graph used by offline replay. */
class FixedCompositionDemoHttpTest {
    private static final ObjectMapper JSON = new ObjectMapper();

    @TempDir
    Path temporaryDirectory;

    @Test
    void demoUiMatchesOfflineFixedCompositionForEachSharedStateVersion() throws Exception {
        Path rootJar = artifact("root.jar", "root-algorithm-definition.json", """
                {"algorithm_name":"root","algorithm_version":"1",\
                "algorithm_factory_classname":"%s",\
                "decoder_factory_classname":"%s",\
                "dependencies":{"state@1":{"scope":"shared"}}}
                """.formatted(ParentFactory.class.getName(), ParentDecoderFactory.class.getName()));
        Path stateJar = artifact("state.jar", "state-algorithm-definition.json", """
                {"algorithm_name":"state","algorithm_version":"1",\
                "algorithm_factory_classname":"%s"}
                """.formatted(StateFactory.class.getName()));
        Path rootParameters = parameters("root", "root-p1", Map.of());

        for (String stateValue : List.of("published-v1", "published-v2")) {
            Path stateParameters = parameters("state", stateValue, Map.of("value.txt", stateValue));
            Path composition = composition(rootJar, rootParameters, stateJar, stateParameters, stateValue);
            OfflineResult offline = offline(composition);

            int port = unusedPort();
            Options options = new Options();
            options.compositions = List.of(composition.toFile());
            options.ui = true;
            options.sourcePath = Files.createDirectory(temporaryDirectory.resolve("examples-" + stateValue)).toFile();
            options.host = "127.0.0.1";
            options.port = port;
            options.maxRequestMiB = 1;

            DemoUiExtension demoUi = new DemoUiExtension(options);
            List<ServerExtension> extensions = List.of(
                    new DemoExecutionExtension(demoUi.actionMetadata()),
                    demoUi);
            try (ServeApplication server = new ServeApplication(options, extensions, true)) {
                server.start();
                HttpClient client = HttpClient.newHttpClient();
                HttpResponse<String> ui = client.send(
                        HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + port + "/")).GET().build(),
                        HttpResponse.BodyHandlers.ofString());
                assertEquals(200, ui.statusCode());

                HttpResponse<String> served = client.send(
                        HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + port + "/api/demo/run"))
                                .header("Content-Type", "application/json")
                                .POST(HttpRequest.BodyPublishers.ofString("{\"example_json\":{}}"))
                                .build(),
                        HttpResponse.BodyHandlers.ofString());
                assertEquals(200, served.statusCode(), served.body());

                JsonNode response = JSON.readTree(served.body());
                JsonNode decision = response.required("decisions").get(0);
                assertEquals(offline.stateValue(), decision.required("additional_properties").required("state").asText());
                assertEquals(offline.score(), decision.required("score").doubleValue());
                assertEquals(offline.runtimeId(), response.required("algorithm_runtime_id").asText());
            }
        }
    }

    @Test
    void demoUiServesEachSlotBoundCompositionAsItsOwnRuntime() throws Exception {
        Path rootJar = artifact("slot-root.jar", "root-algorithm-definition.json", """
                {"algorithm_name":"root","algorithm_version":"1",\
                "algorithm_factory_classname":"%s",\
                "decoder_factory_classname":"%s",\
                "dependencies":{"state@1":{"scope":"shared"}}}
                """.formatted(ParentFactory.class.getName(), ParentDecoderFactory.class.getName()));
        Path stateJar = artifact("slot-state.jar", "state-algorithm-definition.json", """
                {"algorithm_name":"state","algorithm_version":"1",\
                "algorithm_factory_classname":"%s"}
                """.formatted(StateFactory.class.getName()));
        Path rootParameters = parameters("root", "slot-root-p1", Map.of());
        JsonNode slotRootDefinition = JSON.readTree("""
                {"algorithm_name":"root","algorithm_version":"1",\
                "algorithm_factory_classname":"%s",\
                "decoder_factory_classname":"%s",\
                "dependencies":{"state":{"scope":"slot"}}}
                """.formatted(ParentFactory.class.getName(), ParentDecoderFactory.class.getName()));
        List<Path> compositions = new ArrayList<>();
        for (String stateValue : List.of("published-v1", "published-v2")) {
            Path stateParameters = parameters("state", "slot-" + stateValue, Map.of("value.txt", stateValue));
            Path composition = composition(rootJar, rootParameters, stateJar, stateParameters, "slot-" + stateValue);
            ObjectNode document = (ObjectNode) JSON.readTree(composition.toFile());
            document.putObject("slot_bindings").put("state", "state@1");
            document.set("root_definition", slotRootDefinition);
            JSON.writeValue(composition.toFile(), document);
            compositions.add(composition);
        }

        int port = unusedPort();
        Options options = new Options();
        options.compositions = compositions.stream().map(Path::toFile).toList();
        options.ui = true;
        options.sourcePath = Files.createDirectory(temporaryDirectory.resolve("examples-slots")).toFile();
        options.host = "127.0.0.1";
        options.port = port;
        options.maxRequestMiB = 1;
        DemoUiExtension demoUi = new DemoUiExtension(options);
        try (ServeApplication server = new ServeApplication(
                options, List.of(new DemoExecutionExtension(demoUi.actionMetadata()), demoUi), true)) {
            server.start();
            HttpClient client = HttpClient.newHttpClient();
            JsonNode metadata = JSON.readTree(client.send(
                    HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + port + "/api/metadata")).GET().build(),
                    HttpResponse.BodyHandlers.ofString()).body());
            JsonNode runtimes = metadata.required("runtimes");
            assertEquals(2, runtimes.size());
            Map<String, String> stateByRuntime = new HashMap<>();
            for (JsonNode runtime : runtimes) {
                assertEquals("state@1", runtime.required("slot_bindings").required("state").asText());
                assertTrue(compositions.stream().anyMatch(path ->
                        path.toAbsolutePath().toString().equals(runtime.required("composition_path").asText())));
                JsonNode dependency = runtime.required("dependencies").get(0);
                assertEquals("state", dependency.required("name").asText());
                assertTrue(dependency.required("slot").booleanValue());
                assertEquals("state@1", dependency.required("algorithm_id").asText());

                String runtimeId = runtime.required("algorithm_runtime_id").asText();
                HttpResponse<String> served = client.send(
                        HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + port + "/api/demo/run"))
                                .header("Content-Type", "application/json")
                                .POST(HttpRequest.BodyPublishers.ofString(JSON.writeValueAsString(Map.of(
                                        "example_json", Map.of(),
                                        "algorithm_runtime_id", runtimeId))))
                                .build(),
                        HttpResponse.BodyHandlers.ofString());
                assertEquals(200, served.statusCode(), served.body());
                JsonNode response = JSON.readTree(served.body());
                assertEquals(runtimeId, response.required("algorithm_runtime_id").asText());
                stateByRuntime.put(runtimeId, response.required("decisions").get(0)
                        .required("additional_properties").required("state").asText());
                assertTrue(dependency.required("parameter_id").asText()
                        .endsWith(stateByRuntime.get(runtimeId)));
            }
            assertEquals(Set.of("published-v1", "published-v2"), Set.copyOf(stateByRuntime.values()));

            HttpResponse<String> compared = client.send(
                    HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + port + "/api/demo/compare"))
                            .header("Content-Type", "application/json")
                            .POST(HttpRequest.BodyPublishers.ofString("{\"example_json\":{}}"))
                            .build(),
                    HttpResponse.BodyHandlers.ofString());
            assertEquals(200, compared.statusCode(), compared.body());
            Set<String> titles = new TreeSet<>();
            JSON.readTree(compared.body()).required("views").forEach(view -> titles.add(view.required("title").asText()));
            assertEquals(Set.of(
                    "composition-slot-published-v1 · root@1 / training_cutoff_time_20000923T000000Z-slot-root-p1",
                    "composition-slot-published-v2 · root@1 / training_cutoff_time_20000923T000000Z-slot-root-p1"),
                    titles);
        }
    }

    @Test
    void demoUiTitlesHyperparameterVariantsByTheirHyperparameterId() throws Exception {
        String rootDefinition = """
                {"algorithm_name":"root","algorithm_version":"1",\
                "algorithm_factory_classname":"%s",\
                "decoder_factory_classname":"%s",\
                "dependencies":{"state@1":{"scope":"shared"}}}
                """.formatted(ParentFactory.class.getName(), ParentDecoderFactory.class.getName());
        Path rootJar = artifact("variant-root.jar", "root-algorithm-definition.json", rootDefinition);
        Path stateJar = artifact("variant-state.jar", "state-algorithm-definition.json", """
                {"algorithm_name":"state","algorithm_version":"1",\
                "algorithm_factory_classname":"%s"}
                """.formatted(StateFactory.class.getName()));
        Path rootParameters = parameters("root", "variant-root-p1", Map.of());
        Path stateParameters = parameters("state", "variant-state", Map.of("value.txt", "shared"));
        List<Path> compositions = new ArrayList<>();
        for (String variant : List.of("term", "semantic")) {
            Path composition = composition(rootJar, rootParameters, stateJar, stateParameters, "variant-" + variant);
            ObjectNode document = (ObjectNode) JSON.readTree(composition.toFile());
            document.set("root_definition", ((ObjectNode) JSON.readTree(rootDefinition)).put("hyperparameter_version", variant));
            JSON.writeValue(composition.toFile(), document);
            compositions.add(composition);
        }

        int port = unusedPort();
        Options options = new Options();
        options.compositions = compositions.stream().map(Path::toFile).toList();
        options.ui = true;
        options.sourcePath = Files.createDirectory(temporaryDirectory.resolve("examples-variants")).toFile();
        options.host = "127.0.0.1";
        options.port = port;
        options.maxRequestMiB = 1;
        DemoUiExtension demoUi = new DemoUiExtension(options);
        try (ServeApplication server = new ServeApplication(
                options, List.of(new DemoExecutionExtension(demoUi.actionMetadata()), demoUi), true)) {
            server.start();
            HttpResponse<String> compared = HttpClient.newHttpClient().send(
                    HttpRequest.newBuilder(URI.create("http://127.0.0.1:" + port + "/api/demo/compare"))
                            .header("Content-Type", "application/json")
                            .POST(HttpRequest.BodyPublishers.ofString("{\"example_json\":{}}"))
                            .build(),
                    HttpResponse.BodyHandlers.ofString());
            assertEquals(200, compared.statusCode(), compared.body());
            Set<String> titles = new TreeSet<>();
            JSON.readTree(compared.body()).required("views").forEach(view -> titles.add(view.required("title").asText()));
            assertEquals(Set.of(
                    "root@1-semantic / training_cutoff_time_20000923T000000Z-variant-root-p1",
                    "root@1-term / training_cutoff_time_20000923T000000Z-variant-root-p1"),
                    titles);
        }
    }

    private OfflineResult offline(Path composition) throws Exception {
        try (FixedCompositionRuntime runtime = FixedCompositionRuntime.builder()
                .composition(composition)
                .scratchDirectory(Files.createDirectory(temporaryDirectory.resolve("offline-" + composition.getFileName())))
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .executionContext(ExecutionContext.batch(InputSemantic.OFFLINE))
                .build()) {
            RankingRequest<String, String> request = request();
            @SuppressWarnings("unchecked")
            RankingResponse<String> response = (RankingResponse<String>) runtime.invoke(request);
            RankingDecision<String> decision = response.rankingDecisions().getFirst();
            return new OfflineResult(
                    runtime.runtimeId().value(),
                    (String) decision.additionalProperties().get("state"),
                    decision.score());
        }
    }

    private Path artifact(String name, String definitionName, String definition) throws Exception {
        Path artifact = temporaryDirectory.resolve(name);
        try (JarOutputStream jar = new JarOutputStream(Files.newOutputStream(artifact))) {
            jar.putNextEntry(new JarEntry(definitionName));
            jar.write(definition.getBytes(StandardCharsets.UTF_8));
            jar.closeEntry();
        }
        return artifact;
    }

    private Path parameters(String algorithm, String parameterId, Map<String, String> members) throws Exception {
        Path output = temporaryDirectory.resolve(algorithm + "-" + parameterId + ".zip");
        try (ZipOutputStream zip = new ZipOutputStream(Files.newOutputStream(output))) {
            zip.putNextEntry(new ZipEntry(algorithm + "/algorithm-parameters.json"));
            zip.write(("""
                    {"algorithm_name":"%s","algorithm_version":"1",\
                    "parameter_id":"training_cutoff_time_20000923T000000Z-%s","ran_at":"2000-09-23T00:00:00Z",\
                    "training_cutoff_time":"2000-09-23T00:00:00Z"}
                    """).formatted(algorithm, parameterId).getBytes(StandardCharsets.UTF_8));
            zip.closeEntry();
            for (Map.Entry<String, String> member : members.entrySet()) {
                zip.putNextEntry(new ZipEntry(algorithm + "/" + member.getKey()));
                zip.write(member.getValue().getBytes(StandardCharsets.UTF_8));
                zip.closeEntry();
            }
        }
        return output;
    }

    private Path composition(
            Path rootJar,
            Path rootParameters,
            Path stateJar,
            Path stateParameters,
            String stateValue) throws Exception {
        Path composition = temporaryDirectory.resolve("composition-" + stateValue + ".json");
        Files.writeString(composition, """
                {"root":"root@1","algorithms":{
                "root@1":{"jar_uri":"%s","parameter":{"uri":"%s"}},
                "state@1":{"jar_uri":"%s","parameter":{"uri":"%s"}}
                },"slot_bindings":{}}
                """.formatted(rootJar.toUri(), rootParameters.toUri(), stateJar.toUri(), stateParameters.toUri()));
        return composition;
    }

    private static RankingRequest<String, String> request() {
        return OfflineRankingRequest.ofAvailableActions(
                "fixed-composition-example",
                "shared",
                List.of(AvailableAction.of("candidate", "action")));
    }

    private static int unusedPort() throws Exception {
        try (ServerSocket socket = new ServerSocket(0)) {
            return socket.getLocalPort();
        }
    }

    private record OfflineResult(String runtimeId, String stateValue, Double score) {
    }

    public static final class ParentDecoderFactory implements java.util.function.Function<Optional<JsonNode>, ExampleDecoder<?>> {
        @Override
        public ExampleDecoder<?> apply(Optional<JsonNode> ignored) {
            return input -> List.of(new RankingExample<>("fixed-composition-example", request(), List.of()));
        }
    }

    public static final class ParentFactory implements CompositeAlgorithmFactory<RankerWithState> {
        @Override
        public RankerWithState create(
                ExecutionContext executionContext,
                Optional<com.hotvect.api.algodefinition.storage.LocalStateStorage> localStateStorage,
                Optional<JsonNode> hyperparameters,
                Map<String, InputStream> parameters,
                AlgorithmDependencies dependencies) {
            AlgorithmInstance<?> state = dependencies.asMap().get("state");
            return new RankerWithState(((State) state.algorithm()).value());
        }
    }

    public static final class StateFactory implements CompositeAlgorithmFactory<State> {
        @Override
        public State create(
                ExecutionContext executionContext,
                Optional<com.hotvect.api.algodefinition.storage.LocalStateStorage> localStateStorage,
                Optional<JsonNode> hyperparameters,
                Map<String, InputStream> parameters,
                AlgorithmDependencies dependencies) {
            try (InputStream state = parameters.get("value.txt")) {
                return new State(new String(state.readAllBytes(), StandardCharsets.UTF_8));
            } catch (Exception failure) {
                throw new IllegalStateException("Could not read state parameter", failure);
            }
        }
    }

    public record State(String value) implements com.hotvect.api.algorithms.Algorithm {
    }

    public record RankerWithState(String state) implements com.hotvect.api.algorithms.Ranker<String, String> {
        @Override
        public RankingResponse<String> rank(RankingRequest<String, String> request) {
            return RankingResponse.newResponse(List.of(RankingDecision.builder(
                            request.actions().getFirst().actionId(),
                            0,
                            request.actions().getFirst().action())
                    .withScore(state.equals("published-v1") ? 0.1 : 0.2)
                    .withAdditionalProperties(Map.of("state", state))
                    .build()));
        }
    }
}
