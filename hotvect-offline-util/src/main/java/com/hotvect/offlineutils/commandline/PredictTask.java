package com.hotvect.offlineutils.commandline;


import com.fasterxml.jackson.core.JsonPointer;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.api.algodefinition.AlgorithmInstance;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;
import com.hotvect.api.algodefinition.common.RewardFunction;
import com.hotvect.api.algorithms.*;
import com.hotvect.api.codec.common.ExampleDecoder;
import com.hotvect.api.data.common.Example;
import com.hotvect.api.data.OfflineRequest;
import com.hotvect.api.data.ranking.OfflineRankingRequest;
import com.hotvect.api.data.ranking.RankingExample;
import com.hotvect.api.data.topk.OfflineTopKRequest;
import com.hotvect.api.data.topk.TopKExample;
import com.hotvect.offlineutils.export.*;
import com.hotvect.offlineutils.hotdeploy.AlgorithmOfflineSupporterFactory;
import com.hotvect.onlineutils.concurrency.ConcurrentUtils;
import com.hotvect.onlineutils.concurrency.fileutils.OrderedFileMapper;
import com.hotvect.onlineutils.concurrency.fileutils.RecordReader;
import com.hotvect.onlineutils.concurrency.fileutils.UnorderedFileMapper;
import com.hotvect.onlineutils.concurrency.fileutils.UnorderedFileWriter;
import com.hotvect.onlineutils.serving.AlgorithmSelection;
import com.hotvect.onlineutils.serving.EmsPredictionRuntime;
import com.hotvect.onlineutils.hotdeploy.util.MalformedAlgorithmException;
import com.hotvect.onlineutils.serving.SelectedAlgorithmRuntime;
import com.hotvect.onlineutils.serving.SlotAssignment;
import com.hotvect.utils.HyperparamUtils;
import com.hotvect.utils.ListTransform;

import java.io.File;
import java.io.IOException;
import java.nio.ByteBuffer;
import java.time.Instant;
import java.util.TreeMap;
import java.util.HashMap;
import java.util.Iterator;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Optional;
import java.util.Comparator;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.LongAdder;
import java.util.function.Function;

import static com.google.common.base.Preconditions.checkState;
import static java.lang.Math.max;
import static java.lang.Math.min;

public class PredictTask<EXAMPLE extends Example<? extends OfflineRequest, ?>, ALGO extends Algorithm, OUTCOME> extends Task {
    private static final String PREDICTION_EXTENSION = ".jsonl";
    private static final ObjectMapper OBJECT_MAPPER = new ObjectMapper();
    private final JsonPointer assignmentKeyPointer;
    private final Map<AlgorithmRuntimeId, Function<String, List<PredictionResult>>> emsHandlers = new ConcurrentHashMap<>();
    private final Map<AlgorithmSelection, LongAdder> emsSelectionCounts = new ConcurrentHashMap<>();

    @FunctionalInterface
    private interface RecordedPrediction {
        List<PredictionResult> predict(String json, AlgorithmRuntimeId recordedRuntimeId, JsonNode selection,
                                 JsonNode recordedSelection, boolean estimated);
    }

    protected PredictTask(OfflineTaskContext offlineTaskContext) {
        super(offlineTaskContext);
        this.assignmentKeyPointer = offlineTaskContext.source() instanceof OfflineTaskContext.EmsRuntime ems
                && !ems.replayServingSelection()
                ? JsonPointer.compile(ems.assignmentKeyJsonPointer())
                : null;
    }


    @Override
    protected Map<String, Object> perform() throws Exception {
        return switch (offlineTaskContext.source()) {
            case OfflineTaskContext.PredictionRuntime prediction -> {
                Map<String, Object> result = performPrediction(
                        predictionHandler(prediction.instance(), prediction.classLoader()));
                offlineTaskContext.addSourceMetadata(result, "BATCH/OFFLINE");
                yield result;
            }
            case OfflineTaskContext.EmsRuntime ems -> performEmsPrediction(ems);
            case OfflineTaskContext.EncodingRuntime ignored -> throw new IllegalArgumentException("Encoding runtime cannot predict");
            case OfflineTaskContext.ArtifactContext ignored -> throw new IllegalArgumentException("Prediction requires a prepared model");
        };
    }

