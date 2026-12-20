package com.hotvect.utils;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.JsonNodeFactory;
import com.fasterxml.jackson.databind.node.ObjectNode;

import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Set;
import java.util.TreeSet;

import static com.google.common.base.Preconditions.checkArgument;

public final class AlgorithmDefinitionOverrideUtils {
    private static final Set<String> PROTECTED_FIELDS = Set.of("algorithm_name", "algorithm_version");
    private static final Set<String> ALGORITHM_DEFINITION_FIELDS = Set.of(
            "algorithm_name",
            "algorithm_version",
            "hyperparameter_version",
            "hotvect_version",
            "dependencies",
            "snapshot_generator_factory_classname",
            "patch_generator_factory_classname",
            "generator_runtime",
            "decoder_factory_classname",
            "transformer_factory_classname",
            "vectorizer_factory_classname",
            "reward_function_factory_classname",
            "encoder_factory_classname",
            "algorithm_factory_classname",
            "outcome_generator_factory_classname",
            "transformer_parameters",
            "vectorizer_parameters",
            "train_decoder_parameters",
            "test_decoder_parameters",
            "algorithm_parameters",
            "outcome_generator_parameters",
            "demo",
            "catboost_options",
            "train_data_spec",
            "test_data_spec",
            "prediction_spec",
            "performance_data_spec",
            "train_data_prefix",
            "test_data_prefix",
            "number_of_training_days",
            "training_lag_days",
            "preserve_training_data_partitions",
            "training_command",
            "training",
            "evaluation",
            "training_container",
            "git_describe",
            "source_data",
            "state_output_filename",
            "parameter_updates",
            "hotvect_execution_parameters",
            "sagemaker_training_job_definition");

    private AlgorithmDefinitionOverrideUtils() {
    }

    public static JsonNode applyOverride(JsonNode baseDefinition, JsonNode overrideNode) {
        return applyOverride(
                baseDefinition,
                overrideNode,
                AlgorithmDefinitionReader.DependencyResolution.ONLINE);
    }

    /**
     * Applies one override using the dependency rules for the selected execution mode.
     *
     * <p>Shared children retain their declared identity and cannot be patched by a parent,
     * including during offline execution.</p>
     */
    public static JsonNode applyOverride(
            JsonNode baseDefinition,
            JsonNode overrideNode,
            AlgorithmDefinitionReader.DependencyResolution dependencyResolution) {
        ObjectNode target = normalizeTraining(asObjectNode(baseDefinition, "Base algorithm definition"));
        ObjectNode patch = normalizeTraining(asObjectNode(overrideNode, "Algorithm definition override"));
        AlgorithmDefinitionReader.DependencyResolution resolvedDependencyResolution =
                java.util.Objects.requireNonNull(dependencyResolution, "dependencyResolution must not be null");
        validateOverrideFields(target, patch);
        ObjectNode merged = target.deepCopy();
        mergeAlgorithmDefinitionObject(merged, patch, true, resolvedDependencyResolution);
        return merged;
    }

    public static JsonNode mergeOverrideFragments(JsonNode baseFragment, JsonNode overrideNode) {
        return mergeOverrideFragments(
                baseFragment,
                overrideNode,
                AlgorithmDefinitionReader.DependencyResolution.ONLINE);
    }

    /** Merges two override fragments using the dependency rules for the selected execution mode. */
    public static JsonNode mergeOverrideFragments(
            JsonNode baseFragment,
            JsonNode overrideNode,
            AlgorithmDefinitionReader.DependencyResolution dependencyResolution) {
        ObjectNode target = normalizeTraining(asObjectNode(baseFragment, "Base algorithm definition override fragment"));
        ObjectNode patch = normalizeTraining(asObjectNode(overrideNode, "Algorithm definition override fragment"));
        AlgorithmDefinitionReader.DependencyResolution resolvedDependencyResolution =
                java.util.Objects.requireNonNull(dependencyResolution, "dependencyResolution must not be null");
        validateOverrideFragmentDependencyScopes(target, resolvedDependencyResolution);
        validateOverrideFragmentDependencyScopes(patch, resolvedDependencyResolution);
        return mergeOverrideObjects(target, patch, resolvedDependencyResolution);
    }

