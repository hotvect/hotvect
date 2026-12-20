package com.hotvect.offlineutils.commandline;

import com.fasterxml.jackson.databind.JsonNode;
import com.google.common.reflect.TypeToken;
import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.common.ExampleEncoderFactory;
import com.hotvect.api.algodefinition.common.NonCompositeAlgorithmFactory;
import com.hotvect.api.algodefinition.common.RewardFunction;
import com.hotvect.api.algodefinition.state.NonCompositeStateFactory;
import com.hotvect.api.algodefinition.ranking.RankingTransformer;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.ranking.TransformedAction;
import com.hotvect.api.algorithms.Algorithm;
import com.hotvect.api.codec.common.ExampleEncoder;
import com.hotvect.api.data.Namespace;
import com.hotvect.api.data.ranking.RankingExample;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.transformation.CompositeTransformerFactory;
import com.hotvect.onlineutils.experimentmanagement.algodownload.ArtifactUriAlgorithmDownloadClient;
import com.hotvect.onlineutils.serving.FixedFeatureExtractionRuntime;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import com.hotvect.onlineutils.serving.OfflineRoot;
import com.hotvect.utils.AlgorithmDefinitionReader;
import com.hotvect.api.execution.InputSemantic;
import org.junit.jupiter.api.io.TempDir;
import picocli.CommandLine;

import java.io.InputStream;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.SortedSet;
import java.util.TreeSet;
import java.util.jar.JarEntry;
import java.util.jar.JarOutputStream;

import static org.junit.jupiter.api.Assertions.*;

class FixedCompositionEncodeTest {
    @TempDir Path temporary;

    public static final class Child implements Algorithm, RankingTransformer<String, String> {
        private final RankingTransformer<String, String> transformer =
                new AuditTaskTest.TestTransformerFactory().apply(Optional.empty(), Map.of());
        boolean closed;
        @Override public void close() { closed = true; }
        @Override public SortedSet<? extends Namespace> getUsedFeatures() { return transformer.getUsedFeatures(); }
        @Override public List<TransformedAction<String>> transform(RankingRequest<String, String> request) {
            assertFalse(closed);
            return transformer.transform(request);
        }
    }

    public static final class ChildFactory implements NonCompositeStateFactory<Child> {
        @Override public Child apply(Map<String, InputStream> parameters, Optional<JsonNode> config) {
            try {
                assertEquals("ready", new String(parameters.get("state.txt").readAllBytes(), StandardCharsets.UTF_8));
            } catch (java.io.IOException error) {
                throw new java.io.UncheckedIOException(error);
            }
            return new Child();
        }
    }

    public static final class Features implements CompositeTransformerFactory<Child> {
        @Override public Child create(ExecutionContext context, Optional<JsonNode> config,
                Map<String, InputStream> parameters, AlgorithmDependencies dependencies) {
            return dependencies.only("child", TypeToken.of(Child.class));
        }
        @Override public SortedSet<Namespace> getUsedFeatures(Optional<JsonNode> config) { return new TreeSet<>(); }
    }

    public static final class UntrainedModel implements NonCompositeAlgorithmFactory<Child, Algorithm> {
        @Override public Algorithm apply(Child child, Map<String, InputStream> parameters, Optional<JsonNode> config) {
            throw new AssertionError("Encoding must not instantiate the untrained parent model");
        }
    }

    public static final class Encoder implements ExampleEncoderFactory<RankingExample<String, String, Double>, Child, Double> {
        @Override public ExampleEncoder<RankingExample<String, String, Double>> apply(Child child, RewardFunction<Double> reward) {
            return new ExampleEncoder<>() {
                @Override public ByteBuffer apply(RankingExample<String, String, Double> example) {
                    assertFalse(child.closed);
                    return ByteBuffer.wrap("from-child\n".getBytes(StandardCharsets.UTF_8));
                }
                @Override public String encodedFileExtension() { return ".txt"; }
            };
        }
    }

