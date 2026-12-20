package com.hotvect.spark;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.api.algodefinition.outcome.*;
import com.hotvect.api.algodefinition.common.RewardFunction;
import com.hotvect.offlineutils.commandline.Main.OutcomeAlgorithmOptions;
import com.hotvect.offlineutils.commandline.Main.RewardOptions;
import com.hotvect.offlineutils.commandline.OutcomeTask;
import com.hotvect.offlineutils.outcome.*;
import io.delta.tables.DeltaTable;
import org.apache.hadoop.fs.Path;
import org.apache.spark.api.java.function.MapFunction;
import org.apache.spark.sql.*;
import org.apache.spark.sql.expressions.Window;
import org.apache.spark.sql.types.*;
import picocli.CommandLine;
import picocli.CommandLine.*;
import java.io.*;
import java.net.URLEncoder;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.sql.Timestamp;
import java.time.Instant;
import java.util.*;
import java.util.stream.StreamSupport;

import static org.apache.spark.sql.functions.*;
import static org.apache.spark.sql.types.DataTypes.*;

/** Driver entry point for versioned, partition-pruned outcome reuse. */
@Command(name = "spark-outcome")
public final class SparkOutcomeGeneration {
    private static final String[] KEYS = {"dt", "example_id", "action_id"};
    private static final String[] EXAMPLE = {"dt", "example_id"};
    private static final StructType PREDICTION = new StructType().add("dt", StringType, false)
            .add("example_id", StringType, false).add("line", StringType, false)
            .add("actions", createArrayType(StringType, false), false);

    private abstract static class Operation {
        @Mixin OutcomeAlgorithmOptions algorithm = new OutcomeAlgorithmOptions();
        @Option(names = "--metadata-path", paramLabel = "METADATA_DIR",
                description = "Directory for metadata.json. Defaults to a per-run directory under metadata/.")
        java.nio.file.Path metadataDirectory;
        @Option(names = "--reuse-root", required = true) String reuseRoot;
        @Option(names = "--predictions", required = true) String predictions;
        final String runId = UUID.randomUUID().toString();

        java.nio.file.Path metadataFile(Map<String, Object> result) {
            var dir = metadataDirectory;
            if (dir == null) {
                String generation = (String) result.get("generation_run_id");
                var root = java.nio.file.Path.of("metadata", "run-" + (generation == null ? runId : encode(generation)));
                dir = root.resolve(this instanceof Generate ? "generation" : "scoring");
                if (generation != null) dir = dir.resolve(runId);
            }
            return dir.resolve("metadata.json").toAbsolutePath();
        }

        abstract void execute(SparkSession spark, OutcomeTask task, String tablePath,
                Dataset<Row> rows, Map<String, Object> result) throws Exception;
    }

    @Command(name = "generate-outcome")
    private static final class Generate extends Operation {
        @Option(names = "--source", required = true) String source;

        @Override void execute(SparkSession spark, OutcomeTask task, String tablePath,
                Dataset<Row> rows, Map<String, Object> result) throws Exception {
            var started = Timestamp.from(Instant.now());
            if (!DeltaTable.isDeltaTable(spark, tablePath)) {
                DeltaTable.createIfNotExists(spark).location(tablePath).addColumns(tableType(task.schema()))
                        .partitionedBy("dt").property("delta.appendOnly", "true").execute();
            }
            long pinned = latestVersion(spark, tablePath);
            var pairs = actionPairs(rows);
            var known = snapshot(spark, tablePath, pinned, dates(rows)).selectExpr(KEYS);
            var missing = pairs.join(known, KEYS, "left_anti");
            var requested = new HashMap<String, OutcomeGeneration.Requested>();
            missing.toLocalIterator().forEachRemaining(r ->
                    OutcomeGeneration.request(requested, r.getString(0), r.getString(1), List.of(r.getString(2))));
            result.put("snapshot_version", pinned);
            result.put("run_id", runId);
            result.put("generated_pairs", requested.values().stream().mapToLong(r -> r.actionIds().size()).sum());
            if (!requested.isEmpty()) {
                try (var generatorContext = algorithm.open("generate-outcome")) {
                    long version = generate(spark, new OutcomeTask(generatorContext), requested,
                            reuseRoot, source, tablePath, runId, started, result);
                    result.put("commit_version", version);
                }
            }
        }
    }

    @Command(name = "apply-reward")
    private static final class Apply extends Operation {
        @Mixin RewardOptions reward = new RewardOptions();
        @Option(names = "--dest", required = true) String destination;
        @Option(names = "--generation-metadata", description = "Score the outcomes from this generation. Defaults to the latest Delta snapshot.")
        File generationMetadata;

