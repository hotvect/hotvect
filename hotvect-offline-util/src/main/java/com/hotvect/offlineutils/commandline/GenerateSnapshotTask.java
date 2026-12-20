package com.hotvect.offlineutils.commandline;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.state.SnapshotGenerationRequest;
import com.hotvect.api.algodefinition.state.SnapshotGeneratorFactory;
import com.hotvect.api.algodefinition.state.StateGeneratorFactory;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.nio.file.Files;
import java.util.Map;
import java.util.Objects;

public class GenerateSnapshotTask extends GenerationTask {
    public GenerateSnapshotTask(OfflineTaskContext context) {
        super(context);
    }

    @Override
    protected String generatorClassName() {
        return offlineTaskContext.algorithmDefinition().generateStateFactoryName();
    }

    @Override
    protected Map<String, Object> perform() throws Exception {
        SnapshotGenerationRequest request = Objects.requireNonNull(
                offlineTaskContext.options().generationRequest, "snapshot request");
        AlgorithmDefinition definition = offlineTaskContext.algorithmDefinition();
        String factoryName = generatorClassName();
        if (factoryName == null) {
            throw new IllegalArgumentException("Algorithm definition must have snapshot_generator_factory_classname for snapshot generation");
        }
        Object factory = newFileFactory(factoryName, SnapshotGeneratorFactory.class, StateGeneratorFactory.class);
        return generate(factory, definition, offlineTaskContext.classLoader(), request);
    }

    /** Run a supplied factory in the caller's JVM, including a factory bound to a job's session. */
    public static Map<String, Object> generate(Object factory, AlgorithmDefinition definition, ClassLoader loader,
                                        SnapshotGenerationRequest request) {
        if (factory instanceof SnapshotGeneratorFactory snapshotFactory) {
            rejectLegacySourceFields(definition);
            try {
                Files.createDirectories(request.destinationDir());
            } catch (IOException failure) {
                throw new UncheckedIOException("Cannot create snapshot destination directory "
                        + request.destinationDir(), failure);
            }
            return snapshotFactory.getGenerator(definition, loader).generate(request);
        }
        if (factory instanceof StateGeneratorFactory) {
            return GenerateStateTask.generate(factory, definition, loader,
                    mountedSourceFiles(request.sources(), "Legacy StateGenerator"),
                    request.destinationDir().toFile());
        }
        throw new IllegalArgumentException(factory.getClass().getName() + " must implement "
                + SnapshotGeneratorFactory.class.getName() + " or " + StateGeneratorFactory.class.getName());
    }
}
