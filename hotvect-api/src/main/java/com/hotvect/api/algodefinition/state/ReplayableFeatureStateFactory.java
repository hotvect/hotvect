package com.hotvect.api.algodefinition.state;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.common.AlgorithmFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algorithms.ReplayableFeatureState;
import com.hotvect.api.execution.ExecutionContext;
import java.io.InputStream;
import java.util.Map;
import java.util.Optional;

/**
 * Constructs immutable domain views from snapshots and patches of shared feature state.
 * The definition's {@code algorithm_factory_classname} names this factory; private dependencies
 * use an ordinary {@link StateFactory} and complete snapshots instead.
 *
 * <p>Return the plain domain view {@code V}. Hotvect supplies the consumer-facing
 * {@link ReplayableFeatureState} wrapper, pinning one revision online and selecting from prepared
 * history during replay. The view need not implement any Hotvect interface. If it owns resources,
 * implement {@link AutoCloseable}; Hotvect closes it after its last graph or history owner releases it.</p>
 *
 * <p>Consume input streams during each construction call. Hotvect closes them when the call finishes;
 * the returned view must not retain them. On failure, release resources acquired during the call
 * before propagating the error.</p>
 *
 * @param <V> the read-only feature value or domain view exposed to consumers
 */
public interface ReplayableFeatureStateFactory<V> extends AlgorithmFactory {
    /**
     * Loads one complete, independently owned view from a snapshot.
     *
     * @param snapshotMetadata metadata attached to the result; {@code null} without a parameter package
     * @param context execution settings for the constructed view
     * @param storage allocator for local state directories, when supplied by the host
     * @param snapshotInputs payload streams keyed by artifact-relative filename
     * @param hyperparameters the algorithm's effective hyperparameters
     * @return a read-only view whose resources are owned independently of other revisions
     */
    V create(
            AlgorithmParameterMetadata snapshotMetadata,
            ExecutionContext context,
            Optional<LocalStateStorage> storage,
            Map<String, InputStream> snapshotInputs,
            Optional<JsonNode> hyperparameters);

    /**
     * Constructs a new view from the previous revision and one complete patch.
     *
     * <p>Leave {@code previous} and all its reachable values unchanged, including on failure.
     * Existing readers may still use that view. Decode and validate the patch payload, then return
     * a complete new view only after the entire patch succeeds. Do not close the previous view.</p>
     *
     * <p>The result must remain usable after the previous view is closed. Immutable heap values
     * may be shared, as with persistent collections. Shared closeable resources need independently
     * acquired leases; retaining the previous view itself does not transfer its ownership.
     * For example:</p>
     * <pre>{@code
     * var previousView = (LookupView) previous;
     * return new LookupView(previousView.lookup().plusAll(decodedChanges));
     * }</pre>
     *
     * <p>Hotvect resolves the patch chain before this call: {@code previousMetadata}'s cutoff is
     * the patch's base, and {@code targetMetadata} describes the resulting revision. For example,
     * a 10:00-to-11:00 patch receives the 10:00 view and metadata with target metadata at 11:00.
     * Hotvect attaches that target metadata to its wrapper and owns publication. The previous view
     * and this factory use the same algorithm artifact classloader.</p>
     *
     * @param previous the existing read-only domain view
     * @param previousMetadata metadata of the existing revision
     * @param targetMetadata the patch artifact's metadata, attached to the resulting revision
     * @param context execution settings; these do not change the patch's logical contents or cutoff
     * @param storage allocator for local state directories, when supplied by the host
     * @param patchInputs payload streams keyed by artifact-relative filename, not lookup key
     * @param hyperparameters the algorithm's effective hyperparameters
     * @return a complete new view with an independent lifetime; never {@code previous}
     */
    V createPatched(
            V previous,
            AlgorithmParameterMetadata previousMetadata,
            AlgorithmParameterMetadata targetMetadata,
            ExecutionContext context,
            Optional<LocalStateStorage> storage,
            Map<String, InputStream> patchInputs,
            Optional<JsonNode> hyperparameters);
}
