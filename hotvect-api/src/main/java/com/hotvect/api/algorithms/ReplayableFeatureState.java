package com.hotvect.api.algorithms;

import com.hotvect.api.data.Request;

/**
 * Hotvect-provided access to shared feature state, with historical selection for a request.
 * Factories implement {@link com.hotvect.api.algodefinition.state.ReplayableFeatureStateFactory}
 * and return plain values; Hotvect wraps them in this consumer-facing interface.
 * Private snapshot state exposes its domain operations directly instead of implementing this interface.
 *
 * <p>Select once per request and pass the returned value to feature calculations, including lazy
 * or parallel work. The value may be a domain view, a map, or any other read-only value; it need not
 * implement {@link Algorithm}. Selection does not copy the state or perform I/O.</p>
 *
 * <p>Online, the prepared graph supplies its current state. A prepared offline history selects by
 * logged parameter ID, then its exact training cutoff, then {@link Request#occurredAt()} with the
 * configured delay. Only time-based estimation requires a timestamp; missing coverage throws.</p>
 *
 * <p>The owning graph keeps the state and its returned values alive for the invocation. Callers
 * must not mutate or close a borrowed value, or retain it beyond that graph's lifetime.</p>
 *
 * @param <V> the read-only feature value or view exposed to consumers
 */
@FunctionalInterface
public interface ReplayableFeatureState<V> extends Algorithm {
    V forRequest(Request<?> request);
}
