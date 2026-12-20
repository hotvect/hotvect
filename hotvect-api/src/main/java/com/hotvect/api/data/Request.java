package com.hotvect.api.data;

import java.time.Instant;

public interface Request<SHARED> {
    /**
     * Returns the ID of the example associated with this request.
     *
     * @return the example ID
     */
    String exampleId();

    /**
     * Returns the shared data associated with this request.
     *
     * @return the shared data
     */
    SHARED shared();

    /**
     * Original request time, when known; replay must not replace it with processing time.
     * Historical selection needs this only when estimating a version from time.
     *
     * @return the original request time, or {@code null} when unknown
     */
    default Instant occurredAt() {
        return null;
    }

    /**
     * @deprecated Use {@link #exampleId()} instead
     */
    @Deprecated(forRemoval = true)
    default String getExampleId() {
        return exampleId();
    }

    /**
     * @deprecated Use {@link #shared()} instead
     */
    @Deprecated(forRemoval = true)
    default SHARED getShared() {
        return shared();
    }
}
