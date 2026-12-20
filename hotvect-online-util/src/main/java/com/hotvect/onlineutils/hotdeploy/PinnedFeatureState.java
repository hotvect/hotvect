package com.hotvect.onlineutils.hotdeploy;

import com.hotvect.api.algorithms.ReplayableFeatureState;
import com.hotvect.api.data.Request;
import java.util.Objects;

/** Owns one immutable domain view and exposes it under the same contract as prepared history. */
record PinnedFeatureState<V>(V value) implements ReplayableFeatureState<V> {
    PinnedFeatureState {
        Objects.requireNonNull(value, "Feature state factory returned null");
    }

    @Override
    public V forRequest(Request<?> request) {
        return value;
    }

    @Override
    public void close() throws Exception {
        if (value instanceof AutoCloseable resource) {
            resource.close();
        }
    }
}