    private Map<String, Object> performEmsPrediction(
            OfflineTaskContext.EmsRuntime source) throws Exception {
        if (source.replayServingSelection()) {
            return performRecordedPrediction(source);
        }
        Map<String, Object> result = performPrediction(json -> predictEmsRecord(source, json));
        result.put("ems_root_slot", source.rootSlot());
        result.put("ems_assignment_key_json_pointer", source.assignmentKeyJsonPointer());
        result.put("ems_state_source", source.stateSource());
        result.put("ems_execution_context", "BATCH/OFFLINE");
        result.put("ems_compositions", emsCompositionMetadata());
        return result;
    }

    @SuppressWarnings({"rawtypes", "unchecked"})
    private Map<String, Object> performRecordedPrediction(OfflineTaskContext.EmsRuntime source) throws Exception {
        List<ServingSelectionReplay.Prepared<RecordedPrediction>> handlers = new ArrayList<>();
        // Equal latest runtime IDs can still cover different histories in different pinned snapshots.
        for (EmsPredictionRuntime runtime : source.runtimes()) {
            for (SelectedAlgorithmRuntime candidate : runtime.preparedCompositions()) {
                var context = candidate.context();
                var instance = context.algorithmInstance();
                var candidateDefinition = instance.algorithmDefinition();
                try (var supporter = new AlgorithmOfflineSupporterFactory(context.rootArtifactClassLoader())) {
                    ExampleDecoder<EXAMPLE> decoder = supporter.getTestDecoder(candidateDefinition);
                    RewardFunction<OUTCOME> reward = candidateDefinition.rewardFunctionFactoryName() == null
                            ? null : supporter.getRewardFunction(candidateDefinition);
                    Function<EXAMPLE, PredictionResult> formatter = getOutputFormatter(instance.algorithm(), reward);
                    handlers.add(new ServingSelectionReplay.Prepared<>(candidate.selection(),
                            (json, recordedRuntimeId, selection, recordedSelection, estimated) -> ListTransform.map(decoder.apply(json), example -> {
                                var prediction = formatter.apply(withRecordedRuntimeId(example, recordedRuntimeId));
                                prediction.json().set(source.candidateRoot() ? "candidate_selection" : "replayed_selection", selection);
                                if (estimated) {
                                    prediction.json().put("selection_estimated", true);
                                }
                                if (estimated || source.candidateRoot()) {
                                    prediction.json().set("recorded_selection", recordedSelection);
                                }
                                return prediction;
                            }),
                            runtime.historicalParameterIds()));
                }
            }
        }
        var replay = new ServingSelectionReplay<>(source.rootSlot(), handlers, source.debugDataJsonPointer(),
                source.requestTimeJsonPointer(), source.assignmentKeyJsonPointer(), timeSelection(source),
                source.candidateRoot(), source.periods().stream()
                        .flatMap(period -> period.state().algorithms().values().stream())
                        .map(com.hotvect.onlineutils.experimentmanagement.models.AlgorithmMetadata::algorithmId)
                        .collect(java.util.stream.Collectors.toSet()));
        var selectionJson = new ConcurrentHashMap<AlgorithmSelection, JsonNode>();
        Map<String, Object> result = performPrediction(json -> {
            var selected = replay.select(json);
            if (selected.isEmpty()) {
                return List.of();
            }
            var match = selected.orElseThrow();
            JsonNode selection = selectionJson.computeIfAbsent(match.selection(), OBJECT_MAPPER::valueToTree);
            List<PredictionResult> predictions = match.value().predict(match.decoderInput(),
                    match.recordedSelection() == null ? null : match.recordedSelection().runtimeId(), selection,
                    OBJECT_MAPPER.valueToTree(match.recordedSelection()), match.estimated());
            replay.recordPredictions(match.selection(), predictions.size());
            return predictions;
        }, true);
        result.put("ems_root_slot", source.rootSlot());
        result.put("ems_state_sources", source.stateSources());
        result.put("ems_execution_context", "BATCH/OFFLINE");
        result.put(source.candidateRoot() ? "historical_prediction" : "serving_selection_replay", replay.report());
        return result;
    }

