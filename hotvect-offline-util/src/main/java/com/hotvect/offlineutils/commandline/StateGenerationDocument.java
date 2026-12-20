package com.hotvect.offlineutils.commandline;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.api.algodefinition.input.Partition;
import com.hotvect.api.algodefinition.input.Partitioned;
import com.hotvect.api.algodefinition.input.SourceData;
import com.hotvect.api.algodefinition.input.SourceLocation;
import com.hotvect.api.algodefinition.input.Unpartitioned;
import com.hotvect.api.algodefinition.state.SnapshotGenerationRequest;
import com.hotvect.api.algodefinition.state.PatchGenerationRequest;
import java.io.File;
import java.io.IOException;
import java.nio.file.Path;
import java.time.Duration;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.util.ArrayList;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.Set;

/** Strict reader of the producer-to-JVM request for one independently generated state artifact. */
public final class StateGenerationDocument {
    private static final Set<String> FIELDS = Set.of("training_cutoff_time", "sources", "destination_dir");
    private static final Set<String> PARTITIONED_FIELDS = Set.of("root", "table", "partition_duration", "partitions");
    private static final Set<String> UNPARTITIONED_FIELDS = Set.of("root", "table");
    private static final Set<String> FILE_PARTITION_FIELDS = Set.of("path", "start");
    private static final Set<String> TABLE_PARTITION_FIELDS = Set.of("start");

    private StateGenerationDocument() {
    }

    public static SnapshotGenerationRequest read(File file) throws IOException {
        JsonNode json = new ObjectMapper().readTree(file);
        requireFields(json, FIELDS, "generation request");
        return new SnapshotGenerationRequest(time(json, "training_cutoff_time"), sources(json),
                Path.of(text(json, "destination_dir")));
    }

    public static PatchGenerationRequest readPatch(File file) throws IOException {
        JsonNode json = new ObjectMapper().readTree(file);
        requireFields(json, Set.of("base_training_cutoff_time", "training_cutoff_time", "sources", "destination_dir"),
                "patch generation request");
        return new PatchGenerationRequest(time(json, "base_training_cutoff_time"), time(json, "training_cutoff_time"),
                sources(json), Path.of(text(json, "destination_dir")));
    }

    private static Map<String, SourceData> sources(JsonNode json) {
        JsonNode sources = json.required("sources");
        if (!sources.isObject()) throw new IllegalArgumentException("sources must be an object");
        Map<String, SourceData> resolved = new HashMap<>();
        sources.properties().forEach(entry -> resolved.put(entry.getKey(), source(entry.getKey(), entry.getValue())));
        return resolved;
    }

    private static SourceData source(String name, JsonNode json) {
        String location = "source " + name;
        if (json.has("root") == json.has("table")) {
            throw new IllegalArgumentException(location + " must have exactly one of root or table");
        }
        SourceLocation source = json.has("table") ? new SourceLocation.Table(text(json, "table"))
                : new SourceLocation.File(Path.of(text(json, "root")));
        if (!json.has("partition_duration")) {
            requireFields(json, UNPARTITIONED_FIELDS, location);
            return new Unpartitioned(source);
        }
        requireFields(json, PARTITIONED_FIELDS, location);
        JsonNode partitions = json.required("partitions");
        if (!partitions.isArray()) throw new IllegalArgumentException(location + " partitions must be an array");
        List<Partition> parsed = new ArrayList<>();
        for (JsonNode partition : partitions) {
            if (source instanceof SourceLocation.File) {
                requireFields(partition, FILE_PARTITION_FIELDS, location + " file partition");
                parsed.add(new Partition(Path.of(text(partition, "path")), time(partition, "start")));
            } else {
                requireFields(partition, TABLE_PARTITION_FIELDS, location + " table partition");
                parsed.add(new Partition(time(partition, "start")));
            }
        }
        return new Partitioned(source, Duration.parse(text(json, "partition_duration")), parsed);
    }

    private static String text(JsonNode json, String field) {
        JsonNode value = json.required(field);
        if (!value.isTextual() || value.textValue().isBlank()) {
            throw new IllegalArgumentException(field + " must be a nonempty string");
        }
        return value.textValue();
    }

    private static Instant time(JsonNode json, String field) {
        return OffsetDateTime.parse(text(json, field)).toInstant();
    }

    private static void requireFields(JsonNode json, Set<String> allowed, String location) {
        if (!json.isObject()) throw new IllegalArgumentException(location + " must be an object");
        json.fieldNames().forEachRemaining(field -> {
            if (!allowed.contains(field)) throw new IllegalArgumentException("Unknown " + location + " field: " + field);
        });
    }
}
