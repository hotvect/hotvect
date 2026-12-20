package com.hotvect.core.transform.ranking;

import java.util.Map;

import com.hotvect.api.data.Request;
import com.hotvect.api.data.featurestore.FeatureStoreResponse;

public record SharedContext<SHARED>(
        SHARED shared,
        Map<String, FeatureStoreResponse> featureStoreResponses,
        Request<SHARED> request
) {
    /** Constructor used by released transformers, which did not expose the full request. */
    public SharedContext(SHARED shared, Map<String, FeatureStoreResponse> featureStoreResponses) {
        this(shared, featureStoreResponses, null);
    }
}
