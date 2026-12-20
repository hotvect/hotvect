package com.hotvect.serve;

import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;

import java.io.File;
import java.util.Set;

final class RuntimeMetadataJson {
    private RuntimeMetadataJson() {
    }

    static void addRuntime(ObjectNode root, AlgorithmRuntime runtime) {
        AlgorithmDefinition definition = runtime.getAlgorithmDefinition();
        AlgorithmRuntimeId identity = runtime.identity();
        ParameterizedAlgorithmId algorithm = identity.algorithm();
        root.put("algorithm_runtime_id", identity.value());

        ObjectNode algorithmNode = root.putObject("algorithm");
        algorithmNode.put("name", algorithm.algorithmId().algorithmName());
        algorithmNode.put("version", algorithm.algorithmId().algorithmVersion());
        JsonFieldSupport.putStringOrNull(
                algorithmNode,
                "hyperparameter_version",
                algorithm.hyperparameterizedAlgorithmId().hyperparameterVersion());
        algorithmNode.put("algorithm_id", algorithm.algorithmId().value());
        algorithmNode.put("hyperparameter_id", algorithm.hyperparameterizedAlgorithmId().value());
        JsonFieldSupport.putStringOrNull(
                algorithmNode,
                "git_describe",
                JsonFieldSupport.textFieldOrNull(definition.rawAlgorithmDefinition(), "git_describe"));
        JsonFieldSupport.putStringOrNull(algorithmNode, "hotvect_version", runtime.getHotvectVersionFromMavenOrNull());

        File compositionPath = runtime.compositionPathOrNull();
        JsonFieldSupport.putStringOrNull(
                root, "composition_path", compositionPath == null ? null : compositionPath.getAbsolutePath());
        ObjectNode slotBindingsNode = root.putObject("slot_bindings");
        runtime.slotBindings().forEach(slotBindingsNode::put);
        addDependencies(root.putArray("dependencies"), identity, runtime.slotBindings().keySet());

        AlgorithmParameterMetadata parameters = runtime.getAlgorithmParameterMetadataOrNull();
        if (parameters == null) {
            root.putNull("parameters");
            return;
        }

        ObjectNode parametersNode = root.putObject("parameters");
        parametersNode.put("parameter_id", algorithm.parameterId());
        parametersNode.put("ran_at", parameters.ranAt().toString());
        if (parameters.trainingCutoffTime().isPresent()) {
            parametersNode.put("training_cutoff_time", parameters.trainingCutoffTime().get().toString());
        } else {
            parametersNode.putNull("training_cutoff_time");
        }
    }

    private static void addDependencies(ArrayNode out, AlgorithmRuntimeId node, Set<String> slotNames) {
        node.dependencies().forEach((name, child) -> {
            ObjectNode dependency = out.addObject();
            dependency.put("name", name);
            dependency.put("slot", slotNames.contains(name));
            dependency.put("algorithm_id", child.algorithm().algorithmId().value());
            dependency.put("parameter_id", child.algorithm().parameterId());
            addDependencies(dependency.putArray("dependencies"), child, slotNames);
        });
    }

    static void addRuntimes(ObjectNode root, Iterable<AlgorithmRuntime> runtimes) {
        var runtimesNode = root.putArray("runtimes");
        for (AlgorithmRuntime runtime : runtimes) {
            ObjectNode runtimeNode = runtimesNode.addObject();
            addRuntime(runtimeNode, runtime);
        }
    }
}
