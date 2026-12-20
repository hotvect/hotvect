package com.hotvect.api.algodefinition.state;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.api.algodefinition.AlgorithmInstance;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.common.AlgorithmFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algorithms.Algorithm;
import com.hotvect.api.execution.ExecutionContext;
import java.io.InputStream;
import java.util.Map;
import java.util.Optional;

/**
 * Constructs a complete state from snapshot parameters. The definition's
 * {@code algorithm_factory_classname} names the implementing class. Private dependencies load
 * complete snapshots through this interface. Shared state with patches and historical replay
 * implements {@link ReplayableFeatureStateFactory} instead.
 *
 * @param <S> the state contract exposed to consumers
 */
public interface StateFactory<S extends Algorithm> extends AlgorithmFactory {
    /**
     * Creates a complete, independently owned state from a snapshot.
     *
     * <p>Hotvect supplies the snapshot's metadata and attaches that same metadata to the returned
     * state in an {@link AlgorithmInstance}. The factory decodes the payload; Hotvect owns publication
     * and calls {@link Algorithm#close()} when the state is no longer needed. A later snapshot may
     * replace this state, so this method is not a one-time initialization hook.</p>
     *
     * <p>Consume the input streams during this call. Hotvect closes them when the call finishes;
     * the returned state must not retain them. On failure, release resources acquired during this
     * call before propagating the error.</p>
     *
     * @param snapshotMetadata metadata attached to the result; {@code null} when loading without
     *                         a parameter package
     * @param context execution settings for the constructed state, such as workload mode; these
     *                may affect resource choices but do not change the snapshot's logical contents
     * @param storage allocator for private local state directories, when supplied by the host
     * @param snapshotInputs payload streams keyed by artifact-relative filename, not lookup key
     * @param hyperparameters the algorithm's effective hyperparameters
     * @return a complete state whose resources are owned independently of other state instances
     */
    S create(
            AlgorithmParameterMetadata snapshotMetadata,
            ExecutionContext context,
            Optional<LocalStateStorage> storage,
            Map<String, InputStream> snapshotInputs,
            Optional<JsonNode> hyperparameters);
}