    private record PeriodRouting(Instant through, EmsPredictionRuntime runtime,
            Map<Map<String, String>, AlgorithmSelection> byVariants) { }

    static ServingSelectionReplay.TimeSelection timeSelection(OfflineTaskContext.EmsRuntime source) {
        if (source.periods().isEmpty()) return null;
        var periods = new TreeMap<Instant, PeriodRouting>();
        for (int i = 0; i < source.periods().size(); i++) {
            var period = source.periods().get(i);
            var runtime = source.runtimes().get(i);
            var byVariants = new HashMap<Map<String, String>, AlgorithmSelection>();
            for (var prepared : runtime.preparedCompositions()) {
                byVariants.put(variantIds(prepared.selection()), prepared.selection());
            }
            periods.put(period.from(), new PeriodRouting(period.through(), runtime, Map.copyOf(byVariants)));
        }
        return (at, recorded, key) -> {
            var entry = periods.floorEntry(at);
            if (entry == null || !at.isBefore(entry.getValue().through())) return null;
            var period = entry.getValue();
            if (source.candidateRoot()) {
                var selected = period.runtime().selectCandidate(recorded, key);
                return selected == null ? null : selected.selection();
            }
            if (recorded != null) {
                var retained = period.byVariants().get(variantIds(recorded));
                if (retained != null) return retained;
            }
            return key == null ? null : period.runtime().select(key).selection();
        };
    }

    private static Map<String, String> variantIds(AlgorithmSelection selection) {
        var variants = new HashMap<String, String>();
        selection.assignments().forEach((slot, assignment) -> variants.put(slot, assignment.variantId()));
        return variants;
    }

    /** Attach the recorded graph directly; the rest of the decoded example stays intact. */
    @SuppressWarnings({"rawtypes", "unchecked"})
    static <E extends Example<? extends OfflineRequest, ?>> E withRecordedRuntimeId(
            E example, AlgorithmRuntimeId recordedRuntimeId) {
        if (recordedRuntimeId == null) return example;
        return (E) switch (example) {
            case RankingExample ranking -> {
                var original = ranking.request();
                var selected = OfflineRankingRequest.ofAvailableActions(original.exampleId(), original.shared(),
                        original.actions(), original.featureStoreResponseContainer(), original.additionalProperties(),
                        original.occurredAt(), recordedRuntimeId);
                yield new RankingExample(ranking.exampleId(), selected, ranking.outcomes());
            }
            case TopKExample topK -> {
                var original = topK.request();
                var selected = OfflineTopKRequest.newOfflineTopKRequest(original.exampleId(), original.occurredAt(),
                        original.shared(), original.k(), original.featureStoreResponseContainer(), recordedRuntimeId);
                yield new TopKExample(topK.exampleId(), selected, topK.outcomes());
            }
            default -> throw new IllegalArgumentException("Unsupported prediction example: " + example.getClass());
        };
    }

    private Map<String, Object> performPrediction(
            Function<String, List<PredictionResult>> transformation) throws Exception {
        return performPrediction(transformation, false);
    }

