package com.hotvect.api.algodefinition.state;

import com.hotvect.api.algodefinition.input.SourceData;
import java.nio.file.Path;
import java.time.Instant;
import java.util.Map;
import java.util.Objects;

/**
 * Patch payload generation only. For a source with lag L, a patch covers the half-open interval
 * [baseTrainingCutoffTime - L, trainingCutoffTime - L). A declared patch_window may extend its lower bound.
 * Hotvect owns artifact metadata, packaging, publication and patch ordering.
 * Sources and destination have the same meaning as in {@link SnapshotGenerationRequest}.
 */
public record PatchGenerationRequest(
        Instant baseTrainingCutoffTime,
        Instant trainingCutoffTime,
        Map<String, SourceData> sources,
        Path destinationDir) {
    public PatchGenerationRequest {
        Objects.requireNonNull(baseTrainingCutoffTime, "baseTrainingCutoffTime");
        Objects.requireNonNull(trainingCutoffTime, "trainingCutoffTime");
        Objects.requireNonNull(destinationDir, "destinationDir");
        if (!baseTrainingCutoffTime.isBefore(trainingCutoffTime)) {
            throw new IllegalArgumentException("baseTrainingCutoffTime must precede trainingCutoffTime");
        }
        sources = Map.copyOf(sources);
    }
}
