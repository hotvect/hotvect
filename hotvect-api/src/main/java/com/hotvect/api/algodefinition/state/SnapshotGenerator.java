package com.hotvect.api.algodefinition.state;

import java.util.Map;

/** Writes one complete state snapshot payload for a logical target time. */
@FunctionalInterface
public interface SnapshotGenerator {
    /**
     * @param request logical target, selected sources and destination
     * @return optional generator-specific metadata. This may be {@code null} or immutable; Hotvect copies any
     *     supplied entries before adding its task metadata.
     */
    Map<String, Object> generate(SnapshotGenerationRequest request);
}