    private Map<String, Object> performPrediction(
            Function<String, List<PredictionResult>> transformation, boolean allowEmpty) throws Exception {
        boolean orderedOutput = shouldWriteOrderedPrediction();
        if (orderedOutput && this.offlineTaskContext.options().writerNumShards > 1) {
            throw new IllegalArgumentException(
                    "writer-num-shards > 1 may only be used with unordered predict output."
            );
        }

        checkState(
                this.offlineTaskContext.options().sourceFiles.size() == 1 &&
                        this.offlineTaskContext.options().sourceFiles.keySet().iterator().next().equals("default"),
                "Only one source file type is supported for predict tasks"
        );

        Map<String, Object> result = new HashMap<>(orderedOutput
                ? performOrderedPrediction(transformation)
                : performUnorderedPrediction(transformation));

        long totalRecordCount = ((Number) result.getOrDefault(
                "total_record_count",
                result.getOrDefault("lines_written", 0L))).longValue();
        if (totalRecordCount == 0L && !allowEmpty) {
            throw new Exception("No rows have been written.");
        }

        result.putIfAbsent("total_record_count", totalRecordCount);
        result.putIfAbsent("lines_written", totalRecordCount);
        result.put("prediction_output_ordering", orderedOutput ? "ordered" : "unordered");
        return result;
    }

    private List<PredictionResult> predictEmsRecord(
            OfflineTaskContext.EmsRuntime source,
            String json) {
        String assignmentKey = assignmentKey(assignmentKeyPointer, json);
        SelectedAlgorithmRuntime selected = source.runtime().select(assignmentKey);
        List<PredictionResult> predictions = emsHandlers
                .computeIfAbsent(
                        selected.context().runtimeId(),
                        ignored -> predictionHandler(selected.context().algorithmInstance(), selected.context().rootArtifactClassLoader()))
                .apply(json);
        emsSelectionCounts.computeIfAbsent(selected.selection(), ignored -> new LongAdder()).increment();
        return predictions;
    }

    static String assignmentKey(JsonPointer pointer, String json) {
        final JsonNode record;
        try {
            record = OBJECT_MAPPER.readTree(json);
        } catch (IOException error) {
            throw new IllegalArgumentException("Could not parse prediction input as JSON", error);
        }
        JsonNode value = record.at(pointer);
        if (value.isMissingNode() || value.isNull() || !value.isValueNode()) {
            throw new IllegalArgumentException(
                    "Prediction input does not contain a scalar EMS assignment key at " + pointer);
        }
        String assignmentKey = value.asText();
        if (assignmentKey.isBlank()) {
            throw new IllegalArgumentException(
                    "Prediction input contains a blank EMS assignment key at " + pointer);
        }
        return assignmentKey;
    }

    @SuppressWarnings({"rawtypes", "unchecked"})
    private Function<String, List<PredictionResult>> predictionHandler(AlgorithmInstance<?> instance, ClassLoader loader) {
        var supporter = new AlgorithmOfflineSupporterFactory(loader);
        ExampleDecoder<EXAMPLE> decoder = supporter.getTestDecoder(instance.algorithmDefinition());
        RewardFunction<OUTCOME> rewardFunction = instance.algorithmDefinition().rewardFunctionFactoryName() == null
                ? null : supporter.getRewardFunction(instance.algorithmDefinition());
        Function<EXAMPLE, PredictionResult> formatter = getOutputFormatter(instance.algorithm(), rewardFunction);
        return decoder.andThen(examples -> ListTransform.map(examples,
                formatter));
    }

    private List<Map<String, Object>> emsCompositionMetadata() {
        return emsCompositionMetadata(emsSelectionCounts);
    }

    static List<Map<String, Object>> emsCompositionMetadata(
            Map<AlgorithmSelection, LongAdder> selectionCounts) {
        ArrayList<Map.Entry<AlgorithmSelection, LongAdder>> entries = new ArrayList<>(
                selectionCounts.entrySet());
        entries.sort(Map.Entry.comparingByKey(PredictTask::compareSelections));
        ArrayList<Map<String, Object>> result = new ArrayList<>();
        for (Map.Entry<AlgorithmSelection, LongAdder> entry : entries) {
            LinkedHashMap<String, Object> composition = new LinkedHashMap<>();
            composition.put("record_count", entry.getValue().sum());
            // Keep the recorded-selection wire format intact when Main writes snake_case metadata.
            composition.put("selection", OBJECT_MAPPER.valueToTree(entry.getKey()));
            result.add(composition);
        }
        return List.copyOf(result);
    }

