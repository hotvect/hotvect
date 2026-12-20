package com.hotvect.api.data.topk;

import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.data.OfflineRequest;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;

import java.time.Instant;
import java.util.Objects;

/**
 * Offline version of TopKRequest that includes feature store responses.
 * Used in offline training/evaluation contexts where Examples are created from JSON data.
 */
public class OfflineTopKRequest<SHARED> extends TopKRequest<SHARED> implements OfflineRequest<SHARED> {
    private final FeatureStoreResponseContainer featureStoreResponseContainer;
    private final AlgorithmRuntimeId recordedRuntimeId;

    private OfflineTopKRequest(String exampleId, Instant occurredAt, SHARED shared, int k, 
                              FeatureStoreResponseContainer featureStoreResponseContainer) {
        this(exampleId, occurredAt, shared, k, featureStoreResponseContainer, null);
    }

    private OfflineTopKRequest(String exampleId, Instant occurredAt, SHARED shared, int k,
            FeatureStoreResponseContainer featureStoreResponseContainer, AlgorithmRuntimeId recordedRuntimeId) {
        super(exampleId, occurredAt, shared, k);
        this.featureStoreResponseContainer = Objects.requireNonNull(
                featureStoreResponseContainer,
                "featureStoreResponseContainer cannot be null"
        );
        this.recordedRuntimeId = recordedRuntimeId;
    }

    @Override
    public FeatureStoreResponseContainer featureStoreResponseContainer() {
        return featureStoreResponseContainer;
    }

    @Override
    public AlgorithmRuntimeId recordedRuntimeId() {
        return recordedRuntimeId;
    }

    @Override
    public boolean equals(Object o) {
        if (this == o) return true;
        if (o == null || getClass() != o.getClass()) return false;
        if (!super.equals(o)) return false;
        OfflineTopKRequest<?> that = (OfflineTopKRequest<?>) o;
        return Objects.equals(featureStoreResponseContainer, that.featureStoreResponseContainer)
                && Objects.equals(recordedRuntimeId, that.recordedRuntimeId);
    }

    @Override
    public int hashCode() {
        return Objects.hash(super.hashCode(), featureStoreResponseContainer, recordedRuntimeId);
    }

    public static <SHARED> OfflineTopKRequest<SHARED> newOfflineTopKRequest(
            String exampleId, Instant occurredAt, SHARED shared, int k) {
        return new OfflineTopKRequest<>(exampleId, occurredAt, shared, k, FeatureStoreResponseContainer.empty());
    }

    public static <SHARED> OfflineTopKRequest<SHARED> newOfflineTopKRequest(
            String exampleId, Instant occurredAt, SHARED shared, int k,
            FeatureStoreResponseContainer featureStoreResponseContainer) {
        return new OfflineTopKRequest<>(exampleId, occurredAt, shared, k, featureStoreResponseContainer);
    }

    public static <SHARED> OfflineTopKRequest<SHARED> newOfflineTopKRequest(
            String exampleId, Instant occurredAt, SHARED shared, int k,
            FeatureStoreResponseContainer featureStoreResponseContainer, AlgorithmRuntimeId recordedRuntimeId) {
        return new OfflineTopKRequest<>(exampleId, occurredAt, shared, k,
                featureStoreResponseContainer, recordedRuntimeId);
    }

    @Override
    public String toString() {
        return "OfflineTopKRequest{" +
                "exampleId='" + exampleId() + '\'' +
                ", occurredAt=" + occurredAt() +
                ", shared=" + shared() +
                ", k=" + k() +
                ", featureStoreResponseContainer=" + featureStoreResponseContainer +
                '}';
    }
}
