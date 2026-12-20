package com.hotvect.api.data;

/**
 * A request carrying feature inputs fetched by its caller. Online applications can fetch once per
 * request and share that immutable input across a composed graph without changing the input semantic.
 * The container may also supply a view produced by an upstream algorithm, such as retrieval counts.
 */
public interface FeatureStoreRequest<SHARED> extends Request<SHARED> {
    FeatureStoreResponseContainer featureStoreResponseContainer();
}
