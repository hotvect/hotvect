package com.hotvect.onlineutils.hotdeploy;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.google.common.reflect.TypeToken;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.AlgorithmDependencies;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.common.CompositeAlgorithmFactory;
import com.hotvect.api.algodefinition.state.ReplayableFeatureStateFactory;
import com.hotvect.api.algodefinition.state.StateFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algorithms.Algorithm;
import com.hotvect.api.algorithms.ReplayableFeatureState;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.execution.InputSemantic;
import com.hotvect.utils.AlgorithmDefinitionReader;
import java.io.InputStream;
import java.net.URLClassLoader;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Map;
import java.util.Optional;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

class ReplayableFeatureStateContractTest {
    private static final ObjectMapper JSON = new ObjectMapper();
    @TempDir Path directory;

    @Test
    void privateSnapshotExposesItsDomainOperationsDirectly() throws Exception {
        try (var graph = privateGraph(definition("state", SnapshotFactory.class), null)) {
            assertEquals(7, ((Value) graph.root().algorithm().child()).value());
        }
    }

    @ParameterizedTest
    @ValueSource(strings = {"patch_generator_factory_classname", "patch_interval"})
    void rejectsPrivatePatchConfigurationBeforeConstructingState(String field) {
        ObjectNode child = definition("state", SnapshotFactory.class);
        if (field.equals("patch_interval")) child.putObject("parameter_updates").put(field, "PT15M");
        else child.put(field, "example.PatchGeneratorFactory");
        assertPrivateRejected(child, "requires complete snapshots");
    }

    @Test
    void rejectsReplayableFactoryInPrivateScopeEvenWithoutPatchConfiguration() {
        assertPrivateRejected(definition("state", ReplayFactory.class), "cannot use ReplayableFeatureState");
    }

    @Test
    void rejectsPrivateReplayableStateBehindAnOrdinarySnapshotFactory() {
        assertPrivateRejected(definition("state", IncompleteReplayFactory.class), "cannot use ReplayableFeatureState");
    }

    @Test
    void rejectsAPatchPackagedAsPrivateSnapshotParameters() throws Exception {
        Path parameters = directory.resolve("parameters");
        for (String name : new String[]{"root", "state"}) {
            Path namespace = parameters.resolve(name);
            Files.createDirectories(namespace);
            ObjectNode metadata = JSON.createObjectNode().put("algorithm_name", name).put("algorithm_version", "1")
                    .put("parameter_id", "training_cutoff_time_20001026T000000Z-test")
                    .put("ran_at", "2000-10-26T00:00:00Z").put("training_cutoff_time", "2000-10-26T00:00:00Z")
                    .put("artifact_type", name.equals("state") ? "patch" : "snapshot");
            Files.writeString(namespace.resolve("algorithm-parameters.json"), metadata.toString());
        }
        IllegalArgumentException error = assertThrows(IllegalArgumentException.class,
                () -> privateGraph(definition("state", SnapshotFactory.class), parameters));
        assertTrue(error.getMessage().contains("requires a snapshot"), error.getMessage());
    }

    @Test
    void combinedFactoryDeclaresTheExactReplayableValueContract() {
        assertEquals(new TypeToken<ReplayableFeatureState<Integer>>() {},
                AlgorithmContractResolver.resolve(ReplayFactory.class));
    }

    @Test
    void wrapperContractPreservesNestedDomainTypesFromAnInheritedFactory() {
        assertEquals(new TypeToken<ReplayableFeatureState<Map<String, Integer>>>() {},
                AlgorithmContractResolver.resolve(MapReplayFactory.class));
    }

    @Test
    void sharedPatchConfigurationRequiresTheCombinedFactory() throws Exception {
        ObjectNode child = definition("state", SnapshotFactory.class);
        child.putObject("parameter_updates").put("snapshot_interval", "P1D").put("patch_interval", "PT15M");
        try (var factory = factory(getClass().getClassLoader())) {
            IllegalArgumentException error = assertThrows(IllegalArgumentException.class,
                    () -> factory.validateStateContract(parse(child), false));
            assertTrue(error.getMessage().contains("require ReplayableFeatureStateFactory"), error.getMessage());
        }
    }

