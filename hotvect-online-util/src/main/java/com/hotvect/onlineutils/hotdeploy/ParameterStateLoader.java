package com.hotvect.onlineutils.hotdeploy;

import com.google.common.reflect.TypeToken;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.AlgorithmInstance;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.api.algodefinition.state.ReplayableFeatureStateFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.algorithms.ReplayableFeatureState;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.onlineutils.hotdeploy.util.AlgorithmParameterSource;
import com.hotvect.onlineutils.util.Closeables;
import java.util.List;
import java.time.Duration;
import java.time.Instant;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.NavigableMap;
import java.util.Optional;
import java.util.Set;
import java.util.TreeMap;
import java.util.function.Supplier;

/** Constructs complete immutable states. Publication and request leases stay with the graph host. */
public final class ParameterStateLoader<V> {
    private final AlgorithmDefinition definition;
    private final ReplayableFeatureStateFactory<V> factory;
    private final TypeToken<ReplayableFeatureState<V>> contract;
    private final ClassLoader classLoader;
    private final Supplier<? extends AutoCloseable> resourceLease;
    private final ExecutionContext context;
    private final Optional<LocalStateStorage> storage;

    ParameterStateLoader(
            AlgorithmDefinition definition,
            ReplayableFeatureStateFactory<V> factory,
            TypeToken<ReplayableFeatureState<V>> contract,
            ClassLoader classLoader,
            Supplier<? extends AutoCloseable> resourceLease,
            ExecutionContext context,
            Optional<LocalStateStorage> storage) {
        this.definition = definition;
        this.factory = factory;
        this.contract = contract;
        this.classLoader = classLoader;
        this.resourceLease = resourceLease;
        this.context = context;
        this.storage = storage;
    }

    public LoadedState<V> load(List<ParameterStore.Artifact> chain) throws Exception {
        LoadedState<V> current = snapshot(chain.getFirst());
        try {
            for (ParameterStore.Artifact patch : chain.subList(1, chain.size())) {
                LoadedState<V> next = apply(current, patch);
                LoadedState<V> previous = current;
                current = next;
                previous.close();
            }
            return current;
        } catch (Exception | Error failure) {
            Closeables.closeAfterFailure(failure, current);
            throw failure;
        }
    }

    /**
     * Reconstructs one immutable, in-memory history before row processing begins. Exact duplicate
     * artifact IDs point at the same logical state; row lookup performs no reconstruction or I/O.
     */
    public LoadedHistory<V> loadHistory(
            List<ParameterStore.HistoryStep> timeline,
            Duration updateInterval,
            Duration assumedDelay, boolean useRecordedParameters) throws Exception {
        ArrayList<LoadedState<V>> states = new ArrayList<>();
        LinkedHashMap<String, V> byParameterId = new LinkedHashMap<>();
        NavigableMap<Instant, V> byLogicalTime = new TreeMap<>();
        Map<Instant, LoadedState<V>> bases = new TreeMap<>();
        try {
            for (ParameterStore.HistoryStep step : timeline) {
                ParameterStore.Artifact artifact = step.artifact();
                LoadedState<V> current = artifact.metadata().artifactType() == ParameterArtifactType.SNAPSHOT
                        ? snapshot(artifact)
                        : apply(bases.get(artifact.metadata().baseTrainingCutoffTime().orElseThrow()), artifact);
                states.add(current);
                V state = current.state();
                step.parameterIds().forEach(parameterId -> byParameterId.put(parameterId, state));
                byLogicalTime.put(artifact.trainingCutoffTime(), state);
                bases.put(artifact.trainingCutoffTime(), current);
            }
            ReplayableFeatureState<V> history = new FeatureStateHistory<>(definition.algorithmId(),
                    byParameterId, byLogicalTime, updateInterval, assumedDelay, useRecordedParameters);
            var instance = new AlgorithmInstance<>(definition,
                    timeline.getLast().artifact().metadata().parameter(), history, contract);
            return new LoadedHistory<>(instance, classLoader, states, byParameterId.keySet());
        } catch (Exception | Error failure) {
            closeStatesAfterFailure(states, failure);
            throw failure;
        }
    }

    public LoadedState<V> snapshot(ParameterStore.Artifact artifact) throws Exception {
        return construct(artifact, parameters -> factory.create(
                artifact.metadata().parameter(), context, storage, parameters, definition.algorithmParameter()));
    }

