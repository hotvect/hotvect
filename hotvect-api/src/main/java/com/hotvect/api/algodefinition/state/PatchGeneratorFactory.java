package com.hotvect.api.algodefinition.state;

import com.hotvect.api.algodefinition.AlgorithmDefinition;

/** Creates the generator named by {@code patch_generator_factory_classname}. */
public interface PatchGeneratorFactory {
    PatchGenerator getGenerator(AlgorithmDefinition algorithmDefinition, ClassLoader classLoader);
}
