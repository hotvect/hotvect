package com.hotvect.offlineutils.commandline;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.state.PatchGenerationRequest;
import com.hotvect.api.algodefinition.state.PatchGeneratorFactory;
import java.io.IOException;
import java.nio.file.Files;
import java.util.Map;

public class GeneratePatchTask extends GenerationTask {
    public GeneratePatchTask(OfflineTaskContext context) {
        super(context);
    }

    @Override
    protected String generatorClassName() {
        String factory = offlineTaskContext.algorithmDefinition().rawAlgorithmDefinition()
                .path("patch_generator_factory_classname").asText();
        if (factory.isBlank()) {
            throw new IllegalArgumentException(
                    "Algorithm definition must have patch_generator_factory_classname for patch generation");
        }
        return factory;
    }

    @Override
    protected Map<String, Object> perform() throws Exception {
        var request = java.util.Objects.requireNonNull(offlineTaskContext.options().patchGenerationRequest, "patch request");
        Object factory = newFileFactory(generatorClassName(), PatchGeneratorFactory.class);
        return generate(factory, offlineTaskContext.algorithmDefinition(), offlineTaskContext.classLoader(), request);
    }

    /** Run a supplied factory in the caller's JVM, including a factory bound to a job's session. */
    public static Map<String, Object> generate(Object factory, AlgorithmDefinition definition, ClassLoader loader,
                                               PatchGenerationRequest request) throws IOException {
        rejectLegacySourceFields(definition);
        if (!(factory instanceof PatchGeneratorFactory patchFactory)) {
            throw new IllegalArgumentException(factory.getClass().getName()
                    + " must implement " + PatchGeneratorFactory.class.getName() + " for generate-patch");
        }
        Files.createDirectories(request.destinationDir());
        return patchFactory.getGenerator(definition, loader).generate(request);
    }
}
