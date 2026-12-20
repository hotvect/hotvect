package com.hotvect.offlineutils.commandline;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.input.Partitioned;
import com.hotvect.api.algodefinition.input.SourceData;
import com.hotvect.api.algodefinition.input.SourceLocation;
import com.hotvect.api.algodefinition.input.Unpartitioned;

import java.io.File;
import java.util.Arrays;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

abstract class GenerationTask extends Task {
    protected GenerationTask(OfflineTaskContext context) {
        super(context);
    }

    @Override
    protected Map<String, Object> doCall() throws Exception {
        String generatorClassName = generatorClassName();
        var options = offlineTaskContext.options();
        LOGGER.info("Running {}: algorithm={}, channels={}, source_paths={}, destination={}, generator={}",
                getClass().getSimpleName(), offlineTaskContext.algorithmDefinition().algorithmId(),
                options.sourceFiles.size(), options.sourceFiles.values().stream().mapToInt(java.util.List::size).sum(),
                options.destinationFile, generatorClassName);
        LOGGER.debug("Generation sources: {}", options.sourceFiles);
        return withTaskMetadata(
                perform(),
                generatorClassName,
                offlineTaskContext.options(),
                this.getClass().getSimpleName());
    }

    protected abstract String generatorClassName();

    Object newFileFactory(String name, Class<?>... contracts) throws ReflectiveOperationException {
        Class<?> type = Class.forName(name, false, offlineTaskContext.classLoader());
        for (Class<?> contract : contracts) {
            if (contract.isAssignableFrom(type)) {
                return type.getDeclaredConstructor().newInstance();
            }
        }
        throw new IllegalArgumentException(name + " must implement "
                + String.join(" or ", Arrays.stream(contracts).map(Class::getName).toList()));
    }

    static Map<String, Object> withTaskMetadata(
            Map<String, Object> generatorMetadata,
            String generatorClassName,
            Options options,
            String taskType) {
        Map<String, Object> metadata = new LinkedHashMap<>();
        if (generatorMetadata != null) {
            metadata.putAll(generatorMetadata);
        }
        metadata.put("task_type", taskType);
        metadata.put("metadata_location", options.metadataLocation.toString());
        metadata.put("destination_file", options.destinationFile.toString());
        metadata.put("source_file", options.sourceFiles.toString());
        metadata.put("state_generator", generatorClassName);
        return metadata;
    }

    /** The file runner and deprecated generator can only consume the exact mounted paths. */
    static Map<String, List<File>> mountedSourceFiles(Map<String, SourceData> sources, String consumer) {
        Map<String, List<File>> files = new LinkedHashMap<>();
        sources.forEach((name, source) -> {
            if (source.location() instanceof SourceLocation.Table table) {
                throw new IllegalArgumentException(consumer + " requires mounted files; source " + name
                        + " is a table: " + table.identifier() + ". Use the hotvect-spark runner for table sources.");
            }
            files.put(name, switch (source) {
                case Partitioned partitioned -> partitioned.partitions().stream().map(p -> p.path().toFile()).toList();
                case Unpartitioned unpartitioned -> List.of(unpartitioned.root().toFile());
            });
        });
        return files;
    }

    /** Typed generation commands also run without Python source planning. */
    static void rejectLegacySourceFields(AlgorithmDefinition definition) {
        definition.rawAlgorithmDefinition().path("source_data").properties().forEach(entry -> {
            JsonNode spec = entry.getValue();
            if (spec.has("s3_uri")) {
                throw new IllegalArgumentException("source_data." + entry.getKey()
                        + ".s3_uri is unsupported in Hotvect v12; use uri");
            }
            if (spec.has("number_of_days") || spec.has("lag_days")) {
                throw new IllegalArgumentException("source_data " + entry.getKey() + " of "
                        + definition.algorithmId() + " declares legacy number_of_days/lag_days; "
                        + "use lag and partition_duration, with window for snapshot inputs");
            }
        });
    }
}
