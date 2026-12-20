package com.hotvect.offlineutils.commandline;

import com.hotvect.api.algodefinition.common.*;
import com.hotvect.api.algodefinition.outcome.*;
import com.hotvect.api.data.OfflineRequest;
import com.hotvect.offlineutils.hotdeploy.AlgorithmOfflineSupporterFactory;
import com.hotvect.offlineutils.outcome.*;
import com.hotvect.onlineutils.concurrency.fileutils.FileUtils;
import com.hotvect.onlineutils.hotdeploy.StrictChildFirstClassLoader;
import java.io.*;
import java.nio.file.*;
import java.net.URL;
import java.util.*;
import java.util.stream.Stream;

/** Generates typed outcomes or applies a selected reward to an existing artifact. */
public final class OutcomeTask extends Task {
    private final OutcomeGeneratorFactory<OfflineRequest, Object> factory;
    private final OutcomeSchema<Object> schema;
    private final ClassLoader loader;

    @SuppressWarnings("unchecked")
    public OutcomeTask(OfflineTaskContext context) throws ReflectiveOperationException {
        super(context);
        loader = context.source() instanceof OfflineTaskContext.PredictionRuntime runtime
                ? runtime.classLoader() : ((OfflineTaskContext.ArtifactContext) context.source()).classLoader();
        var name = Objects.requireNonNull(context.algorithmDefinition().outcomeGeneratorFactoryName(),
                "Generator definition requires outcome_generator_factory_classname");
        factory = (OutcomeGeneratorFactory<OfflineRequest, Object>) Class.forName(name, true, loader)
                .asSubclass(OutcomeGeneratorFactory.class).getConstructor().newInstance();
        schema = Objects.requireNonNull(factory.schema());
    }

    public OutcomeSchema<Object> schema() { return schema; }

    @FunctionalInterface
    public interface Scoring {
        void apply(RewardFunction<Object> reward) throws IOException;
    }

    @SuppressWarnings("unchecked")
    public void applyReward(String factoryName, File rewardJar, Scoring scoring)
            throws IOException, ReflectiveOperationException {
        if (rewardJar != null && !rewardJar.isFile()) throw new FileNotFoundException(rewardJar.toString());
        try (var rewardLoader = rewardJar == null ? null : new StrictChildFirstClassLoader(
                new URL[] {rewardJar.toURI().toURL()}, loader, Set.of(factoryName))) {
            var factory = (RewardFunctionFactory<Object>) Class.forName(factoryName, true, rewardLoader == null ? loader : rewardLoader)
                    .asSubclass(RewardFunctionFactory.class).getConstructor().newInstance();
            var reward = Objects.requireNonNull(factory.get());
            scoring.apply(outcome -> {
                double value = reward.applyAsDouble(outcome);
                if (!Double.isFinite(value)) throw new IllegalArgumentException("Reward must be finite: " + value);
                return value;
            });
        }
    }

    @SuppressWarnings("unchecked")
    public Map<String, Object> generate(Map<String, OutcomeGeneration.Requested> requested, Stream<String> lines,
            java.util.function.Consumer<OutcomeRow<Object>> write) throws Exception {
        var definition = offlineTaskContext.algorithmDefinition();
        try (var supporter = new AlgorithmOfflineSupporterFactory(loader)) {
            var decoder = factory.requestDecoder(definition.testDecoderParametersMap()).orElseGet(() -> {
                var examples = supporter.getTestDecoder(definition);
                return line -> examples.apply(line).stream().map(e -> (OfflineRequest) e.request()).toList();
            });
            var runtime = (OfflineTaskContext.PredictionRuntime) offlineTaskContext.source();
            var generator = (OutcomeGenerator<OfflineRequest, Object>) runtime.instance().algorithm();
            return OutcomeGeneration.generate(generator, requested,
                    lines.flatMap(line -> decoder.decode(line).stream()), write);
        }
    }

