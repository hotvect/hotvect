package com.hotvect.spark;

import com.fasterxml.jackson.databind.ObjectMapper;
import org.apache.spark.sql.SparkSession;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

import javax.tools.ToolProvider;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;
import java.util.jar.JarEntry;
import java.util.jar.JarFile;
import java.util.jar.JarOutputStream;

import static org.junit.jupiter.api.Assertions.*;

class SparkStateGenerationTest {
    private static final ObjectMapper JSON = new ObjectMapper();
    @TempDir Path temp;

    @Test
    void namedTableProvidesTheSelectedSnapshotAndPatchPartitionsInTheDriversSession() throws Exception {
        Path jar = compileAlgorithm();
        ClassLoader previous = Thread.currentThread().getContextClassLoader();
        assertThrows(ClassNotFoundException.class, () -> Class.forName("fixture.TableState$Snapshot", false, previous));
        try (SparkSession driver = SparkSession.builder().master("local[1]").appName("hotvect-state-test")
                .config("spark.ui.enabled", "false")
                .config("spark.driver.host", "127.0.0.1")
                .config("spark.driver.bindAddress", "127.0.0.1")
                .config("spark.sql.warehouse.dir", temp.resolve("warehouse").toUri().toString())
                .config("spark.sql.shuffle.partitions", "1").getOrCreate()) {
            SparkSession caller = driver.newSession();
            caller.conf().set("hotvect.test.session", "caller");
            caller.sql("""
                    CREATE TABLE spark_catalog.default.offers USING parquet AS
                    SELECT * FROM VALUES (0L, 2L), (900L, 3L), (1800L, 7L), (2700L, 999L)
                    AS offers(partition_start, units)
                    """);
            generate(caller, jar, "generate-snapshot", List.of("1970-01-01T00:00:00Z", "1970-01-01T00:15:00Z"), 5);
            generate(caller, jar, "generate-patch", List.of("1970-01-01T00:30:00Z"), 7);
            assertSame(previous, Thread.currentThread().getContextClassLoader());
            assertEquals(4, caller.table("spark_catalog.default.offers").count());
            assertThrows(IllegalArgumentException.class, () -> SparkStateGeneration.run(caller, "other",
                    "--algorithm-jar", jar.toString(), "--algorithm-definition", "stocks", "--request", "unused"));
        }
    }

    private static String testClasspath() {
        return System.getProperty("surefire.test.class.path", System.getProperty("java.class.path"));
    }

    private void generate(SparkSession session, Path jar, String mode, List<String> starts, long expected) throws Exception {
        Path output = temp.resolve(mode);
        Path metadata = temp.resolve(mode + ".metadata");
        Path request = temp.resolve(mode + ".json");
        var input = JSON.createObjectNode();
        boolean snapshot = mode.equals("generate-snapshot");
        input.put("training_cutoff_time", snapshot ? "1970-01-01T00:30:00Z" : "1970-01-01T00:45:00Z");
        if (!snapshot) input.put("base_training_cutoff_time", "1970-01-01T00:30:00Z");
        input.put("destination_dir", output.toString());
        var source = input.putObject("sources").putObject("offers");
        source.put("table", "spark_catalog.default.offers");
        source.put("partition_duration", "PT15M");
        var partitions = source.putArray("partitions");
        starts.forEach(start -> partitions.addObject().put("start", start));
        JSON.writeValue(request.toFile(), input);
        String[] args = {mode, "--algorithm-jar", jar.toString(), "--algorithm-definition", "stocks",
                "--request", request.toString(), "--metadata-path", metadata.toString(),
                "--additional-jars", temp.resolve("stock-reader.jar").toString()};
        if (snapshot) {
            Path definition = temp.resolve("stocks.json");
            try (var archive = new JarFile(jar.toFile());
                 var data = archive.getInputStream(archive.getJarEntry("stocks-algorithm-definition.json"))) {
                Files.copy(data, definition);
            }
            args[4] = definition.toString();
            assertEquals("caller", SparkStateGeneration.run(session, args).get("session"));
        } else {
            // A deployment invokes main in a JVM with a live driver session.
            var previous = SparkSession.getActiveSession();
            SparkSession.setActiveSession(session);
            try {
                SparkStateGeneration.main(args);
            } finally {
                if (previous.isDefined()) SparkSession.setActiveSession(previous.get());
                else SparkSession.clearActiveSession();
            }
        }
        assertEquals(Long.toString(expected), Files.readString(output.resolve("stock.txt")));
        var stored = JSON.readTree(metadata.resolve("metadata.json").toFile());
        assertEquals(expected, stored.required("units").longValue());
        assertEquals("caller", stored.required("session").textValue());
    }

    private Path compileAlgorithm() throws Exception {
        Path javaFile = temp.resolve("TableState.java");
        try (var source = getClass().getResourceAsStream("/TableState.java")) {
            Files.copy(java.util.Objects.requireNonNull(source), javaFile);
        }
        Path classes = Files.createDirectory(temp.resolve("classes"));
        String classpath = testClasspath();
        assertEquals(0, ToolProvider.getSystemJavaCompiler().run(null, null, null,
                "-proc:none", "-classpath", classpath, "-d", classes.toString(), javaFile.toString()));
        Path jar = temp.resolve("stocks.jar");
        try (var output = new JarOutputStream(Files.newOutputStream(jar));
             var helpers = new JarOutputStream(Files.newOutputStream(temp.resolve("stock-reader.jar")));
             var files = Files.walk(classes)) {
            for (Path file : files.filter(Files::isRegularFile).toList()) {
                var target = file.getFileName().toString().equals("ExecutorUnits.class") ? helpers : output;
                target.putNextEntry(new JarEntry(classes.relativize(file).toString().replace('\\', '/')));
                Files.copy(file, target);
                target.closeEntry();
            }
            output.putNextEntry(new JarEntry("stocks-algorithm-definition.json"));
            output.write(JSON.writeValueAsString(Map.of("algorithm_name", "stocks", "algorithm_version", "1.0.0",
                    "snapshot_generator_factory_classname", "fixture.TableState$Snapshot",
                    "patch_generator_factory_classname", "fixture.TableState$Patch")).getBytes(StandardCharsets.UTF_8));
            output.closeEntry();
        }
        return jar;
    }
}
