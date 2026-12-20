package com.hotvect.api.data;

import com.hotvect.api.algodefinition.AlgorithmRuntimeId;

/**
 * Interface for requests that contain feature store responses for offline processing.
 * Extends the base Request interface and adds feature store container access.
 * 
 * Examples are always offline (they contain outcomes for training/evaluation), 
 * so all Example implementations should use requests that implement this interface.
 */
public interface OfflineRequest<SHARED> extends FeatureStoreRequest<SHARED> {
    /**
     * Returns the feature store responses available for this offline request.
     * @return container with feature store responses by view name
     */
    FeatureStoreResponseContainer featureStoreResponseContainer();

    /**
     * The recorded serving graph identity, including dependencies, or {@code null} when unavailable.
     * Historical feature states use their matching algorithm's parameter ID from this tree.
     */
    default AlgorithmRuntimeId recordedRuntimeId() {
        return null;
    }
}
