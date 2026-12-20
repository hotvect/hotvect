package com.hotvect.offlineutils.commandline;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.api.codec.common.ExampleDecoder;
import com.hotvect.api.codec.common.ExampleEncoder;
import com.hotvect.api.data.common.Example;
import com.hotvect.api.data.OfflineRequest;
import com.hotvect.offlineutils.hotdeploy.AlgorithmOfflineSupporterFactory;
import com.hotvect.onlineutils.concurrency.fileutils.OrderedFileMapper;
import com.hotvect.onlineutils.concurrency.fileutils.UnorderedFileMapper;
import com.hotvect.onlineutils.concurrency.fileutils.UnorderedFileWriter;
import com.hotvect.utils.ListTransform;

import java.io.File;
import java.nio.ByteBuffer;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Optional;
import java.util.function.Function;

import static com.google.common.base.Preconditions.checkArgument;
import static com.google.common.base.Preconditions.checkState;
import static java.lang.Math.max;
import static java.lang.Math.min;

public class EncodeTask<EXAMPLE extends Example<? extends OfflineRequest, ?>> extends Task {
    protected EncodeTask(OfflineTaskContext offlineTaskContext) {
        super(offlineTaskContext);
    }

    @Override
    protected Map<String, Object> perform() throws Exception {
        Options options = offlineTaskContext.options();
        var encoding = offlineTaskContext.encodingRuntime();
        var definition = encoding.representativeDefinition();
        try (var factory = new AlgorithmOfflineSupporterFactory(encoding.classLoader())) {
            ExampleEncoder<EXAMPLE> exampleEncoder = factory.createTrainEncoder(definition, encoding.dependency());
            ExampleDecoder<EXAMPLE> trainDecoder = factory.getTrainDecoder(definition);
            String extension = resolveEncodedFileExtension(exampleEncoder);

            Optional<String> schemaDescription = exampleEncoder.schemaDescription();
            if (schemaDescription.isPresent()) {
                checkArgument(
                        options.schemaDescriptionFile != null,
                        "Your algorithm needs a schema description, but your script did not provide --schema file location. This is e.g. column_description.tsv"
                );
                Files.writeString(
                        options.schemaDescriptionFile.toPath(),
                        schemaDescription.get(),
                        StandardCharsets.UTF_8);
            }

            Function<String, List<ByteBuffer>> transformation = trainDecoder.andThen(
                    s -> ListTransform.map(s, exampleEncoder));

            Optional<String> orderingSpec = definition.trainDecoderParameter()
                    .flatMap(hp -> Optional.ofNullable(hp.get("ordering")).map(JsonNode::asText));

            int writerNumShardsFromAlgoDef = definition.transformerParameter()
                    .flatMap(hp -> Optional.ofNullable(hp.get("writer_num_shards")).map(JsonNode::asInt))
                    .orElse(-1);

            int writerNumShards = options.writerNumShards != -1
                    ? options.writerNumShards
                    : writerNumShardsFromAlgoDef;

            boolean orderedOutput = resolveOrderedOutput(
                    orderingSpec.map("ordered"::equalsIgnoreCase).orElse(false),
                    "encode"
            );

            boolean mappingsMode = !options.sourceDestMappings.isEmpty();
            List<SourceDestMapping> mappings;
            if (mappingsMode) {
                mappings = options.sourceDestMappings;
            } else {
                checkState(
                        options.sourceFiles.size() == 1 && options.sourceFiles.containsKey("default"),
                        "Only one source file type is supported for encode tasks"
                );
                mappings = List.of(new SourceDestMapping(
                        options.sourceFiles.get("default"),
                        options.destinationFile
                ));
            }

            Map<String, Object> metadata = new LinkedHashMap<>();
            List<Map<String, Object>> mappingResults = new ArrayList<>();
            long recordsWritten = 0;
            for (SourceDestMapping mapping : mappings) {
                Map<String, Object> encodeMetadata = encode(
                        mapping.sources(),
                        mapping.dest(),
                        transformation,
                        extension,
                        orderedOutput,
                        writerNumShards
                );
                recordsWritten += (long) encodeMetadata.getOrDefault(
                        orderedOutput ? "total_record_count" : "lines_written", 0L);
                if (mappingsMode) {
                    Map<String, Object> result = new LinkedHashMap<>();
                    result.put("sources", mapping.sources().stream().map(File::toString).toList());
                    result.put("dest", mapping.dest().toString());
                    result.put("metadata", encodeMetadata);
                    mappingResults.add(result);
                } else {
                    metadata = encodeMetadata;
                }
            }
            // A committed partition may be empty; require data across the complete encoding run.
            if (recordsWritten == 0) {
                throw new Exception("No rows have been written.");
            }
            if (mappingsMode) {
                metadata.put("source_dest_mappings", mappingResults);
            }
            metadata.put("example_decoder", implementationClassName(trainDecoder));
            metadata.put("example_encoder", implementationClassName(exampleEncoder));
            offlineTaskContext.addSourceMetadata(metadata, "BATCH/OFFLINE");
            return metadata;
        }
    }

