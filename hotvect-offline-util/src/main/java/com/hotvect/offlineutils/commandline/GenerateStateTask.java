package com.hotvect.offlineutils.commandline;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.state.StateGeneratorFactory;

import java.io.File;
import java.util.List;
import java.util.Map;

public class GenerateStateTask extends GenerationTask {

    public GenerateStateTask(OfflineTaskContext offlineTaskContext) {
        super(offlineTaskContext);
    }

    @Override
    protected String generatorClassName() {
        return offlineTaskContext.algorithmDefinition().generateStateFactoryName();
    }

    @Override
    protected Map<String, Object> perform() throws Exception {
        String generatorClassName = generatorClassName();
        if (generatorClassName == null) {
            throw new IllegalArgumentException("Algorithm definition must have snapshot_generator_factory_classname for state generation");
        }

        Object factory = newFileFactory(generatorClassName, StateGeneratorFactory.class);
        return generate(factory, offlineTaskContext.algorithmDefinition(), offlineTaskContext.classLoader(),
                offlineTaskContext.options().sourceFiles, offlineTaskContext.options().destinationFile);
    }

    @SuppressWarnings("deprecation")
    static Map<String, Object> generate(
            Object factory,
            AlgorithmDefinition definition,
            ClassLoader classLoader,
            Map<String, List<File>> sourceFiles, File destination) {
        if (factory instanceof StateGeneratorFactory legacyFactory) {
            return legacyFactory.getGenerator(definition, classLoader)
                    .apply(sourceFiles, destination);
        }
        throw new IllegalArgumentException(factory.getClass().getName()
                + " must implement " + StateGeneratorFactory.class.getName() + " for generate-state");
    }

}
