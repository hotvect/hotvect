package com.hotvect.offlineutils.commandline;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.utils.AlgorithmDefinitionReader;
import org.junit.jupiter.api.Test;

import java.util.List;
import java.util.Optional;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertTrue;

class ExecutionOptionOverridePrecedenceTest {
    private static final ObjectMapper OM = new ObjectMapper();

    private static AlgorithmDefinition definition(String executionParameters) throws Exception {
        return new AlgorithmDefinitionReader().parse("""
                {"algorithm_name":"fixture", "algorithm_version":"1",
                 "algorithm_factory_classname":"fixtures.Factory",
                 "hotvect_execution_parameters":%s}
                """.formatted(executionParameters));
    }

    @Test
    void composedPredictionHonorsCliOverridesForDifferingDefaults() throws Exception {
        List<AlgorithmDefinition> definitions = List.of(
                definition("""
                        {"predict":{"max_threads":2,"queue_length":3,"read_queue_length":4,
                         "write_queue_length":5,"batch_size":6,"samples":7,"writer_num_shards":8,"ordered":true}}
                        """),
                definition("""
                        {"predict":{"max_threads":12,"queue_length":13,"read_queue_length":14,
                         "write_queue_length":15,"batch_size":16,"samples":17,"writer_num_shards":18,"ordered":false}}
                        """));
        Options options = new Options();
        options.maxThreads = 20;
        options.queueLength = 21;
        options.readQueueLength = 22;
        options.writeQueueLength = 23;
        options.batchSize = 24;
        options.samples = 25;
        options.writerNumShards = 26;
        options.unordered = true;

        Main.applyManagedExecutionOptions(options, definitions, "predict");

        assertEquals(20, options.maxThreads);
        assertEquals(21, options.queueLength);
        assertEquals(22, options.readQueueLength);
        assertEquals(23, options.writeQueueLength);
        assertEquals(24, options.batchSize);
        assertEquals(25, options.samples);
        assertEquals(26, options.writerNumShards);
        assertTrue(options.unordered);
    }

    @Test
    void firstRootSuppliesDefaultsAcrossVariantsAndPeriods() throws Exception {
        Options options = new Options();
        var first = definition("{\"predict\":{\"samples\":100,\"ordered\":true}}");
        var later = definition("{\"predict\":{\"samples\":10000,\"max_threads\":8,\"ordered\":false}}");
        Main.applyManagedExecutionOptions(options, List.of(first, later), "predict");
        Main.applyManagedExecutionOptions(options, List.of(later), "predict");
        assertEquals(100, options.samples);
        assertEquals(-1, options.maxThreads);
        assertTrue(options.ordered);
        assertEquals(first.algorithmId().toString(), options.executionDefaultsAlgorithm);
    }

    @Test
    void composedPerformanceUsesFirstRootButHonorsCliOverrides() throws Exception {
        Options options = new Options();
        options.samples = 10;
        Main.applyManagedExecutionOptions(options, List.of(
                definition("{\"performance-test\":{\"workload_mode\":\"batch\",\"samples\":20,\"sample_pool_size\":15}}"),
                definition("{\"performance-test\":{\"workload_mode\":\"realtime\",\"samples\":30,\"sample_pool_size\":25}}")),
                "performance-test");
        assertEquals("batch", options.performanceTestWorkloadMode);
        assertEquals(10, options.samples);
        assertEquals(15, options.samplePoolSize);
    }

    @Test
    void explicitCliExecutionOptionWinsOverTaskScopedAndRootAlgorithmDefinitionDefaults() throws Exception {
        Optional<JsonNode> rawAlgorithmDefinition = Optional.of(OM.readTree("""
                {
                  "hotvect_execution_parameters": {
                    "max_threads": 11,
                    "encode": {
                      "max_threads": 17
                    }
                  }
                }
                """));

        assertEquals(5, Main.resolveExecutionIntOption(rawAlgorithmDefinition, 5, "encode", "max_threads"));
    }

    @Test
    void taskScopedExecutionOptionWinsOverRootDefaultWhenCliLeavesItUnset() throws Exception {
        Optional<JsonNode> rawAlgorithmDefinition = Optional.of(OM.readTree("""
                {
                  "hotvect_execution_parameters": {
                    "max_threads": 11,
                    "encode": {
                      "max_threads": 17
                    }
                  }
                }
                """));

        assertEquals(17, Main.resolveExecutionIntOption(rawAlgorithmDefinition, -1, "encode", "max_threads"));
    }

    @Test
    void rootExecutionOptionIsUsedWhenTaskScopedDefaultIsMissingAndCliLeavesItUnset() throws Exception {
        Optional<JsonNode> rawAlgorithmDefinition = Optional.of(OM.readTree("""
                {
                  "hotvect_execution_parameters": {
                    "max_threads": 11
                  }
                }
                """));

        assertEquals(11, Main.resolveExecutionIntOption(rawAlgorithmDefinition, -1, "encode", "max_threads"));
    }

    @Test
    void explicitCliSamplesWinOverPredictTaskScopedAlgorithmDefinitionDefault() throws Exception {
        Optional<JsonNode> rawAlgorithmDefinition = Optional.of(OM.readTree("""
                {
                  "hotvect_execution_parameters": {
                    "predict": {
                      "samples": 17
                    }
                  }
                }
                """));

        assertEquals(5, Main.resolveTaskScopedExecutionIntOption(rawAlgorithmDefinition, 5, "predict", "samples"));
    }

    @Test
    void taskScopedSamplesAreUsedWhenCliLeavesThemUnset() throws Exception {
        Optional<JsonNode> rawAlgorithmDefinition = Optional.of(OM.readTree("""
                {
                  "hotvect_execution_parameters": {
                    "predict": {
                      "samples": 17
                    }
                  }
                }
                """));

        assertEquals(17, Main.resolveTaskScopedExecutionIntOption(rawAlgorithmDefinition, -1, "predict", "samples"));
    }

    @Test
    void performanceTestSamplePoolSizeIsResolvedSeparatelyFromSamples() throws Exception {
        Optional<JsonNode> rawAlgorithmDefinition = Optional.of(OM.readTree("""
                {
                  "hotvect_execution_parameters": {
                    "performance-test": {
                      "samples": 1000000,
                      "sample_pool_size": 25000
                    }
                  }
                }
                """));

        assertEquals(1000000, Main.resolveTaskScopedExecutionIntOption(rawAlgorithmDefinition, -1, "performance-test", "samples"));
        assertEquals(25000, Main.resolveTaskScopedExecutionIntOption(rawAlgorithmDefinition, -1, "performance-test", "sample_pool_size"));
        assertEquals(5000, Main.resolveTaskScopedExecutionIntOption(rawAlgorithmDefinition, 5000, "performance-test", "sample_pool_size"));
    }
}