    private String resolveEncodedFileExtension(ExampleEncoder<?> encoder) {
        String extension;
        try {
            extension = encoder.encodedFileExtension();
        } catch (UnsupportedOperationException e) {
            LOGGER.warn(
                    "Legacy encoder {} does not implement encodedFileExtension(); writing part files without an extension.",
                    encoder.getClass().getName()
            );
            extension = "";
        }
        if (extension == null) {
            throw new IllegalStateException(
                    "Encoder " + encoder.getClass().getName() + " returned null from encodedFileExtension(). "
                            + "Return \"\" or a leading dot, e.g. \".tfrecord\", \".tsv\", \".jsonl\""
            );
        }
        if (!extension.isEmpty() && !extension.startsWith(".")) {
            throw new IllegalStateException(
                    "Encoder " + encoder.getClass().getName()
                            + " returned an invalid file extension from encodedFileExtension(): "
                            + extension + ". Expected \"\" or a leading dot, e.g. \".tfrecord\", \".tsv\", \".jsonl\""
            );
        }
        return extension;
    }

    private static String implementationClassName(Object implementation) {
        Class<?> implementationClass = implementation.getClass();
        String canonicalName = implementationClass.getCanonicalName();
        return canonicalName != null ? canonicalName : implementationClass.getName();
    }

    private Map<String, Object> encode(
            List<File> sourceFiles,
            File destination,
            Function<String, List<ByteBuffer>> transformation,
            String extension,
            boolean orderedOutput,
            int writerNumShards
    ) throws Exception {
        Options options = offlineTaskContext.options();
        File destinationDir = buildDestinationDirectory(destination);
        Map<String, Object> metadata;

        if (orderedOutput) {
            int nRecommendedComputationThread = min(
                    8,
                    max(Runtime.getRuntime().availableProcessors() - 1, 1)
            );

            File orderedDest = new File(
                    destinationDir,
                    String.format(Locale.ROOT, UnorderedFileWriter.DEFAULT_OUTPUT_FILE_PATTERN, 0, extension)
            );
            OrderedFileMapper processor = OrderedFileMapper.mapper(
                    this.offlineTaskContext.meterRegistry(),
                    sourceFiles,
                    orderedDest,
                    transformation,
                    options.maxThreads <= 0 ? nRecommendedComputationThread : options.maxThreads,
                    options.queueLength <= 0 ? nRecommendedComputationThread * 4 : options.queueLength,
                    options.batchSize,
                    options.samples
            );
            metadata = processor.call();

        } else {
            int nRecommendedComputationThread = min(
                    128,
                    max(Runtime.getRuntime().availableProcessors() - 1, 1)
            );

            int effectiveWriterNumShards = writerNumShards;
            if (effectiveWriterNumShards <= 0) {
                effectiveWriterNumShards = max(1, min((int) (nRecommendedComputationThread / 2.5), 16));
                LOGGER.info("Auto-determined writer-num-shards: {} (based on {} computation threads)",
                           effectiveWriterNumShards, nRecommendedComputationThread);
            }

            UnorderedFileMapper.Builder<String> mapperBuilder = UnorderedFileMapper.builder(
                    sourceFiles,
                    destinationDir,
                    transformation
            )
                    .meterRegistry(this.offlineTaskContext.meterRegistry())
                    .nThreads(options.maxThreads < 0 ? nRecommendedComputationThread : options.maxThreads)
                    .batchSize(options.batchSize)
                    .extension(extension)
                    .numberOfShards(effectiveWriterNumShards);
            Integer readQueueSize = resolveReadQueueSize();
            Integer writeQueueSize = resolveWriteQueueSize();
            if (readQueueSize != null) {
                mapperBuilder = mapperBuilder.readQueueSize(readQueueSize);
            }
            if (writeQueueSize != null) {
                mapperBuilder = mapperBuilder.writeQueueSize(writeQueueSize);
            }
            UnorderedFileMapper<String> mapper = mapperBuilder.build();
            metadata = callUnorderedFileMapper(mapper);

        }
        return metadata;
    }

    protected Map<String, Object> callUnorderedFileMapper(UnorderedFileMapper<String> mapper) throws Exception {
        return mapper.call();
    }

    private File buildDestinationDirectory(File baseDestination) {
        String baseName = baseDestination.getName();
        String parent = baseDestination.getParent();

        File shardDirectory = parent == null ? new File(baseName) : new File(parent, baseName);
        if (!shardDirectory.exists() && !shardDirectory.mkdirs()) {
            throw new IllegalStateException("Failed to create destination directory: " + shardDirectory);
        }
        return shardDirectory;
    }

}
