package com.hotvect.onlineutils.hotdeploy;

import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import java.time.Instant;
import java.util.Optional;
import java.util.Map;

/** A production instance and its logical transition, never an exact-instance base dependency. */
public record ParameterArtifactMetadata(
        AlgorithmParameterMetadata parameter,
        ParameterArtifactType artifactType,
        Optional<Instant> baseTrainingCutoffTime,
        Map<String, InputProvenance> inputProvenance) {
    public ParameterArtifactMetadata {
        if ((artifactType == ParameterArtifactType.PATCH) != baseTrainingCutoffTime.isPresent()
                || baseTrainingCutoffTime.isPresent()
                && !baseTrainingCutoffTime.orElseThrow().isBefore(parameter.trainingCutoffTime().orElseThrow())) {
            throw new IllegalArgumentException(
                    "A patch (and only a patch) requires base_training_cutoff_time < training_cutoff_time");
        }
    }

    public Instant trainingCutoffTime() { return parameter.trainingCutoffTime().orElseThrow(); }
}
