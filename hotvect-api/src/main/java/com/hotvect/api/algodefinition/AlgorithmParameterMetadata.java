package com.hotvect.api.algodefinition;

import java.time.Instant;
import java.util.Optional;

/**
 * Identity and provenance read from one algorithm namespace in a parameter package.
 *
 * @param algorithmId algorithm code identity expected to consume the parameters
 * @param parameterId immutable parameter identity
 * @param ranAt time when the producing pipeline run began
 * @param trainingCutoffTime logical date anchoring the data used by the run, when recorded
 */
public record AlgorithmParameterMetadata(
        AlgorithmId algorithmId,
        String parameterId,
        Instant ranAt,
        Optional<Instant> trainingCutoffTime
) {
    /** @deprecated Use {@link #trainingCutoffTime()}; retained for algorithms compiled against v11. */
    @Deprecated(since = "12.2.0")
    public Optional<Instant> lastTestTime() {
        return trainingCutoffTime;
    }

    @Deprecated(forRemoval = true)
    public AlgorithmId getAlgorithmId() {
        return this.algorithmId;
    }

    @Deprecated(forRemoval = true)
    public String getParameterId() {
        return this.parameterId;
    }

    @Deprecated(forRemoval = true)
    public Instant getRanAt() {
        return this.ranAt;
    }

    /**
     * Creates AlgorithmParameterMetadata for external dependencies that are not hotvect algorithms.
     * Uses current time as ranAt and empty trainingCutoffTime since external dependencies have no training.
     *
     * @param algorithmName the name of the external algorithm
     * @return AlgorithmParameterMetadata suitable for external dependencies
     */
    public static AlgorithmParameterMetadata externalAlgorithm(String algorithmName) {
        return new AlgorithmParameterMetadata(
                new AlgorithmId(algorithmName, "NA"),
                "NA",
                Instant.now(),
                Optional.empty()
        );
    }
}
