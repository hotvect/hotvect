package com.hotvect.api.algodefinition.state;

import java.util.Map;

/** Writes one state patch payload covering a logical interval after its base. */
@FunctionalInterface
public interface PatchGenerator {
    /**
     * @param request logical base and target, selected sources and destination
     * @return optional generator-specific metadata. This may be {@code null} or immutable; Hotvect copies any
     *     supplied entries before adding its task metadata.
     */
    Map<String, Object> generate(PatchGenerationRequest request);
}
