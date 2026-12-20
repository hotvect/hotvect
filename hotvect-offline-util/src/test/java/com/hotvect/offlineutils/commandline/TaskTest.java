package com.hotvect.offlineutils.commandline;

import com.hotvect.utils.AlgorithmDefinitionReader;
import io.micrometer.core.instrument.simple.SimpleMeterRegistry;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import java.net.URL;
import java.net.URLClassLoader;
import java.nio.file.Path;
import java.util.HashMap;
import java.util.Map;

import static org.junit.jupiter.api.Assertions.assertTrue;

class TaskTest {
    @Test
    void shortTaskReportsMemoryWithoutWaitingForPeriodicSample(@TempDir Path directory) throws Exception {
        Options options = OfflineTaskTestOptions.direct();
        options.metadataLocation = directory.toFile();
        var definition = new AlgorithmDefinitionReader().parse("""
                {"algorithm_name":"test-algorithm", "algorithm_version":"1",
                 "algorithm_factory_classname":"unused.TestFactory"}
                """);
        try (var context = new OfflineTaskContext(
                new URLClassLoader(new URL[0], getClass().getClassLoader()),
                new SimpleMeterRegistry(), options, definition)) {
            var task = new Task(context) {
                @Override
                protected Map<String, Object> perform() {
                    return new HashMap<>();
                }
            };
            assertTrue(((Number) task.call().get("max_memory_usage")).longValue() > 0);
        }
    }
}
