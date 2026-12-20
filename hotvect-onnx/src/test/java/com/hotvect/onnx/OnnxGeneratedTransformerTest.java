package com.hotvect.onnx;

import ai.onnxruntime.OrtEnvironment;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.api.data.AvailableAction;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.ranking.TransformedAction;
import com.hotvect.api.data.scoring.ScoringDecision;
import com.hotvect.core.featurestore.FeatureStoreRetriever;
import com.hotvect.core.transform.ranking.StreamingRankingTransformer;
import com.hotvect.onlineutils.nativelibraries.onnx.HotvectOnnxModel;
import com.hotvect.onlineutils.nativelibraries.onnx.HotvectOnnxModelSpec;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import javax.tools.DiagnosticCollector;
import javax.tools.JavaFileObject;
import javax.tools.ToolProvider;
import java.io.ByteArrayInputStream;
import java.net.URLClassLoader;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Base64;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.stream.IntStream;

import static org.junit.jupiter.api.Assertions.*;

class OnnxGeneratedTransformerTest {
    // ONNX IR8/opset13: Identity(feature: FLOAT[batch]) -> score: FLOAT[batch].
    private static final String IDENTITY = "CAgSEG9ubngtYnVmZmVyLXRlc3Q6XAoaCgdmZWF0dXJlEgVzY29yZSIISWRlbnRpdHkSCGlkZW50aXR5WhoKB2ZlYXR1cmUSDwoNCAESCQoHEgViYXRjaGIYCgVzY29yZRIPCg0IARIJCgcSBWJhdGNoQgIQDQ==";

    @Test
    @SuppressWarnings("unchecked")
    void factorySharesBatchSizeBetweenGeneratedTransformerAndNativeModel(@TempDir Path work) throws Exception {
        Path classes = compileTransformer(work);
        try (var loader = new URLClassLoader(new java.net.URL[]{classes.toUri().toURL()}, getClass().getClassLoader())) {
            var constructor = loader.loadClass("fixture.GeneratedTransformer")
                    .getConstructor(FeatureStoreRetriever.class, int.class);
            for (int batchSize : new int[]{60, 7}) {
                var parameters = new ObjectMapper().readTree("""
                        {"inputs":{"feature":{"dtype":"float32","shape":[]}},
                         "outputs":{"score":{"dtype":"float32","shape":[]}}}
                        """);
                if (batchSize != 60) {
                    ((com.fasterxml.jackson.databind.node.ObjectNode) parameters).put("inference_batch_size", batchSize);
                }
                var spec = HotvectOnnxModelSpec.fromAlgorithmParameters(Optional.of(parameters));
                var settings = spec.inferenceSettings();
                var transformer = (StreamingRankingTransformer<String, String>) constructor.newInstance(
                        (FeatureStoreRetriever<String, String>) ignored -> Map.of(), settings.batchSize());
                AtomicInteger largestBatch = new AtomicInteger();
                try (var model = HotvectOnnxModel.fromParameters(Map.of(
                        "model.onnx", new ByteArrayInputStream(Base64.getDecoder().decode(IDENTITY)),
                        "model.onnx.data", new ByteArrayInputStream(new byte[0])), OrtEnvironment.getEnvironment(), spec)) {
                    OnnxTransformedActionScorer<String> delegate = new OnnxTransformedActionScorer<>() {
                        public List<ScoringDecision<String>> scoreTransformed(List<TransformedAction<String>> batch) {
                            largestBatch.accumulateAndGet(batch.size(), Math::max);
                            var scores = model.predict(batch, transformer.getUsedFeatures()).get("score");
                            return IntStream.range(0, batch.size()).mapToObj(i -> ScoringDecision.of(
                                    batch.get(i).actionId(), batch.get(i).action(), scores.getDouble(i),
                                    Map.<String, Object>of())).toList();
                        }
                        public List<ScoringDecision<String>> scoreTransformedBatches(List<List<TransformedAction<String>>> batches) {
                            throw new UnsupportedOperationException();
                        }
                        public void close() {}
                    };
                    var bulk = new OnnxStreamingBulkScorer<>(transformer, delegate, settings.parallelFeatureTransform(),
                            FeatureStoreResponseContainer::new);
                    var request = RankingRequest.ofAvailableActions("id", "shared", IntStream.range(0, 2000)
                            .mapToObj(i -> AvailableAction.of("id-" + i, "" + i, Map.<String, Object>of())).toList());
                    var decisions = bulk.score(request).decisions();
                    assertEquals(2000, decisions.size());
                    assertEquals(batchSize, largestBatch.get());
                    for (int i = 0; i < decisions.size(); i++) {
                        assertEquals("id-" + i, decisions.get(i).actionId());
                        assertEquals(i, decisions.get(i).score());
                    }
                }
            }
        }
    }

    private static Path compileTransformer(Path work) throws Exception {
        Path source = Files.createDirectories(work.resolve("src"));
        Path classes = Files.createDirectories(work.resolve("classes"));
        Path generated = Files.createDirectories(work.resolve("generated"));
        Files.writeString(source.resolve("algorithm-definition.json"), """
                {"transformer_parameters":{"features":["feature"]}}
                """);
        Path fixture = source.resolve("Fixture.java");
        Files.writeString(fixture, """
                package fixture;
                import com.hotvect.core.annotation.Feature;
                import com.hotvect.core.annotation.GenerateSimpleRankingTransformer;
                import com.hotvect.onnx.OnnxBackend;
                @GenerateSimpleRankingTransformer(
                    name = "GeneratedTransformer", sharedType = String.class, actionType = String.class,
                    features = Fixture.Features.class, backend = OnnxBackend.class,
                    algorithmDefinitionResource = "algorithm-definition.json")
                public class Fixture {
                    public static class Features {
                        @Feature("feature")
                        public static float feature(String action) { return Float.parseFloat(action); }
                    }
                }
                """);
        var compiler = ToolProvider.getSystemJavaCompiler();
        var diagnostics = new DiagnosticCollector<JavaFileObject>();
        try (var files = compiler.getStandardFileManager(diagnostics, null, null)) {
            var options = List.of("--release", "21", "-classpath", System.getProperty("java.class.path"),
                    "-processorpath", System.getProperty("java.class.path"),
                    "-processor", "com.hotvect.core.annotation.processor.SimpleRankingTransformerProcessor",
                    "-sourcepath", source.toString(), "-s", generated.toString(), "-d", classes.toString());
            assertTrue(compiler.getTask(null, files, diagnostics, options, null,
                    files.getJavaFileObjects(fixture.toFile())).call(), () -> diagnostics.getDiagnostics().toString());
        }
        return classes;
    }
}
