package com.hotvect.api.algodefinition.state;

import com.hotvect.api.algodefinition.AlgorithmDefinition;

/**
 * Legacy factory for {@link StateGenerator}.
 *
 * @deprecated implement {@link SnapshotGeneratorFactory}.
 */
@Deprecated
public interface StateGeneratorFactory {
    StateGenerator getGenerator(AlgorithmDefinition algorithmDefinition, ClassLoader classLoader);
}