    private static ObjectNode mergeOverrideObjects(
            ObjectNode target,
            ObjectNode patch,
            AlgorithmDefinitionReader.DependencyResolution dependencyResolution) {
        validateOverrideFields(target, patch);
        ObjectNode merged = target.deepCopy();
        mergeAlgorithmDefinitionObject(merged, patch, false, dependencyResolution);
        return merged;
    }

    private static ObjectNode normalizeTraining(ObjectNode definition) {
        ObjectNode result = definition.deepCopy();
        if (result.has("training_command")) {
            JsonNode training = result.get("training");
            checkArgument(training == null || (training.isObject() && !training.has("command")),
                    "Declare training.command or training_command, not both");
            ObjectNode normalized = training == null ? result.putObject("training") : (ObjectNode) training;
            normalized.set("command", result.remove("training_command"));
            org.slf4j.LoggerFactory.getLogger(AlgorithmDefinitionOverrideUtils.class)
                    .warn("training_command is deprecated; use training.command");
        }
        JsonNode dependencies = result.get("dependencies");
        if (dependencies != null && dependencies.isObject()) {
            ObjectNode children = (ObjectNode) dependencies;
            children.fieldNames().forEachRemaining(name -> {
                if (children.get(name).isObject()) {
                    children.set(name, normalizeTraining((ObjectNode) children.get(name)));
                }
            });
        }
        return result;
    }

    private static ObjectNode asObjectNode(JsonNode node, String description) {
        checkArgument(node != null && node.isObject(), "%s must be a JSON object but was %s", description, node);
        return (ObjectNode) node;
    }

    private static void validateOverrideFields(ObjectNode target, ObjectNode patch) {
        if (patch.has("generator_factory_classname")) {
            throw new IllegalArgumentException("generator_factory_classname was renamed to "
                    + "snapshot_generator_factory_classname in Hotvect v12; update the algorithm definition override");
        }
        TreeSet<String> unknown = new TreeSet<>();
        patch.fieldNames().forEachRemaining(fieldName -> {
            if (!target.has(fieldName) && !ALGORITHM_DEFINITION_FIELDS.contains(fieldName)) {
                unknown.add(fieldName);
            }
        });
        if (!unknown.isEmpty()) {
            throw new IllegalArgumentException("Unknown algorithm definition override fields: " + unknown);
        }
    }

    private static void mergeAlgorithmDefinitionObject(
            ObjectNode target,
            ObjectNode patch,
            boolean validateDependenciesAgainstBase,
            AlgorithmDefinitionReader.DependencyResolution dependencyResolution) {
        for (var fields = patch.fields(); fields.hasNext(); ) {
            var field = fields.next();
            String fieldName = field.getKey();
            JsonNode patchValue = field.getValue();

            if (PROTECTED_FIELDS.contains(fieldName)) {
                throw new IllegalArgumentException(
                        "Algorithm definition override must not contain identity field: " + fieldName);
            }

            if ("dependencies".equals(fieldName)) {
                mergeDependencies(target, patchValue, validateDependenciesAgainstBase, dependencyResolution);
            } else if ("training".equals(fieldName) && validateDependenciesAgainstBase
                    && !target.has(fieldName) && patchValue.isObject()) {
                // A normalized command-deletion patch must not create a null command.
                ObjectNode training = JsonNodeFactory.instance.objectNode();
                mergeGenericObject(training, (ObjectNode) patchValue);
                if (!training.isEmpty()) {
                    target.set(fieldName, training);
                }
            } else {
                mergeGenericField(target, fieldName, patchValue);
            }
        }
    }