    @Override protected Map<String, Object> perform() throws Exception {
        Options options = offlineTaskContext.options();
        var metadata = new LinkedHashMap<String, Object>();
        Path artifact = options.outcomes.toPath().toAbsolutePath();
        var predictions = predictionFiles(options.predictions.toPath());
        metadata.put("generator", offlineTaskContext.algorithmDefinition().algorithmId().value());
        metadata.put("outcomes", artifact.toString());
        var requested = new LinkedHashMap<String, OutcomeGeneration.Requested>();
        try (Stream<String> lines = FileUtils.readData(predictions)) {
            lines.map(OutcomePrediction::parse).forEach(p ->
                    OutcomeGeneration.request(requested, p.dt(), p.exampleId(), p.actionIds()));
        }
        if (offlineTaskContext.source() instanceof OfflineTaskContext.PredictionRuntime) {
            if (Files.exists(artifact)) throw new FileAlreadyExistsException(artifact.toString());
            Files.createDirectories(artifact.getParent());
            Path stage = Files.createTempDirectory(artifact.getParent(), ".outcomes-");
            Path file = stage.resolve(artifact.getFileName());
            try {
                try (var writer = OutcomeFiles.writer(file, schema);
                        Stream<String> lines = FileUtils.readData(options.sourceFiles.get("default"))) {
                    metadata.put("generator_metadata", generate(requested, lines, row -> {
                        try { writer.write(row); } catch (IOException ex) { throw new UncheckedIOException(ex); }
                    }));
                }
                Files.move(file, artifact);
            } finally {
                Files.deleteIfExists(file);
                Files.delete(stage);
            }
            return metadata;
        }

        Path dest = options.destinationFile.toPath().toAbsolutePath();
        if (Files.exists(dest)) throw new FileAlreadyExistsException(dest.toString());
        applyReward(options.rewardFunction, options.rewardJar,
                reward -> scorePredictions(predictions, requested, artifact, dest, reward));
        metadata.put("reward_function", options.rewardFunction);
        if (options.rewardJar != null) metadata.put("reward_jar", options.rewardJar.toString());
        return metadata;
    }

    private void scorePredictions(List<File> predictions, Map<String, OutcomeGeneration.Requested> requested,
            Path artifact, Path dest, RewardFunction<Object> reward) throws IOException {
        record ExampleKey(String dt, String exampleId) {}
        var rewards = new HashMap<ExampleKey, Map<String, Double>>();
        OutcomeFiles.read(artifact, schema, row -> {
            var target = requested.get(row.exampleId());
            if (target == null || !Objects.equals(target.dt(), row.dt()) || !target.actionIds().contains(row.actionId())) return;
            var values = rewards.computeIfAbsent(new ExampleKey(row.dt(), row.exampleId()), ignored -> new HashMap<>());
            if (values.putIfAbsent(row.actionId(), reward.applyAsDouble(row.outcome())) != null) {
                throw new IllegalArgumentException("Duplicate saved outcome for " + row.exampleId() + ", " + row.actionId());
            }
        });
        Files.createDirectories(dest.getParent());
        Path stage = Files.createTempDirectory(dest.getParent(), ".rewards-");
        Path part = stage.resolve("part-00000.jsonl");
        try {
            try (var writer = Files.newBufferedWriter(part); Stream<String> lines = FileUtils.readData(predictions)) {
                for (var it = lines.iterator(); it.hasNext();) {
                    var p = OutcomePrediction.parse(it.next());
                    writer.write(p.applyRewards(rewards.getOrDefault(new ExampleKey(p.dt(), p.exampleId()), Map.of())));
                    writer.newLine();
                }
            }
            Files.move(stage, dest);
        } finally {
            Files.deleteIfExists(part);
            Files.deleteIfExists(stage);
        }
    }

    private static List<File> predictionFiles(Path path) throws IOException {
        if (!Files.isDirectory(path)) return List.of(path.toFile());
        try (var files = Files.list(path)) {
            var shards = files.filter(Files::isRegularFile)
                    .filter(p -> p.getFileName().toString().matches("part-\\d+(?:-\\d+)*(?:\\.jsonl)?(?:\\.gz)?"))
                    .sorted().map(Path::toFile).toList();
            if (shards.isEmpty()) throw new IllegalArgumentException("No prediction shards in " + path);
            return shards;
        }
    }
}