    private static int compareSelections(
            AlgorithmSelection left,
            AlgorithmSelection right) {
        int compared = left.runtimeId().value().compareTo(right.runtimeId().value());
        if (compared != 0) {
            return compared;
        }
        compared = left.rootSlot().compareTo(right.rootSlot());
        if (compared != 0) {
            return compared;
        }
        return compareMaps(
                left.assignments(),
                right.assignments(),
                PredictTask::compareAssignments);
    }

    private static int compareAssignments(SlotAssignment left, SlotAssignment right) {
        int compared = left.variantId().compareTo(right.variantId());
        return compared != 0 ? compared : compareAlgorithms(left.algorithm(), right.algorithm());
    }

    private static int compareAlgorithms(ParameterizedAlgorithmId left, ParameterizedAlgorithmId right) {
        return left.value().compareTo(right.value());
    }

    private static <VALUE> int compareMaps(
            Map<String, VALUE> left,
            Map<String, VALUE> right,
            Comparator<VALUE> valueComparator) {
        Iterator<Map.Entry<String, VALUE>> leftEntries = left.entrySet().iterator();
        Iterator<Map.Entry<String, VALUE>> rightEntries = right.entrySet().iterator();
        while (leftEntries.hasNext() && rightEntries.hasNext()) {
            Map.Entry<String, VALUE> leftEntry = leftEntries.next();
            Map.Entry<String, VALUE> rightEntry = rightEntries.next();
            int compared = leftEntry.getKey().compareTo(rightEntry.getKey());
            if (compared != 0) {
                return compared;
            }
            compared = valueComparator.compare(leftEntry.getValue(), rightEntry.getValue());
            if (compared != 0) {
                return compared;
            }
        }
        return Boolean.compare(leftEntries.hasNext(), rightEntries.hasNext());
    }

    private record SourceLine(String json, String dt) {
        static RecordReader<SourceLine> open(File file) {
            String dt = partition(file.getAbsoluteFile());
            try {
                // Mounted request windows may give a partition a symlink alias.
                if (dt == null) dt = partition(file.getCanonicalFile());
            } catch (IOException e) {
                throw new java.io.UncheckedIOException(e);
            }
            String partition = dt;
            return RecordReader.<String>create(file).map(json -> new SourceLine(json, partition));
        }

        private static String partition(File file) {
            for (File dir = file.getParentFile(); dir != null; dir = dir.getParentFile()) {
                if (dir.getName().startsWith("dt=")) return dir.getName().substring(3);
            }
            return null;
        }
    }

    private Function<SourceLine, List<ByteBuffer>> serialize(Function<String, List<PredictionResult>> predict) {
        return line -> ListTransform.map(predict.apply(line.json()), prediction -> {
            if (line.dt() != null) prediction.json().put("dt", line.dt());
            return prediction.toJsonLine();
        });
    }

    private Map<String, Object> performOrderedPrediction(Function<String, List<PredictionResult>> transformation) throws Exception {
        File predictionDirectory = ensurePredictionOutputDirectory(this.offlineTaskContext.options().destinationFile);
        File orderedPredictionShard = new File(
                predictionDirectory,
                String.format(Locale.ROOT, UnorderedFileWriter.DEFAULT_OUTPUT_FILE_PATTERN, 0, PREDICTION_EXTENSION)
        );
        OrderedFileMapper processor = new OrderedFileMapper(SourceLine::open,
                super.offlineTaskContext.meterRegistry(),
                super.offlineTaskContext.options().sourceFiles.values().iterator().next(),
                orderedPredictionShard,
                serialize(transformation),
                this.offlineTaskContext.options().maxThreads <= 0 ? max(Runtime.getRuntime().availableProcessors() - 1, 1) : this.offlineTaskContext.options().maxThreads,
                this.offlineTaskContext.options().queueLength,
                this.offlineTaskContext.options().batchSize,
                this.offlineTaskContext.options().samples
        );
        Map<String, Object> result = new HashMap<>(callOrderedFileMapper(processor));
        result.putIfAbsent("prediction_writer_num_shards", 1);
        return result;
    }