    private static void mergeGenericField(ObjectNode target, String fieldName, JsonNode patchValue) {
        if (patchValue == null || patchValue.isNull()) {
            target.remove(fieldName);
            return;
        }

        JsonNode existing = target.get(fieldName);
        if (existing != null && existing.isObject() && patchValue.isObject()) {
            mergeGenericObject((ObjectNode) existing, (ObjectNode) patchValue);
        } else {
            target.set(fieldName, patchValue.deepCopy());
        }
    }

    private static void mergeGenericObject(ObjectNode target, ObjectNode patch) {
        for (var fields = patch.fields(); fields.hasNext(); ) {
            var field = fields.next();
            String fieldName = field.getKey();
            JsonNode patchValue = field.getValue();
            if (patchValue == null || patchValue.isNull()) {
                target.remove(fieldName);
                continue;
            }

            JsonNode existing = target.get(fieldName);
            if (existing != null && existing.isObject() && patchValue.isObject()) {
                mergeGenericObject((ObjectNode) existing, (ObjectNode) patchValue);
            } else {
                target.set(fieldName, patchValue.deepCopy());
            }
        }
    }

    private static void mergeDependencies(
            ObjectNode target,
            JsonNode patchValue,
            boolean validateDependenciesAgainstBase,
            AlgorithmDefinitionReader.DependencyResolution dependencyResolution) {
        checkArgument(
                patchValue != null && patchValue.isObject(),
                "dependencies override must be a JSON object keyed by child algorithm name"
        );

        LinkedHashMap<String, DependencyEntry> mergedDependencies = validateDependenciesAgainstBase
                ? normalizeDeclaredDependencies(target.get("dependencies"))
                : normalizeOverrideFragmentDependencies(target.get("dependencies"), dependencyResolution);
        ObjectNode dependencyPatch = (ObjectNode) patchValue;

        for (var fields = dependencyPatch.fields(); fields.hasNext(); ) {
            var field = fields.next();
            String childName = requireDependencyOverrideKey(field.getKey(), dependencyResolution);
            JsonNode childPatch = field.getValue();
            checkArgument(
                    childPatch != null && childPatch.isObject(),
                    "Override for dependency %s must be a JSON object",
                    childName
            );
            checkArgument(
                    !childPatch.has("scope"),
                    "Override for dependency %s must not declare scope",
                    childName
            );
            if (validateDependenciesAgainstBase && !mergedDependencies.containsKey(childName)) {
                throw new IllegalArgumentException("Override references unknown dependency: " + childName);
            }

            DependencyEntry existing = mergedDependencies.get(childName);
            boolean scoped = existing != null && existing.declaration().has("scope");
            if (scoped && !childName.equals(field.getKey())) {
                throw new IllegalArgumentException("Scoped dependency overrides require an unversioned name: " + field.getKey());
            }
            if (scoped && !childPatch.isEmpty()) {
                throw new IllegalArgumentException(
                        "Override for scoped dependency " + childName + " must be empty");
            }
            ObjectNode baseChildOverride = existing == null
                    ? JsonNodeFactory.instance.objectNode()
                    : existing.declaration().deepCopy();
            String declarationKey = existing == null ? field.getKey() : existing.declarationKey();
            if (existing == null && dependencyResolution == AlgorithmDefinitionReader.DependencyResolution.OFFLINE) {
                declarationKey = childName;
            }
            ObjectNode mergedChildOverride = mergeOverrideObjects(
                    baseChildOverride,
                    (ObjectNode) childPatch,
                    dependencyResolution);
            mergedDependencies.put(childName, new DependencyEntry(declarationKey, mergedChildOverride));
        }

        ObjectNode normalized = JsonNodeFactory.instance.objectNode();
        for (var entry : mergedDependencies.entrySet()) {
            normalized.set(entry.getValue().declarationKey(), entry.getValue().declaration());
        }
        target.set("dependencies", normalized);
    }