    @Test
    void replayableFactoryRequiresItsPatchCadence() throws Exception {
        try (var factory = factory(getClass().getClassLoader())) {
            IllegalArgumentException error = assertThrows(IllegalArgumentException.class,
                    () -> factory.validateStateContract(parse(definition("state", ReplayFactory.class)), false));
            assertTrue(error.getMessage().contains("requires parameter_updates.patch_interval"), error.getMessage());
        }
    }

    private void assertPrivateRejected(ObjectNode child, String message) {
        IllegalArgumentException error = assertThrows(IllegalArgumentException.class, () -> privateGraph(child, null));
        assertTrue(error.getMessage().contains(message), error.getMessage());
    }

    private AlgorithmGraph<Holder> privateGraph(ObjectNode child, Path parameters) throws Exception {
        Files.writeString(directory.resolve("state-algorithm-definition.json"), child.toString());
        ObjectNode root = definition("root", RootFactory.class);
        root.putObject("dependencies").putObject("state");
        try (var loader = new URLClassLoader(new java.net.URL[]{directory.toUri().toURL()}, getClass().getClassLoader());
             var factory = factory(loader)) {
            return factory.loadGraph(parse(root), parameters == null ? null : parameters.toFile(),
                    AlgorithmDependencies.empty(), ExecutionContext.batch(InputSemantic.OFFLINE));
        }
    }

    private AlgorithmInstanceFactory factory(ClassLoader loader) {
        return new AlgorithmInstanceFactory(loader, new AlgorithmInstanceFactory.Options(
                InputSemantic.OFFLINE, true, false, Optional.of(directory.resolve("state-storage"))));
    }

    private static ObjectNode definition(String name, Class<?> factory) {
        return JSON.createObjectNode().put("algorithm_name", name).put("algorithm_version", "1")
                .put("algorithm_factory_classname", factory.getName());
    }

    private static AlgorithmDefinition parse(ObjectNode raw) throws java.io.IOException {
        return new AlgorithmDefinitionReader(InputSemantic.OFFLINE).parse(raw.toString());
    }

    public record Value(int value) implements Algorithm {}
    public record Holder(Algorithm child) implements Algorithm {}

    public static final class RootFactory implements CompositeAlgorithmFactory<Holder> {
        public Holder create(ExecutionContext context, Optional<LocalStateStorage> storage,
                Optional<JsonNode> hyperparameters, Map<String, InputStream> parameters, AlgorithmDependencies dependencies) {
            return new Holder(dependencies.only("state"));
        }
    }

    public static final class SnapshotFactory implements StateFactory<Value> {
        public Value create(AlgorithmParameterMetadata metadata, ExecutionContext context,
                Optional<LocalStateStorage> storage, Map<String, InputStream> inputs, Optional<JsonNode> hyperparameters) {
            return new Value(7);
        }
    }

    public static final class ReplayFactory implements ReplayableFeatureStateFactory<Integer> {
        public Integer create(AlgorithmParameterMetadata metadata, ExecutionContext context,
                Optional<LocalStateStorage> storage, Map<String, InputStream> inputs, Optional<JsonNode> hyperparameters) {
            return 7;
        }
        public Integer createPatched(Integer previous, AlgorithmParameterMetadata previousMetadata,
                AlgorithmParameterMetadata target, ExecutionContext context, Optional<LocalStateStorage> storage,
                Map<String, InputStream> inputs, Optional<JsonNode> hyperparameters) {
            return 8;
        }
    }

    public static final class IncompleteReplayFactory implements StateFactory<ReplayableFeatureState<Integer>> {
        public ReplayableFeatureState<Integer> create(AlgorithmParameterMetadata metadata, ExecutionContext context,
                Optional<LocalStateStorage> storage, Map<String, InputStream> inputs, Optional<JsonNode> hyperparameters) {
            return request -> 7;
        }
    }

    public abstract static class GenericMapReplayFactory<V> implements ReplayableFeatureStateFactory<Map<String, V>> {}
    public abstract static class MapReplayFactory extends GenericMapReplayFactory<Integer> {}
}