        @Override void execute(SparkSession spark, OutcomeTask task, String tablePath,
                Dataset<Row> rows, Map<String, Object> result) throws Exception {
            var output = new OutcomeDriverFiles(new Path(destination), spark.sparkContext().hadoopConfiguration());
            if (output.exists()) throw new org.apache.hadoop.fs.FileAlreadyExistsException(output.root.toString());

            long pinned;
            Long commit = null;
            String generatedRun = null;
            if (generationMetadata == null) {
                pinned = latestVersion(spark, tablePath);
            } else {
                if (metadataDirectory != null) {
                    var outputMetadata = metadataDirectory.resolve("metadata.json");
                    if (Files.exists(outputMetadata) && Files.isSameFile(outputMetadata, generationMetadata.toPath())) {
                        throw new IllegalArgumentException("--metadata-path would overwrite --generation-metadata. "
                                + "Omit --metadata-path or choose a separate scoring directory.");
                    }
                }
                var original = new ObjectMapper().readTree(generationMetadata);
                if (!tablePath.equals(original.required("table").asText()) ||
                        !result.get("generator").equals(original.required("generator").asText())) {
                    throw new IllegalArgumentException("Generation metadata belongs to a different outcome table or generator");
                }
                pinned = original.required("snapshot_version").longValue();
                generatedRun = original.required("run_id").textValue();
                result.put("generation_run_id", generatedRun);
                if (original.has("commit_version")) commit = original.get("commit_version").longValue();
            }
            Object[] dates = dates(rows);
            var pairs = actionPairs(rows);
            var selected = earliest(snapshot(spark, tablePath, pinned, dates).join(pairs, KEYS, "inner"));
            if (commit != null) {
                result.put("commit_version", commit);
                var added = snapshot(spark, tablePath, commit, dates).filter(col("run_id").equalTo(generatedRun));
                selected = selected.unionByName(added.join(pairs, KEYS, "inner"));
            }
            var outcomes = selected;
            task.applyReward(reward.factory, reward.jar, mapping -> applyRewards(output, task.schema(), mapping,
                    rows, outcomes, runId));
            result.put("snapshot_version", pinned);
            result.put("reward_function", reward.factory);
            if (reward.jar != null) result.put("reward_jar", reward.jar.toString());
        }
    }

    public static void main(String[] args) throws Exception {
        var result = run(SparkSession.builder().getOrCreate(), args);
        System.out.println("Wrote " + result.get("metadata_file"));
    }

    public static Map<String, Object> run(SparkSession spark, String... args) throws Exception {
        var parser = new CommandLine(new SparkOutcomeGeneration())
                .addSubcommand("generate-outcome", new Generate()).addSubcommand("apply-reward", new Apply());
        var parsed = parser.parseArgs(args).subcommand();
        if (parsed == null) throw new IllegalArgumentException("Expected generate-outcome or apply-reward");
        Operation opts = (Operation) parsed.commandSpec().userObject();
        // Inspect the schema without opening the state graph. Only cache misses require a generator.
        try (var context = opts.algorithm.open("apply-reward")) {
            var task = new OutcomeTask(context);
            var id = context.algorithmDefinition().algorithmId();
            String tablePath = new Path(opts.reuseRoot, encode(id.algorithmName()) + "@" + encode(id.algorithmVersion())).toString();
            var rows = spark.read().textFile(opts.predictions).map((MapFunction<String, Row>) line -> {
                var p = OutcomePrediction.parse(line);
                if (p.dt() == null) throw new IllegalArgumentException("Delta outcome reuse requires source dt on " + p.exampleId());
                return RowFactory.create(p.dt(), p.exampleId(), line, p.actionIds().toArray(String[]::new));
            }, Encoders.row(PREDICTION)).persist();
            try {
                var result = new LinkedHashMap<String, Object>();
                result.put("generator", id.value());
                result.put("table", tablePath);
                opts.execute(spark, task, tablePath, rows, result);
                var file = opts.metadataFile(result);
                result.put("metadata_file", file.toString());
                Files.createDirectories(file.getParent());
                new ObjectMapper().writeValue(file.toFile(), result);
                return result;
            } finally {
                rows.unpersist();
            }
        }
    }

    private static long latestVersion(SparkSession spark, String path) {
        return DeltaTable.forPath(spark, path).history(1).select("version").first().getLong(0);
    }

    private static Object[] dates(Dataset<Row> predictions) {
        return predictions.select("dt").distinct().as(Encoders.STRING()).collectAsList().toArray();
    }

    private static Dataset<Row> actionPairs(Dataset<Row> predictions) {
        return predictions.select(col("dt"), col("example_id"), explode(col("actions")).alias("action_id")).distinct();
    }