    private Map<String, Object> performUnorderedPrediction(Function<String, List<PredictionResult>> transformation) throws Exception {
        int nRecommendedComputationThreads = min(
                128,
                max(Runtime.getRuntime().availableProcessors() - 1, 1)
        );
        int effectiveComputationThreads = this.offlineTaskContext.options().maxThreads <= 0
                ? nRecommendedComputationThreads
                : this.offlineTaskContext.options().maxThreads;
        int effectiveWriterNumShards = resolveWriterNumShards(effectiveComputationThreads);
        File shardDirectory = ensurePredictionOutputDirectory(this.offlineTaskContext.options().destinationFile);

        UnorderedFileMapper.Builder<SourceLine> mapperBuilder = UnorderedFileMapper.<SourceLine>builder(
                        super.offlineTaskContext.options().sourceFiles.values().iterator().next(),
                        shardDirectory,
                        serialize(transformation)
                )
                .recordReader(SourceLine::open)
                .meterRegistry(super.offlineTaskContext.meterRegistry())
                .nThreads(effectiveComputationThreads)
                .batchSize(this.offlineTaskContext.options().batchSize)
                .extension(PREDICTION_EXTENSION)
                .numberOfShards(effectiveWriterNumShards);
        Integer readQueueSize = resolveReadQueueSize();
        Integer writeQueueSize = resolveWriteQueueSize();
        if (readQueueSize != null) {
            mapperBuilder = mapperBuilder.readQueueSize(readQueueSize);
        }
        if (writeQueueSize != null) {
            mapperBuilder = mapperBuilder.writeQueueSize(writeQueueSize);
        }

        int effectiveBatchSize = ConcurrentUtils.getBatchSize(Optional.of(this.offlineTaskContext.options().batchSize));
        int fallbackReadQueueSize = readQueueSize != null ? readQueueSize : effectiveComputationThreads * effectiveBatchSize * 4;
        int fallbackWriteQueueSize = writeQueueSize != null ? writeQueueSize : fallbackReadQueueSize;

        int explicitReaderThreads = resolveReaderThreads();
        if (explicitReaderThreads > 0) {
            mapperBuilder = mapperBuilder.readerThreads(explicitReaderThreads);
        }

        UnorderedFileMapper<?> processor = mapperBuilder.build();
        Map<String, Object> result = new HashMap<>(callUnorderedFileMapper(processor));
        long linesWritten = ((Number) result.getOrDefault("lines_written", 0L)).longValue();
        result.put("prediction_writer_num_shards", effectiveWriterNumShards);
        result.put("total_record_count", linesWritten);
        result.put(
                "prediction_effective_computation_threads",
                result.getOrDefault("unordered_mapper_computation_threads", effectiveComputationThreads)
        );
        result.put(
                "prediction_effective_read_queue_size",
                result.getOrDefault("unordered_mapper_read_queue_size", fallbackReadQueueSize)
        );
        result.put(
                "prediction_effective_write_queue_size",
                result.getOrDefault("unordered_mapper_write_queue_size", fallbackWriteQueueSize)
        );
        if (explicitReaderThreads > 0) {
            result.put(
                    "prediction_effective_reader_threads",
                    result.getOrDefault("unordered_mapper_reader_threads", explicitReaderThreads)
            );
        }
        return result;
    }

