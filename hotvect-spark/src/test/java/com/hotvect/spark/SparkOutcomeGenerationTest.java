package com.hotvect.spark;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.api.algodefinition.common.*;
import com.hotvect.api.algodefinition.outcome.*;
import com.hotvect.api.data.*;
import io.delta.tables.DeltaTable;
import org.apache.spark.sql.SparkSession;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import java.nio.file.*;
import java.util.*;
import java.util.jar.*;
import static org.apache.spark.sql.functions.*;
import static org.junit.jupiter.api.Assertions.*;

public class SparkOutcomeGenerationTest {
    @TempDir Path temp;
    private Path defaultMetadataRun;
    private static final List<String> called = new ArrayList<>();
    private static boolean fail;
    private static Runnable concurrentAppend;
    private static final ObjectMapper JSON = new ObjectMapper();

    @AfterEach void cleanDefaultMetadataRun() throws Exception {
        if (defaultMetadataRun != null) org.apache.commons.io.FileUtils.deleteDirectory(defaultMetadataRun.toFile());
    }

    @Test void volumeStagingDoesNotResolveTheHadoopFilesystem() throws Exception {
        var conf = new org.apache.hadoop.conf.Configuration(false);
        conf.set("fs.defaultFS", "unavailable://test");
        for (String prefix : List.of("/Volumes/", "dbfs:/Volumes/")) {
            var path = new org.apache.hadoop.fs.Path(prefix + "catalog/schema/volume/attempt");
            assertEquals(path, new OutcomeDriverFiles(path, conf).root);
        }
        var nonVolume = new org.apache.hadoop.fs.Path("/elsewhere/attempt");
        assertThrows(org.apache.hadoop.fs.UnsupportedFileSystemException.class,
                () -> new OutcomeDriverFiles(nonVolume, conf));
    }

    @Test void publicationKeepsAnExistingRun() throws Exception {
        var dest = Files.createDirectory(temp.resolve("scored"));
        Files.writeString(dest.resolve("part-00000.jsonl"), "original");
        var stage = Files.createDirectory(temp.resolve("staging"));
        Files.writeString(stage.resolve("part-00000.jsonl"), "second");
        var files = new OutcomeDriverFiles(new org.apache.hadoop.fs.Path(dest.toUri()),
                new org.apache.hadoop.conf.Configuration());
        assertThrows(FileAlreadyExistsException.class, () -> files.publish(new org.apache.hadoop.fs.Path(stage.toUri())));
        assertEquals("original", Files.readString(dest.resolve("part-00000.jsonl")));
    }

    public record Req(String exampleId) implements OfflineRequest<String> {
        public String shared() { return exampleId; }
        public FeatureStoreResponseContainer featureStoreResponseContainer() { return null; }
    }

    public static final class Factory implements OutcomeGeneratorFactory<Req, List<Double>> {
        public OutcomeSchema<List<Double>> schema() {
            return OutcomeSchema.<List<Double>>builder().doubleListField("values", false, v -> v)
                    .build(r -> r.getDoubleList("values"));
        }
        public Optional<RequestDecoder<Req>> requestDecoder(Map<String, Object> parameters) {
            return Optional.of(line -> List.of(new Req(line)));
        }
        public OutcomeGenerator<Req, List<Double>> create(OutcomeGeneratorContext context) {
            return (items, sink) -> {
                items.forEach(i -> i.actionIds().forEach(id -> {
                    called.add(id);
                    if (concurrentAppend != null) {
                        concurrentAppend.run();
                        concurrentAppend = null;
                    }
                    if (fail && id.equals("b")) throw new IllegalStateException("provider failed");
                    sink.write(i.exampleId(), id, List.of(2.5));
                }));
                return Map.of();
            };
        }
    }

    public static final class Reward implements RewardFunctionFactory<List<Double>> {
        public RewardFunction<List<Double>> get() { return v -> v.getFirst(); }
    }