    @ParameterizedTest
    @CsvSource({"encode,slot,false", "encode,slot,true", "encode,shared,false", "encode,shared,true",
            "audit,slot,false", "audit,slot,true", "audit,shared,false", "audit,shared,true"})
    void featuresResolveTypedChildWithoutParentModelParameters(String task, String scope, boolean boundRoot) throws Exception {
        Path jar = temporary.resolve("algorithms.jar");
        String root = """
                {"algorithm_name":"parent", "algorithm_version":"1",
                 "algorithm_factory_classname":"%s", "transformer_factory_classname":"%s",
                 "decoder_factory_classname":"%s", "encoder_factory_classname":"%s",
                 "reward_function_factory_classname":"%s", "dependencies":{"%s":{"scope":"%s"}}}
                """.formatted(UntrainedModel.class.getName(), Features.class.getName(),
                AuditTaskTest.ExampleDecoderFactory.class.getName(), Encoder.class.getName(),
                AuditTaskTest.TestRewardFunctionFactory.class.getName(), scope.equals("shared") ? "child@1" : "child", scope);
        String child = """
                {"algorithm_name":"child", "algorithm_version":"1", "algorithm_factory_classname":"%s"}
                """.formatted(ChildFactory.class.getName());
        try (var output = new JarOutputStream(Files.newOutputStream(jar))) {
            for (var entry : Map.of("parent", boundRoot ? root.replace("\"dependencies\"", "\"unused_dependencies\"") : root, "child", child).entrySet()) {
                output.putNextEntry(new JarEntry(entry.getKey() + "-algorithm-definition.json"));
                output.write(entry.getValue().getBytes(StandardCharsets.UTF_8));
                output.closeEntry();
            }
        }
        Path composition = temporary.resolve("composition.json");
        Path parameters = temporary.resolve("parameters");
        Files.createDirectories(parameters.resolve("child"));
        Files.writeString(parameters.resolve("child/algorithm-parameters.json"), """
                {"algorithm_name":"child","algorithm_version":"1","parameter_id":"child-p1",
                 "ran_at":"2000-09-21T00:00:00Z"}
                """);
        Files.writeString(parameters.resolve("child/state.txt"), "ready");
        Files.writeString(composition, """
                {"root":"parent@1", "algorithms":{"parent@1":{"jar_uri":"%1$s"},
                 "child@1":{"jar_uri":"%1$s","parameter":{"uri":"%2$s"}}}, "slot_bindings":%3$s}
                """.formatted(jar.toUri(), parameters.toUri(), scope.equals("slot") ? "{\"child\":\"child@1\"}" : "{}"));
        Path input = temporary.resolve("input.jsonl");
        Files.writeString(input, "{}\n{}\n");
        var options = new Options();
        options.algorithmSource = new OfflineAlgorithmSource.Fixed(composition.toFile(), List.of(), null);
        options.sourceFiles = Map.of("default", List.of(input.toFile()));
        options.destinationFile = temporary.resolve("encoded").toFile();
        options.metadataLocation = temporary.resolve("metadata").toFile();
        options.maxThreads = 2;
        options.writerNumShards = 1;
        options.batchSize = 1;
        Child selected;
        var metrics = new SimpleMeterRegistry();
        var builder = FixedFeatureExtractionRuntime.builder().composition(composition)
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .algorithmParentClassLoader(getClass().getClassLoader());
        if (boundRoot) {
            builder.root(new OfflineRoot(new AlgorithmDefinitionReader(InputSemantic.OFFLINE).parse(root), jar, null));
        }
        try (var runtime = builder.build();
             var context = OfflineTaskContext.forFixedEncoding(metrics, options, runtime, null)) {
            selected = (Child) runtime.dependency();
            assertInstanceOf(OfflineTaskContext.EncodingRuntime.class, context.source());
            var metadata = task.equals("encode") ? new EncodeTask<>(context).perform() : new AuditTask<>(context).perform();
            assertEquals(2L, metadata.get("lines_written"));
            assertEquals(composition.toUri().toString(), metadata.get("composition_source"));
            assertEquals("parent@1", ((JsonNode) metadata.get("composition")).path("root").asText());
            assertEquals("BATCH/OFFLINE", metadata.get("composition_execution_context"));
            assertFalse(selected.closed);
        } finally {
            metrics.close();
        }
        assertTrue(selected.closed);
        assertEquals("ready", Files.readString(parameters.resolve("child/state.txt")));
        try (var files = Files.list(options.destinationFile.toPath())) {
            String output = Files.readString(files.findFirst().orElseThrow());
            if (task.equals("encode")) {
                assertEquals("from-child\nfrom-child\n", output);
            } else {
                assertEquals(2, output.lines().count());
                assertTrue(output.contains("\"feature_1\":\"value-1\""));
            }
        }
    }

