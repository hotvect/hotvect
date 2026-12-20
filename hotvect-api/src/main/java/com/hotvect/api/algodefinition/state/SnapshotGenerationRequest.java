package com.hotvect.api.algodefinition.state;

import com.hotvect.api.algodefinition.input.SourceData;
import java.nio.file.Path;
import java.time.Instant;
import java.util.Map;
import java.util.Objects;

/**
 * Complete snapshot payload generation only. Hotvect owns artifact metadata, packaging and publication.
 *
 * <p>{@code sources} holds each {@code source_data} entry, resolved once by Hotvect. {@code destinationDir} is an
 * existing, empty directory. The generator writes the complete payload into it, as however many files it needs;
 * Hotvect packages the whole directory.
 */
public record SnapshotGenerationRequest(
        Instant trainingCutoffTime,
        Map<String, SourceData> sources,
        Path destinationDir) {
    public SnapshotGenerationRequest {
        Objects.requireNonNull(trainingCutoffTime, "trainingCutoffTime");
        Objects.requireNonNull(destinationDir, "destinationDir");
        sources = Map.copyOf(sources);
    }
}
