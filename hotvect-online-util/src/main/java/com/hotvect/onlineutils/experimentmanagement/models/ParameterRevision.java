package com.hotvect.onlineutils.experimentmanagement.models;

import com.fasterxml.jackson.annotation.JsonProperty;
import com.hotvect.onlineutils.experimentmanagement.generated.AlgorithmParameter;
import com.hotvect.onlineutils.experimentmanagement.generated.LatestAlgorithmParameter;
import java.time.Instant;
import java.util.Collection;
import java.util.Comparator;

/** Published artifact identity from EMS or a retained EMS export. */
public record ParameterRevision(
        @JsonProperty("algorithm_parameter_id") String parameterId,
        @JsonProperty("training_cutoff_time") Instant trainingCutoffTime,
        @JsonProperty("artifact_type") String artifactType,
        @JsonProperty("base_training_cutoff_time") Instant baseTrainingCutoffTime,
        @JsonProperty("absolute_s3_path") String uri) {
    public static ParameterRevision from(AlgorithmParameter parameter) {
        return new ParameterRevision(parameter.algorithmParameterId(), parameter.trainingCutoffTime(),
                parameter.artifactType(), parameter.baseTrainingCutoffTime(), parameter.absoluteS3Path());
    }

    public static ParameterRevision from(LatestAlgorithmParameter parameter) {
        return new ParameterRevision(parameter.algorithmParameterId(), parameter.trainingCutoffTime(),
                parameter.artifactType(), parameter.baseTrainingCutoffTime(), parameter.absoluteS3Path());
    }

    /** Returns the logical latest revision: the latest training cutoff, then the greatest parameter ID. */
    public static ParameterRevision latest(Collection<ParameterRevision> revisions) {
        return revisions.stream().max(Comparator.comparing(ParameterRevision::trainingCutoffTime)
                .thenComparing(ParameterRevision::parameterId)).orElseThrow();
    }
}