    private Map<String, Object> run(SparkSession session, String mode, String dest, String... more) throws Exception {
        var args = new ArrayList<>(List.of(mode, "--algorithm-jar", temp.resolve("g.jar").toString(),
                "--algorithm-definition", "g",
                "--predictions", temp.resolve("predictions.jsonl").toString(), "--reuse-root", temp.resolve("reuse").toString()));
        if (mode.equals("generate-outcome")) {
            args.addAll(List.of("--source", temp.resolve("raw.txt").toString()));
        } else {
            args.addAll(List.of("--dest", temp.resolve(dest).toString(), "--reward-function", Reward.class.getName()));
        }
        args.addAll(List.of(more));
        return SparkOutcomeGeneration.run(session, args.toArray(String[]::new));
    }

    @Test void retryReusesPartialCommitAndRescorePinsVersions() throws Exception {
        called.clear();
        Files.writeString(temp.resolve("raw.txt"), "e\nempty\n");
        String prediction = """
                {"dt":"2000-10-02","example_id":"e","result":[{"action_id":"b"},{"action_id":"a"},{"action_id":"b"}]}
                {"dt":"2000-10-02","example_id":"empty","result":[]}
                """;
        Files.writeString(temp.resolve("predictions.jsonl"), prediction);
        try (var jar = new JarOutputStream(Files.newOutputStream(temp.resolve("g.jar")))) {
            jar.putNextEntry(new JarEntry("g-algorithm-definition.json"));
            jar.write(("{\"algorithm_name\":\"g\",\"algorithm_version\":\"1\",\"outcome_generator_factory_classname\":\""
                    + Factory.class.getName() + "\"}").getBytes(java.nio.charset.StandardCharsets.UTF_8));
        }
        try (var spark = SparkSession.builder().master("local[2]").appName("outcome-test")
                .config("spark.ui.enabled", false).config("spark.driver.host", "127.0.0.1")
                .config("spark.sql.warehouse.dir", temp.resolve("warehouse").toString())
                .config("spark.sql.shuffle.partitions", 2).config("spark.databricks.delta.snapshotPartitions", 2)
                .config("spark.sql.extensions", "io.delta.sql.DeltaSparkSessionExtension")
                .config("spark.sql.catalog.spark_catalog", "org.apache.spark.sql.delta.catalog.DeltaCatalog").getOrCreate()) {
            fail = true;
            var failure = assertThrows(Exception.class, () -> run(spark, "generate-outcome", "failed"));
            assertTrue(failure.toString().contains("provider failed"), failure::toString);
            assertFalse(Files.exists(temp.resolve("failed")));
            String path = temp.resolve("reuse/g@1").toString();
            var table = DeltaTable.forPath(spark, path);
            assertEquals(1L, table.toDF().count());
            assertEquals(List.of("a", "b"), called);
            called.clear();
            fail = false;
            // Another run commits a different outcome for both keys after the lookup snapshot was pinned.
            concurrentAppend = () -> {
                var concurrent = table.toDF()
                        .withColumn("run_id", lit("concurrent"))
                        .withColumn("run_started_at", lit(java.sql.Timestamp.from(java.time.Instant.ofEpochSecond(5))))
                        .withColumn("values", array(lit(9.0)));
                concurrent.unionByName(concurrent.withColumn("action_id", lit("b")))
                        .write().format("delta").mode("append").save(path);
            };
            var result = run(spark, "generate-outcome", "second");
            defaultMetadataRun = Path.of("metadata", "run-" + result.get("run_id")).toAbsolutePath();
            Path generationFile = defaultMetadataRun.resolve("generation/metadata.json");
            assertEquals(generationFile.toString(), result.get("metadata_file"));
            String generationRecord = Files.readString(generationFile);
            assertEquals(List.of("b"), called);
            assertEquals(1L, result.get("generated_pairs"));
            assertFalse(Files.exists(temp.resolve("second")));
            assertFalse(result.containsKey("reward_function"));
            Files.delete(temp.resolve("raw.txt"));
            var predictorJar = temp.resolve("predictor.jar");
            String entry = Reward.class.getName().replace('.', '/') + ".class";
            try (var jar = new JarOutputStream(Files.newOutputStream(predictorJar));
                    var bytes = Reward.class.getResourceAsStream("/" + entry)) {
                jar.putNextEntry(new JarEntry(entry));
                Objects.requireNonNull(bytes).transferTo(jar);
            }
            var firstScore = run(spark, "apply-reward", "second-scored", "--generation-metadata",
                    generationFile.toString(), "--reward-jar", predictorJar.toString());
            Path firstScoreFile = Path.of((String) firstScore.get("metadata_file"));
            assertEquals(defaultMetadataRun.resolve("scoring"), firstScoreFile.getParent().getParent());
            String firstScoreRecord = Files.readString(firstScoreFile);
            assertEquals(result.get("run_id"), JSON.readTree(firstScoreRecord).required("generation_run_id").textValue());
            var lines = Files.readAllLines(temp.resolve("second-scored/part-00000.jsonl"));
            assertEquals(2, lines.size());
            var row = JSON.readTree(lines.stream().filter(s -> s.contains("\"e\"")).findFirst().orElseThrow());
            assertEquals(List.of("b", "a", "b"), row.get("result").findValuesAsText("action_id"));
            assertEquals(2.5, row.at("/result/0/reward").asDouble());
            assertEquals(2.5, row.at("/result/1/reward").asDouble());
            assertEquals(List.of("dt"), table.detail().select("partitionColumns").first().getList(0));

            var duplicate = table.toDF().filter(col("action_id").equalTo("a")).limit(1)
                    .withColumn("run_started_at", lit(java.sql.Timestamp.from(java.time.Instant.EPOCH)))
                    .withColumn("run_id", lit("z")).withColumn("values", array(lit(3.0)));
            duplicate.unionByName(duplicate.withColumn("run_id", lit("a")).withColumn("values", array(lit(7.0))))
                    .write().format("delta").mode("append").save(path);
            called.clear();
            var reused = run(spark, "generate-outcome", "third", "--metadata-path", temp.resolve("third-metadata").toString());
            assertEquals(0L, reused.get("generated_pairs"));
            assertTrue(called.isEmpty());
            assertFalse(reused.containsKey("commit_version"));
            run(spark, "apply-reward", "third-scored", "--generation-metadata",
                    temp.resolve("third-metadata/metadata.json").toString(), "--metadata-path", temp.resolve("third-score-metadata").toString());
            assertTrue(Files.readString(temp.resolve("third-scored/part-00000.jsonl")).contains("\"reward\":7.0"));
            var latest = run(spark, "apply-reward", "latest", "--metadata-path", temp.resolve("latest-metadata").toString());
            assertEquals(reused.get("snapshot_version"), latest.get("snapshot_version"));
            var latestScores = Files.readString(temp.resolve("latest/part-00000.jsonl"));
            assertTrue(latestScores.contains("\"reward\":7.0"));
            assertTrue(latestScores.contains("\"reward\":9.0"));
            var secondScore = run(spark, "apply-reward", "original", "--generation-metadata", generationFile.toString());
            Path secondScoreFile = Path.of((String) secondScore.get("metadata_file"));
            assertNotEquals(firstScoreFile, secondScoreFile);
            assertTrue(Files.isRegularFile(secondScoreFile));
            assertEquals(firstScoreRecord, Files.readString(firstScoreFile));
            var collision = assertThrows(IllegalArgumentException.class, () -> run(spark, "apply-reward", "collision",
                    "--generation-metadata", generationFile.toString(), "--metadata-path", generationFile.getParent().toString()));
            assertTrue(collision.getMessage().contains("overwrite --generation-metadata"));
            assertFalse(Files.exists(temp.resolve("collision")));
            assertEquals(generationRecord, Files.readString(generationFile));
            assertEquals(new HashSet<>(lines), new HashSet<>(Files.readAllLines(temp.resolve("original/part-00000.jsonl"))));
            Files.writeString(temp.resolve("predictions.jsonl"), prediction.replace("\"dt\":\"2000-10-02\",", ""));
            assertThrows(Exception.class, () -> run(spark, "generate-outcome", "missing-partition"));
            assertTrue(called.isEmpty());
        }
    }
}
