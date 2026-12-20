package com.hotvect.onlineutils.serving;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmMetadata;
import java.nio.file.Path;
import java.util.Objects;

/** The current pipeline root, bound to dependencies selected by an offline source. */
public record OfflineRoot(AlgorithmDefinition definition, Path algorithmJar, Path parameters) {
    public OfflineRoot {
        Objects.requireNonNull(definition, "definition must not be null");
        algorithmJar = Objects.requireNonNull(algorithmJar, "algorithmJar must not be null").toAbsolutePath();
        if (parameters != null) {
            parameters = parameters.toAbsolutePath();
        }
    }

    AlgorithmMetadata metadata() {
        var id = definition.algorithmId();
        return new AlgorithmMetadata(id.algorithmName(), id.algorithmVersion(), null,
                algorithmJar.toUri().toString(), parameters == null ? null : parameters.toUri().toString());
    }
}
