package com.hotvect.serve;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.google.common.reflect.TypeToken;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmInstance;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.ranking.SimpleRankerFactory;
import com.hotvect.api.algorithms.Algorithm;
import com.hotvect.api.algorithms.Ranker;
import com.hotvect.api.codec.common.ExampleDecoder;
import com.hotvect.api.data.ranking.RankingResponse;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import java.io.File;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.function.Function;
import java.util.jar.JarEntry;
import java.util.jar.JarOutputStream;
import java.util.zip.ZipEntry;
import java.util.zip.ZipOutputStream;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

class LocalRuntimeCatalogTest {
    @TempDir
    Path temporaryDirectory;

    @Test
    void selectsLocalRuntimeBySortedAlgorithmRuntimeId() throws Exception {
        try (AlgorithmRuntime runtimeB = testRuntime("b-params", "hp-b");
             AlgorithmRuntime runtimeA = testRuntime("a-params", "hp-a")) {
            LocalRuntimeCatalog catalog = LocalRuntimeCatalog.fromLoadedRuntimes(List.of(runtimeB, runtimeA));
            try (catalog) {
                assertEquals(runtimeA.identity().value(), catalog.selectOrDefault(null).identity().value());
                assertEquals(runtimeB.identity().value(), catalog.selectOrDefault(runtimeB.identity().value()).identity().value());

                ObjectNode metadata = JsonNodeFactory.instance.objectNode();
                RuntimeMetadataJson.addRuntimes(metadata, catalog.runtimes());
                assertEquals(runtimeA.identity().value(), metadata.get("runtimes").get(0).get("algorithm_runtime_id").asText());
                assertEquals(runtimeB.identity().value(), metadata.get("runtimes").get(1).get("algorithm_runtime_id").asText());
            }
        }
    }

    @Test
    void rejectsUnknownAlgorithmRuntimeId() throws Exception {
        try (AlgorithmRuntime runtime = testRuntime("a-params", "hp-a")) {
            LocalRuntimeCatalog catalog = LocalRuntimeCatalog.fromLoadedRuntimes(List.of(runtime));
            try (catalog) {
                ContractViolationException error = assertThrows(
                        ContractViolationException.class,
                        () -> catalog.selectOrDefault("missing-runtime"));
                assertEquals("Unknown algorithm_runtime_id: missing-runtime", error.getMessage());
            }
        }
    }

    @Test
    void loadsOneFixedCompositionAndPreservesItsRuntimeIdentity() throws Exception {
        Path artifact = temporaryDirectory.resolve("algorithm.jar");
        try (JarOutputStream jar = new JarOutputStream(Files.newOutputStream(artifact))) {
            jar.putNextEntry(new JarEntry("fixed-root-algorithm-definition.json"));
            jar.write(("""
                    {"algorithm_name":"fixed-root","algorithm_version":"1",\
                    "algorithm_factory_classname":"%s"}
                    """).formatted(FixedRootFactory.class.getName()).getBytes(StandardCharsets.UTF_8));
            jar.closeEntry();
        }
        Path parameters = temporaryDirectory.resolve("fixed-root.zip");
        try (ZipOutputStream zip = new ZipOutputStream(Files.newOutputStream(parameters))) {
            zip.putNextEntry(new ZipEntry("fixed-root/algorithm-parameters.json"));
            zip.write("""
                    {"algorithm_name":"fixed-root","algorithm_version":"1",\
                    "parameter_id":"training_cutoff_time_20000922T000000Z-published-p1","ran_at":"2000-09-23T00:00:00Z",\
                    "training_cutoff_time":"2000-09-22T00:00:00Z"}
                    """.getBytes(StandardCharsets.UTF_8));
            zip.closeEntry();
        }
        Path composition = temporaryDirectory.resolve("composition.json");
        Files.writeString(composition, """
                {"root":"fixed-root@1","algorithms":{"fixed-root@1":{
                "jar_uri":"%s","parameter":{"uri":"%s"}}},"slot_bindings":{}}
                """.formatted(artifact.toUri(), parameters.toUri()));

        ServerOptions options = new ServerOptions();
        options.compositions = List.of(composition.toFile());
        try (LocalRuntimeCatalog catalog = LocalRuntimeCatalog.create(options)) {
            AlgorithmRuntime runtime = catalog.selectOrDefault(null);
            assertEquals("fixed-root@1@training_cutoff_time_20000922T000000Z-published-p1", runtime.identity().value());
            assertEquals("training_cutoff_time_20000922T000000Z-published-p1", runtime.getAlgorithmParameterMetadataOrNull().parameterId());
            assertTrue(runtime.algorithmInstance().algorithm() instanceof Ranker<?, ?>);
        }
    }

    @Test
    void rejectsCompositionCombinedWithAnyOtherRuntimeSource() {
        ServerOptions options = new ServerOptions();
        options.compositions = List.of(new File("composition.json"));
        options.algorithmJar = new File("algorithm.jar");

        IllegalArgumentException error = assertThrows(
                IllegalArgumentException.class,
                () -> LocalRuntimeCatalog.create(options));

        assertEquals("--algorithm-jar, --algorithm-name, --algorithm-override and --parameter-path "
                + "are only supported in single-runtime mode", error.getMessage());
    }

    private static AlgorithmRuntime testRuntime(String parameterId, String hyperparameterVersion) throws Exception {
        AlgorithmId algorithmId = new AlgorithmId("test-algorithm", "1.2.3");
        AlgorithmDefinition definition = new AlgorithmDefinition(
                rawAlgorithmDefinition(algorithmId, hyperparameterVersion),
                algorithmId,
                Map.of(),
                null,
                TestDecoderFactory.class.getName(),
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
                algorithmId,
                parameterId,
                Instant.parse("2000-05-02T10:15:30Z"),
                Optional.of(Instant.parse("2000-05-01T00:00:00Z")));
        return new AlgorithmRuntime(new AlgorithmInstance<>(
                definition,
                parameterMetadata,
                new TestAlgorithm(),
                TypeToken.of(TestAlgorithm.class)),
                TestAlgorithm.class.getClassLoader());
    }

    private static ObjectNode rawAlgorithmDefinition(AlgorithmId algorithmId, String hyperparameterVersion) {
        ObjectNode raw = JsonNodeFactory.instance.objectNode();
        raw.put("algorithm_name", algorithmId.algorithmName());
        raw.put("algorithm_version", algorithmId.algorithmVersion());
        raw.put("hyperparameter_version", hyperparameterVersion);
        raw.put("git_describe", "v1.2.3-4-gabcdef");
        raw.put("decoder_factory_classname", TestDecoderFactory.class.getName());
        return raw;
    }

    public static final class TestAlgorithm implements Algorithm {
    }

    public static final class TestDecoderFactory implements Function<Optional<JsonNode>, ExampleDecoder<?>> {
        @Override
        public ExampleDecoder<?> apply(Optional<JsonNode> ignored) {
            return input -> List.of();
        }
    }

    public static final class FixedRootFactory implements SimpleRankerFactory<String, String> {
        @Override
        @SuppressWarnings("removal")
        public Ranker<String, String> apply(Optional<JsonNode> ignored) {
            return request -> RankingResponse.newResponse(List.of());
        }
    }
}