    private static long generate(SparkSession spark, OutcomeTask task, Map<String, OutcomeGeneration.Requested> requested,
            String reuseRoot, String source, String tablePath, String runId, Timestamp started, Map<String, Object> metadata)
            throws Exception {
        var files = new OutcomeDriverFiles(new Path(reuseRoot), spark.sparkContext().hadoopConfiguration());
        var stage = new Path(files.root, ".staging/outcomes-" + runId + ".parquet");
        files.createDirectories(stage.getParent());
        long[] written = {0};
        Throwable generationFailure = null;
        try {
            try (var writer = OutcomeFiles.parquetWriter(files.parquet(stage), task.schema())) {
                var it = spark.read().option("recursiveFileLookup", true).textFile(source).toLocalIterator();
                var lines = StreamSupport.stream(Spliterators.spliteratorUnknownSize(it, Spliterator.ORDERED), false);
                try (lines) {
                    metadata.put("generator_metadata", task.generate(requested, lines, row -> {
                        try {
                            writer.write(row);
                            written[0]++;
                        } catch (IOException e) { throw new UncheckedIOException(e); }
                    }));
                } catch (Exception | Error e) {
                    generationFailure = e;
                }
            }
            // A retry can reuse completed provider calls even if later calls failed.
            if (written[0] > 0) {
                spark.read().parquet(stage.toString()).withColumn("run_started_at", lit(started))
                        .withColumn("run_id", lit(runId)).write().format("delta").mode("append")
                        .option("userMetadata", runId).save(tablePath);
            }
            if (generationFailure instanceof Exception failure) throw failure;
            if (generationFailure instanceof Error error) throw error;
            return DeltaTable.forPath(spark, tablePath).history().filter(col("userMetadata").equalTo(runId))
                    .select("version").first().getLong(0);
        } catch (Exception failure) {
            if (generationFailure != null && generationFailure != failure) failure.addSuppressed(generationFailure);
            throw failure;
        } finally {
            files.deleteIfExists(stage);
        }
    }

    private static Dataset<Row> snapshot(SparkSession spark, String path, long version, Object[] dates) {
        return spark.read().format("delta").option("versionAsOf", version).load(path)
                .filter(dates.length == 0 ? lit(false) : col("dt").isin(dates));
    }

    static Dataset<Row> earliest(Dataset<Row> history) {
        var order = Window.partitionBy(col("dt"), col("example_id"), col("action_id"))
                .orderBy(col("run_started_at"), col("run_id"));
        return history.withColumn("$choice", row_number().over(order)).filter(col("$choice").equalTo(1)).drop("$choice");
    }

    private static void applyRewards(OutcomeDriverFiles output, OutcomeSchema<Object> schema, RewardFunction<Object> reward,
            Dataset<Row> predictions, Dataset<Row> outcomes, String runId) throws IOException {
        var fields = new ArrayList<Column>();
        fields.add(col("action_id"));
        schema.fields().forEach(f -> fields.add(col(f.name())));
        var perExample = outcomes.groupBy("dt", "example_id").agg(collect_list(struct(fields.toArray(Column[]::new))).alias("outcomes"));
        var joined = predictions.join(perExample, EXAMPLE, "left").select("line", "outcomes");
        var stage = new Path(output.root.getParent(), ".rewards-" + runId);
        var part = new Path(stage, "part-00000.jsonl");
        output.createDirectories(stage);
        try {
            try (var writer = new BufferedWriter(new OutputStreamWriter(output.create(part),
                    StandardCharsets.UTF_8))) {
                var it = joined.toLocalIterator();
                while (it.hasNext()) {
                    Row row = it.next();
                    var rewards = new HashMap<String, Double>();
                    if (!row.isNullAt(1)) {
                        for (Row outcome : row.<Row>getList(1)) {
                            var values = new HashMap<String, Object>();
                            for (var field : schema.fields()) {
                                int index = outcome.fieldIndex(field.name());
                                Object v = outcome.get(index);
                                if (v != null && outcome.schema().apply(index).dataType() instanceof ArrayType) {
                                    v = outcome.getList(index);
                                }
                                values.put(field.name(), v);
                            }
                            rewards.put(outcome.getString(0), reward.applyAsDouble(schema.fromValues(values)));
                        }
                    }
                    writer.write(OutcomePrediction.parse(row.getString(0)).applyRewards(rewards));
                    writer.newLine();
                }
            }
            output.publish(stage);
        } finally {
            output.deleteIfExists(part);
            output.deleteIfExists(stage);
        }
    }

    private static String encode(String name) { return URLEncoder.encode(name, StandardCharsets.UTF_8); }

    private static StructType tableType(OutcomeSchema<?> schema) {
        var type = new StructType().add("dt", StringType, false).add("example_id", StringType, false)
                .add("action_id", StringType, false).add("run_id", StringType, false).add("run_started_at", TimestampType, false);
        for (var f : schema.fields()) {
            DataType dataType = switch (f.type()) {
                case STRING -> StringType;
                case INT -> IntegerType;
                case LONG -> LongType;
                case FLOAT -> FloatType;
                case DOUBLE -> DoubleType;
                case BOOLEAN -> BooleanType;
                case BYTES -> BinaryType;
                case STRING_LIST -> createArrayType(StringType, false);
                case LONG_LIST -> createArrayType(LongType, false);
                case DOUBLE_LIST -> createArrayType(DoubleType, false);
            };
            type = type.add(f.name(), dataType, f.nullable());
        }
        return type;
    }
}
