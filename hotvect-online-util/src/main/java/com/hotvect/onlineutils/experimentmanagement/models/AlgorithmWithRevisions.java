package com.hotvect.onlineutils.experimentmanagement.models;

import java.util.List;

/** One selected algorithm and its reconstruction inventory, including the selected parameter itself. */
public record AlgorithmWithRevisions(AlgorithmMetadata metadata, List<ParameterRevision> parameterRevisions) {
    public AlgorithmWithRevisions {
        parameterRevisions = List.copyOf(parameterRevisions);
    }
}
