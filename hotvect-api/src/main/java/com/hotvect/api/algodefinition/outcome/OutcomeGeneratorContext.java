package com.hotvect.api.algodefinition.outcome;

import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.execution.ExecutionContext;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;

/**
 * Jackson-free construction context supplied to {@link OutcomeGeneratorFactory#create(OutcomeGeneratorContext)}.
 */
public record OutcomeGeneratorContext(
        AlgorithmId algorithmId,
        Map<String, Object> parameters,
        ExecutionContext executionContext,
        Optional<LocalStateStorage> localStateStorage,
        AlgorithmDependencies dependencies,
        ClassLoader classLoader) {
    public OutcomeGeneratorContext {
        Objects.requireNonNull(algorithmId, "algorithmId must not be null");
        Objects.requireNonNull(parameters, "parameters must not be null");
        parameters = Collections.unmodifiableMap(new LinkedHashMap<>(parameters));
        Objects.requireNonNull(executionContext, "executionContext must not be null");
        Objects.requireNonNull(localStateStorage, "localStateStorage must not be null");
        Objects.requireNonNull(dependencies, "dependencies must not be null");
        Objects.requireNonNull(classLoader, "classLoader must not be null");
    }
}