    private static void validateOverrideFragmentDependencyScopes(
            ObjectNode fragment,
            AlgorithmDefinitionReader.DependencyResolution dependencyResolution) {
        JsonNode dependencies = fragment.get("dependencies");
        if (dependencies == null || dependencies.isNull() || !dependencies.isObject()) {
            return;
        }
        for (var fields = dependencies.fields(); fields.hasNext(); ) {
            var field = fields.next();
            JsonNode childOverride = field.getValue();
            if (childOverride == null || !childOverride.isObject()) {
                continue;
            }
            String childName = requireDependencyOverrideKey(field.getKey(), dependencyResolution);
            if (childOverride.has("scope")) {
                throw new IllegalArgumentException(
                        "Override for dependency " + childName + " must not declare scope");
            }
            validateOverrideFragmentDependencyScopes((ObjectNode) childOverride, dependencyResolution);
        }
    }

    private static LinkedHashMap<String, DependencyEntry> normalizeDeclaredDependencies(JsonNode baseDependencies) {
        LinkedHashMap<String, DependencyEntry> normalized = new LinkedHashMap<>();
        if (baseDependencies == null || baseDependencies.isNull()) {
            return normalized;
        }

        if (baseDependencies.isArray()) {
            for (JsonNode dependency : baseDependencies) {
                checkArgument(dependency.isTextual(), "Dependency entries must be strings but found %s", dependency);
                String childName = AlgorithmDefinitionReader.extractAlgorithmName(dependency.asText());
                normalized.put(childName, new DependencyEntry(
                        dependency.asText(),
                        JsonNodeFactory.instance.objectNode()));
            }
            return normalized;
        }

        checkArgument(baseDependencies.isObject(), "dependencies must be an array or object but found %s", baseDependencies);
        for (var fields = baseDependencies.fields(); fields.hasNext(); ) {
            var field = fields.next();
            String childName = AlgorithmDefinitionReader.extractAlgorithmName(field.getKey());
            JsonNode childOverride = field.getValue();
            checkArgument(
                    childOverride != null && childOverride.isObject(),
                    "Embedded dependency override for %s must be a JSON object",
                    childName
            );
            normalized.put(childName, new DependencyEntry(
                    field.getKey(),
                    ((ObjectNode) childOverride).deepCopy()));
        }
        return normalized;
    }

    private static LinkedHashMap<String, DependencyEntry> normalizeOverrideFragmentDependencies(
            JsonNode baseDependencies,
            AlgorithmDefinitionReader.DependencyResolution dependencyResolution) {
        LinkedHashMap<String, DependencyEntry> normalized = new LinkedHashMap<>();
        if (baseDependencies == null || baseDependencies.isNull()) {
            return normalized;
        }

        checkArgument(baseDependencies.isObject(), "dependencies override fragment must be a JSON object");
        for (var fields = baseDependencies.fields(); fields.hasNext(); ) {
            var field = fields.next();
            String childName = requireDependencyOverrideKey(field.getKey(), dependencyResolution);
            JsonNode childOverride = field.getValue();
            checkArgument(
                    childOverride != null && childOverride.isObject(),
                    "Embedded dependency override for %s must be a JSON object",
                    childName
            );
            String declarationKey = dependencyResolution == AlgorithmDefinitionReader.DependencyResolution.OFFLINE
                    ? childName
                    : field.getKey();
            normalized.put(childName, new DependencyEntry(
                    declarationKey,
                    ((ObjectNode) childOverride).deepCopy()));
        }
        return normalized;
    }

    private static String requireDependencyOverrideKey(
            String key,
            AlgorithmDefinitionReader.DependencyResolution dependencyResolution) {
        String childName = AlgorithmDefinitionReader.extractAlgorithmName(key);
        if (dependencyResolution == AlgorithmDefinitionReader.DependencyResolution.ONLINE) {
            checkArgument(
                    childName.equals(key),
                    "Dependency override key %s must be an unversioned dependency name",
                    key);
        }
        return childName;
    }

    private record DependencyEntry(String declarationKey, ObjectNode declaration) {
    }
}
