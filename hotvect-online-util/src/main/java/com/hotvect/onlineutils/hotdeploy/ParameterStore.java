package com.hotvect.onlineutils.hotdeploy;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.onlineutils.experimentmanagement.models.ParameterRevision;
import com.hotvect.onlineutils.hotdeploy.util.AlgorithmParameterSource;
import java.io.IOException;
import java.net.URI;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.time.OffsetDateTime;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Optional;

/**
 * Local conventional parameter store for one algorithm name/version. Discovery reads metadata, not
 * timestamps encoded in filenames. Callers select logical time or an explicit production ID;
 * neither logical time nor ran_at is implicitly interpreted as online availability.
 */
public final class ParameterStore {
    public record Artifact(Path path, ParameterArtifactMetadata metadata) {
        public String parameterId() { return metadata.parameter().parameterId(); }
        public Instant trainingCutoffTime() { return metadata.trainingCutoffTime(); }
    }

    /** One canonical reconstruction step and every equivalent exact artifact identity for it. */
    public record HistoryStep(Artifact artifact, List<String> parameterIds) {}

    private static final ObjectMapper JSON = new ObjectMapper();
    private final Map<String, Artifact> byId;
    private final ParameterRevisionIndex revisions;

    public ParameterStore(List<Artifact> artifacts) {
        revisions = new ParameterRevisionIndex(artifacts.stream().map(artifact ->
                new ParameterRevision(artifact.parameterId(), artifact.trainingCutoffTime(),
                        artifact.metadata().artifactType() == ParameterArtifactType.SNAPSHOT ? "snapshot" : "patch",
                        artifact.metadata().baseTrainingCutoffTime().orElse(null), artifact.path().toUri().toString())).toList());
        byId = artifacts.stream().collect(java.util.stream.Collectors.toUnmodifiableMap(Artifact::parameterId, artifact -> artifact));
    }

    /** Discovers the store whose layout contains {@code archive}, i.e. {@code root/<name>/<version>/<id>/<archive>}. */
    public static ParameterStore discoverContaining(Path archive, AlgorithmDefinition definition) throws IOException {
        return discover(archive.toAbsolutePath().getParent().getParent().getParent().getParent(), definition);
    }

    public static ParameterStore discover(Path root, AlgorithmDefinition definition) throws IOException {
        Path directory = root.resolve(definition.algorithmId().algorithmName())
                .resolve(definition.algorithmId().algorithmVersion());
        List<Artifact> artifacts = new ArrayList<>();
        try (var productions = Files.list(directory)) {
            for (Path production : productions.filter(Files::isDirectory).sorted().toList()) {
                String id = production.getFileName().toString();
                for (ParameterArtifactType kind : ParameterArtifactType.values()) {
                    Path archive = production.resolve(id + kind.suffix());
                    if (Files.exists(archive)) artifacts.add(inspect(archive, definition));
                }
            }
        }
        return new ParameterStore(artifacts);
    }

    public static Artifact inspect(Path archive, AlgorithmDefinition definition) throws IOException {
        try (var source = AlgorithmParameterSource.open(archive.toFile());
             var input = source.readMetadata(definition.algorithmId())) {
            ParameterArtifactMetadata metadata = readMetadata(JSON.readTree(input));
            if (!metadata.parameter().algorithmId().equals(definition.algorithmId())) {
                throw new IllegalArgumentException("Parameter artifact has the wrong algorithm identity: " + archive);
            }
            return new Artifact(archive.toAbsolutePath(), metadata);
        }
    }

    /** Parses the new artifact contract strictly: intraday timestamps must include an offset. */
    public static ParameterArtifactMetadata readMetadata(JsonNode json) {
        String parameterId = text(json, "parameter_id");
        Instant cutoff = time(json, "training_cutoff_time");
        return new ParameterArtifactMetadata(
                new AlgorithmParameterMetadata(
                        new AlgorithmId(text(json, "algorithm_name"), text(json, "algorithm_version")),
                        parameterId, time(json, "ran_at"), Optional.of(cutoff)),
                ParameterArtifactType.parse(text(json, "artifact_type")),
                json.hasNonNull("base_training_cutoff_time") ? Optional.of(time(json, "base_training_cutoff_time")) : Optional.empty(),
                readProvenance(json.required("inputs"), json.get("static_inputs")));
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

    private static Map<String, InputProvenance> readProvenance(JsonNode inputs, JsonNode staticInputs) {
        if (!inputs.isObject()) throw new IllegalArgumentException("inputs must be an object");
        Map<String, InputProvenance> result = new LinkedHashMap<>();
        inputs.properties().forEach(entry -> {
            JsonNode partitions = entry.getValue().required("partitions");
            if (!partitions.isArray()) throw new IllegalArgumentException("partitions must be an array");
            var times = new ArrayList<Instant>();
            for (JsonNode partition : partitions) {
                times.add(time(partition, "label"));
            }
            addProvenance(result, entry.getKey(), text(entry.getValue(), "source_uri"), times);
        });
        if (staticInputs != null) {
            if (!staticInputs.isObject()) throw new IllegalArgumentException("static_inputs must be an object");
            staticInputs.fieldNames().forEachRemaining(name ->
                    addProvenance(result, name, text(staticInputs, name), List.of()));
        }
        return Map.copyOf(result);
    }

    private static void addProvenance(Map<String, InputProvenance> inputs, String name, String uri, List<Instant> labels) {
        if (name.isBlank()) throw new IllegalArgumentException("Input dependency name must not be blank");
        if (inputs.putIfAbsent(name, new InputProvenance(URI.create(uri), labels)) != null) {
            throw new IllegalArgumentException("Input occurs in both inputs and static_inputs: " + name);
        }
    }

    public Artifact artifact(String parameterId) {
        return byId.get(revisions.artifact(parameterId).parameterId());
    }

    /** Reconstruct exactly the selected production. */
    public List<Artifact> resolve(String parameterId) {
        return revisions.resolve(parameterId).stream().map(revision -> artifact(revision.parameterId())).toList();
    }

    public List<HistoryStep> historyFrom(String parameterId) {
        return revisions.historyFrom(parameterId).stream()
                .map(step -> new HistoryStep(artifact(step.artifact().parameterId()), step.parameterIds())).toList();
    }

    public List<Artifact> updates(Instant base, Instant target) {
        return revisions.updates(base, target).stream().map(revision -> artifact(revision.parameterId())).toList();
    }
}