    private <EXAMPLE, ALGO, OUTCOME> Function<EXAMPLE, PredictionResult> getOutputFormatter(ALGO algo, RewardFunction<OUTCOME> rewardFunction) {
        boolean includeFeatureStoreResponses = offlineTaskContext.options().includeFeatureStoreResponses;
        if (algo instanceof Ranker ranker) {
            return new RankingResultFormatter(includeFeatureStoreResponses).format(rewardFunction, ranker);
        } else if (algo instanceof BulkScorer bulkScorer) {
            Ranker ranker = new BulkScoreGreedyRanker(bulkScorer);
            return new RankingResultFormatter(includeFeatureStoreResponses).format(rewardFunction, ranker);
        } else if (algo instanceof InteractiveSearch search) {
            return new InteractiveSearchResultFormatter().format(rewardFunction, search);
        } else if (algo instanceof Search search) {
            return new SearchResultFormatter().format(rewardFunction, search);
        } else if (algo instanceof MultiThemedTopK multiThemedTopK) {
            return new MultiThemedTopKResultFormatter().format(rewardFunction, multiThemedTopK);
        } else if (algo instanceof ThemedTopK themedTopK) {
            return new ThemedTopKResultFormatter().format(rewardFunction, themedTopK);
        } else if (algo instanceof TopK topK) {
            return new TopKResultFormatter().format(rewardFunction, topK);
        } else {
            throw new MalformedAlgorithmException(
                    "Unknown algorithm type: " + algo.getClass().getCanonicalName());
        }
    }

    protected Map<String, Object> callOrderedFileMapper(OrderedFileMapper processor) throws Exception {
        return processor.call();
    }

    protected Map<String, Object> callUnorderedFileMapper(UnorderedFileMapper<?> processor) throws Exception {
        return processor.call();
    }

    private boolean shouldWriteOrderedPrediction() {
        Optional<JsonNode> rawAlgorithmDefinition = Optional.of(
                this.offlineTaskContext.algorithmDefinition().rawAlgorithmDefinition());
        return resolveOrderedOutput(
                HyperparamUtils.getOrDefault(
                        rawAlgorithmDefinition,
                        JsonNode::asBoolean,
                        false,
                        "hotvect_execution_parameters",
                        "predict",
                        "ordered"
                ),
                "predict"
        );
    }

    private int resolveWriterNumShards(int effectiveComputationThreads) {
        if (this.offlineTaskContext.options().writerNumShards > 0) {
            return this.offlineTaskContext.options().writerNumShards;
        }

        Optional<JsonNode> rawAlgorithmDefinition = Optional.of(
                this.offlineTaskContext.algorithmDefinition().rawAlgorithmDefinition());
        int writerNumShards = HyperparamUtils.getOrDefault(
                rawAlgorithmDefinition,
                JsonNode::asInt,
                -1,
                "hotvect_execution_parameters",
                "predict",
                "writer_num_shards"
        );

        if (writerNumShards > 0) {
            return writerNumShards;
        }

        int effectiveWriterNumShards = max(1, min((int) (effectiveComputationThreads / 2.5), 16));
        LOGGER.info(
                "Auto-determined unordered predict writer-num-shards: {} (based on {} computation threads)",
                effectiveWriterNumShards,
                effectiveComputationThreads
        );
        return effectiveWriterNumShards;
    }

    private int resolveReaderThreads() {
        Optional<JsonNode> rawAlgorithmDefinition = Optional.of(
                this.offlineTaskContext.algorithmDefinition().rawAlgorithmDefinition());
        return HyperparamUtils.getOrDefault(
                rawAlgorithmDefinition,
                JsonNode::asInt,
                -1,
                "hotvect_execution_parameters",
                "predict",
                "reader_threads"
        );
    }

    private File ensurePredictionOutputDirectory(File destinationFile) throws IOException {
        if (destinationFile.exists()) {
            if (!destinationFile.isDirectory()) {
                throw new IOException("Predict destination must be a directory path or a non-existent path: " + destinationFile);
            }
            return destinationFile;
        }

        if (!destinationFile.mkdirs()) {
            throw new IOException("Failed to create prediction output directory: " + destinationFile);
        }
        return destinationFile;
    }
}
