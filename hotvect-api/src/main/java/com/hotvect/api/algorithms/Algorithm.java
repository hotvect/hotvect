package com.hotvect.api.algorithms;

/**
 * A callable algorithm whose owner controls its lifetime.
 *
 * <p>Synchronous operations must finish all work using the algorithm or its dependencies before
 * returning or throwing, including any child tasks they start. The owner must wait for those
 * operations to exit before closing the algorithm.</p>
 */
public interface Algorithm extends AutoCloseable {
    @Override
    default void close() throws Exception {
        // Nothing to do
    }
}
