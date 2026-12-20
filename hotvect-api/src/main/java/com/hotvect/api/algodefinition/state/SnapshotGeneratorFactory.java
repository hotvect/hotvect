package com.hotvect.api.algodefinition.state;

import com.hotvect.api.algodefinition.AlgorithmDefinition;

/** Creates the generator named by {@code snapshot_generator_factory_classname}. */
public interface SnapshotGeneratorFactory {
    SnapshotGenerator getGenerator(AlgorithmDefinition algorithmDefinition, ClassLoader classLoader);
}