    /** Does not close or mutate previous. On failure it remains available to current readers. */
    public LoadedState<V> apply(
            LoadedState<V> previous, ParameterStore.Artifact patch) throws Exception {
        V previousState = previous.state();
        return construct(patch, parameters -> {
            V next = factory.createPatched(previousState, previous.metadata().parameter(), patch.metadata().parameter(),
                    context, storage, parameters, definition.algorithmParameter());
            if (next == previousState) {
                throw new IllegalArgumentException("ReplayableFeatureStateFactory must return an independently owned state version");
            }
            return next;
        });
    }

    private LoadedState<V> construct(
            ParameterStore.Artifact artifact, Construction<V> construction) throws Exception {
        AutoCloseable lease = resourceLease.get();
        PinnedFeatureState<V> state = null;
        try {
            try (var source = AlgorithmParameterSource.open(artifact.path().toFile())) {
                state = new PinnedFeatureState<>(construction.create(source.readParameters(definition.algorithmId())));
            }
            var instance = new AlgorithmInstance<>(definition, artifact.metadata().parameter(), state, contract);
            return new LoadedState<>(artifact.metadata(), instance, state.value(), classLoader, lease);
        } catch (Exception | Error failure) {
            Closeables.closeAfterFailure(failure, state, lease);
            throw failure;
        }
    }

    private interface Construction<S> {
        S create(Map<String, java.io.InputStream> parameters) throws Exception;
    }

    private static void closeStatesAfterFailure(List<? extends AutoCloseable> states, Throwable failure) {
        for (AutoCloseable state : states.reversed()) {
            Closeables.closeAfterFailure(failure, state);
        }
    }

    /** One state owner with independently retained graph leases. */
    public static final class LoadedState<V> implements AutoCloseable {
        private final ParameterArtifactMetadata metadata;
        private final V value;
        private final AlgorithmInstance<ReplayableFeatureState<V>> instance;
        private final ClassLoader classLoader;
        private final RetainedResource lifetime;

        private LoadedState(ParameterArtifactMetadata metadata,
                AlgorithmInstance<ReplayableFeatureState<V>> instance, V value, ClassLoader classLoader, AutoCloseable lease) {
            this.metadata = metadata;
            this.value = value;
            this.instance = instance;
            this.classLoader = classLoader;
            this.lifetime = new RetainedResource(() -> {
                try { instance.algorithm().close(); }
                catch (Exception | Error failure) {
                    Closeables.closeAfterFailure(failure, lease);
                    throw failure;
                }
                if (lease != null) lease.close();
            });
        }

        public ParameterArtifactMetadata metadata() { return metadata; }

        public V state() {
            lifetime.requireOpen();
            return value;
        }

        /** The graph can be used as a slot binding; it owns a lease, not the caller's state handle. */
        public AlgorithmGraph<ReplayableFeatureState<V>> graph() {
            RuntimeGraphBuilder builder = new RuntimeGraphBuilder();
            builder.addOwnedResource(lifetime.acquire());
            return new AlgorithmGraph<>(instance, AlgorithmRuntimeId.from(instance, Map.of()), classLoader, builder.build());
        }

        @Override
        public void close() throws Exception {
            lifetime.close();
        }
    }

    /** Owner for one preconstructed offline history and leases used by composed graphs. */
    public static final class LoadedHistory<V> implements AutoCloseable {
        private final AlgorithmInstance<ReplayableFeatureState<V>> instance;
        private final Set<String> parameterIds;
        private final ClassLoader classLoader;
        private final RetainedResource lifetime;

        private LoadedHistory(
                AlgorithmInstance<ReplayableFeatureState<V>> instance,
                ClassLoader classLoader,
                List<LoadedState<V>> states, Set<String> parameterIds) {
            this.instance = instance;
            this.parameterIds = Set.copyOf(parameterIds);
            this.classLoader = classLoader;
            List<LoadedState<V>> owned = List.copyOf(states);
            this.lifetime = new RetainedResource(() -> closeStates(owned));
        }

        public Set<String> parameterIds() {
            return parameterIds;
        }

        public AlgorithmGraph<ReplayableFeatureState<V>> graph() {
            RuntimeGraphBuilder builder = new RuntimeGraphBuilder();
            builder.addOwnedResource(lifetime.acquire());
            return new AlgorithmGraph<>(instance, AlgorithmRuntimeId.from(instance, Map.of()), classLoader, builder.build());
        }

        @Override
        public void close() throws Exception {
            lifetime.close();
        }

        private static void closeStates(List<? extends AutoCloseable> states) throws Exception {
            Exception failure = null;
            for (AutoCloseable state : states.reversed()) {
                try {
                    state.close();
                } catch (Exception error) {
                    if (failure == null) failure = error;
                    else failure.addSuppressed(error);
                }
            }
            if (failure != null) throw failure;
        }
    }
}
