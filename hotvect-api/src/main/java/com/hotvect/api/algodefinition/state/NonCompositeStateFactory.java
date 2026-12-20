package com.hotvect.api.algodefinition.state;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algorithms.Algorithm;
import com.hotvect.api.execution.ExecutionContext;

import java.io.InputStream;
import java.util.Map;
import java.util.Optional;
import java.util.function.BiFunction;

/**
 * @deprecated Implement {@link StateFactory} to receive snapshot metadata without implementing
 *             the deprecated {@code apply} method. Existing factories retain their entry points.
 */
@Deprecated(forRemoval = true, since = "12.3.0")
public interface NonCompositeStateFactory<ALGO extends Algorithm> extends StateFactory<ALGO>, BiFunction<Map<String, InputStream>, Optional<JsonNode>, ALGO> {
    /** Routes metadata-aware loading to the existing factory implementation. */
    @Override
    default ALGO create(
            AlgorithmParameterMetadata snapshotMetadata,
            ExecutionContext context,
            Optional<LocalStateStorage> storage,
            Map<String, InputStream> snapshotInputs,
            Optional<JsonNode> hyperparameters) {
        return create(context, storage, snapshotInputs, hyperparameters);
    }

    /**
     * @deprecated Use create(...).
     */
    @Deprecated(forRemoval = true, since = "10.40.0")
    @Override
    ALGO apply(Map<String, InputStream> parameters, Optional<JsonNode> hyperparameter);

    default ALGO create(ExecutionContext executionContext, Map<String, InputStream> parameters, Optional<JsonNode> hyperparameter) {
        return apply(parameters, hyperparameter);
    }

    default ALGO create(
            ExecutionContext executionContext,
            Optional<LocalStateStorage> localStateStorage,
            Map<String, InputStream> parameters,
            Optional<JsonNode> hyperparameter) {
        return create(executionContext, parameters, hyperparameter);
    }
}