    @Test
    void encodeCliAcceptsOnlyAnExactCompositionOrDirectArtifact() {
        var command = new Main.EncodeCommand();
        new CommandLine(command).parseArgs("--composition", "fixed.json", "--source", "input.jsonl", "--dest", "output");
        assertEquals("fixed.json", command.algorithmSource.fixed.composition.toString());
        var audit = new Main.AuditCommand();
        new CommandLine(audit).parseArgs("--composition", "fixed.json", "--source", "input.jsonl", "--dest", "output");
        assertEquals("fixed.json", audit.algorithmSource.fixed.composition.toString());
        var bound = new Main.EncodeCommand();
        new CommandLine(bound).parseArgs("--composition", "fixed.json", "--algorithm-jar", "root.jar",
                "--algorithm-definition", "root.json", "--source", "input.jsonl", "--dest", "output");
        assertEquals("root.jar", bound.algorithmSource.direct.algorithmJar.toString());
        assertThrows(CommandLine.ParameterException.class, () -> new CommandLine(new Main.EncodeCommand())
                .parseArgs("--ems-slot", "live", "--source", "input.jsonl", "--dest", "output"));
    }

    @ParameterizedTest
    @CsvSource({"encode,false,false", "encode,false,true", "encode,true,false", "encode,true,true",
            "audit,false,false", "audit,false,true", "audit,true,false", "audit,true,true"})
    void fixedAndDirectExecutionUseTheSameDefinitionSettings(String task, boolean boundRoot, boolean cliOptions)
            throws Exception {
        String definition = """
                {"algorithm_name":"parent", "algorithm_version":"1",
                 "algorithm_factory_classname":"%s", "transformer_factory_classname":"%s",
                 "hotvect_execution_parameters":{"max_threads":9,"queue_length":3,
                   "%s":{"max_threads":1,"read_queue_length":5,"write_queue_length":7,"batch_size":17}}}
                """.formatted(UntrainedModel.class.getName(), AuditTaskTest.TestTransformerFactory.class.getName(), task);
        Path jar = temporary.resolve("algorithm.jar");
        try (var output = new JarOutputStream(Files.newOutputStream(jar))) {
            output.putNextEntry(new JarEntry("parent-algorithm-definition.json"));
            output.write(definition.getBytes(StandardCharsets.UTF_8));
            output.closeEntry();
        }
        Path effectiveDefinition = temporary.resolve("effective.json");
        Files.writeString(effectiveDefinition, definition.replace("\"max_threads\":1", "\"max_threads\":2"));
        var direct = new OfflineAlgorithmSource.Direct(jar.toFile(),
                boundRoot ? effectiveDefinition.toString() : "parent", List.of(), List.of(), null);
        Path composition = temporary.resolve("composition.json");
        Files.writeString(composition, """
                {"root":"parent@1","algorithms":{"parent@1":{"jar_uri":"%s"}},"slot_bindings":{}}
                """.formatted(jar.toUri()));
        var prepare = Main.class.getDeclaredMethod("getOfflineTaskContext", String.class, Options.class);
        prepare.setAccessible(true);
        for (var source : List.of(direct,
                new OfflineAlgorithmSource.Fixed(composition.toFile(), List.of(), boundRoot ? direct : null))) {
            var options = new Options();
            options.algorithmSource = source;
            if (cliOptions) {
                options.maxThreads = 4;
                options.queueLength = 6;
                options.readQueueLength = 8;
                options.writeQueueLength = 10;
                options.batchSize = 12;
            }
            try (var context = (OfflineTaskContext) prepare.invoke(null, task, options)) {
                assertEquals(cliOptions ? 4 : boundRoot ? 2 : 1, context.options().maxThreads);
                assertEquals(cliOptions ? 6 : 3, context.options().queueLength);
                assertEquals(cliOptions ? 8 : 5, context.options().readQueueLength);
                assertEquals(cliOptions ? 10 : 7, context.options().writeQueueLength);
                assertEquals(cliOptions ? 12 : 17, context.options().batchSize);
            }
        }
    }
}
