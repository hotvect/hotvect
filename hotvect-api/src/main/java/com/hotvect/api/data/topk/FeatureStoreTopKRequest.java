package com.hotvect.api.data.topk;

import com.hotvect.api.data.FeatureStoreRequest;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import java.time.Instant;
import java.util.Objects;

/** An online TopK request with caller-fetched feature inputs. */
public final class FeatureStoreTopKRequest<SHARED> extends TopKRequest<SHARED>
        implements FeatureStoreRequest<SHARED> {
    private final FeatureStoreResponseContainer features;

    public FeatureStoreTopKRequest(String requestId, Instant occurredAt, SHARED shared, int k,
            FeatureStoreResponseContainer features) {
        super(requestId, occurredAt, shared, k);
        this.features = Objects.requireNonNull(features, "features");
    }

    @Override
    public FeatureStoreResponseContainer featureStoreResponseContainer() {
        return features;
    }

    @Override
    public boolean equals(Object other) {
        if (this == other) return true;
        return other instanceof FeatureStoreTopKRequest<?> that && super.equals(other)
                && features.equals(that.features);
    }

    @Override
    public int hashCode() {
        return Objects.hash(super.hashCode(), features);
    }
}
