package com.hotvect.api.data.ranking;

import com.hotvect.api.data.AvailableAction;
import com.hotvect.api.data.FeatureStoreRequest;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import java.time.Instant;
import java.util.Collection;
import java.util.List;
import java.util.Map;
import java.util.Objects;

/** An online ranking request with caller-fetched or upstream-produced feature inputs. */
public final class FeatureStoreRankingRequest<SHARED, ACTION> extends RankingRequest<SHARED, ACTION>
        implements FeatureStoreRequest<SHARED> {
    private final FeatureStoreResponseContainer features;

    public FeatureStoreRankingRequest(String requestId, Instant occurredAt, SHARED shared,
            List<AvailableAction<ACTION>> actions, FeatureStoreResponseContainer features,
            Map<String, Object> additionalProperties) {
        super(requestId, shared, (Collection<AvailableAction<ACTION>>) actions, additionalProperties, occurredAt);
        this.features = Objects.requireNonNull(features, "features");
    }

    @Override
    public FeatureStoreResponseContainer featureStoreResponseContainer() {
        return features;
    }

    @Override
    public boolean equals(Object other) {
        if (this == other) return true;
        return other instanceof FeatureStoreRankingRequest<?, ?> that && super.equals(other)
                && features.equals(that.features);
    }

    @Override
    public int hashCode() {
        return Objects.hash(super.hashCode(), features);
    }
}
