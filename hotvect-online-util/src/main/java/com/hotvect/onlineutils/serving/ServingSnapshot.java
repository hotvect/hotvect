package com.hotvect.onlineutils.serving;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.AlgorithmInstance;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmMetadata;
import com.hotvect.onlineutils.experimentmanagement.models.Variant;
import com.hotvect.onlineutils.experimentmanagement.variantassignment.VariantAssigner;
import com.hotvect.onlineutils.util.Closeables;
import java.time.Duration;
import java.time.Instant;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Set;
import java.util.TreeMap;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.Function;

/** One immutable, completely prepared serving generation. */
final class ServingSnapshot implements AutoCloseable {
    private final Map<String, SlotState> slots;
    private final Map<String, Map<ServingCompositionKey, PreparedComposition>> roots;
    private final Map<String, ServingSlotAssignment> assignments;
    private final SnapshotResources resources;
    private final long generation;
    private final Instant activatedAt;
    private final Duration preparationDuration;

    ServingSnapshot(
            Map<String, SlotState> slots,
            Map<String, Map<ServingCompositionKey, PreparedComposition>> roots,
            Set<String> configuredRootSlots) {
        this.slots = immutableSlots(slots);
        this.roots = immutableRoots(roots);
        this.assignments = assignments(this.slots, configuredRootSlots);
        this.resources = new SnapshotResources(this.roots);
        this.generation = 0;
        this.activatedAt = null;
        this.preparationDuration = null;
    }

    private ServingSnapshot(
            ServingSnapshot prepared,
            long generation,
            Instant activatedAt,
            Duration preparationDuration) {
        Objects.requireNonNull(prepared, "prepared must not be null");
        this.slots = prepared.slots;
        this.roots = prepared.roots;
        this.assignments = prepared.assignments;
        this.resources = prepared.resources;
        this.generation = generation;
        this.activatedAt = activatedAt;
        this.preparationDuration = preparationDuration;
        if (generation < 0) {
            throw new IllegalArgumentException("generation must not be negative");
        }
        if (generation == 0 && (activatedAt != null || preparationDuration != null)) {
            throw new IllegalArgumentException("Unactivated snapshot must not have activation metadata");
        }
        if (generation > 0 && (activatedAt == null || preparationDuration == null)) {
            throw new IllegalArgumentException("Activated snapshot must have activation metadata");
        }
    }

    ServingSnapshot activate(long generation, Instant activatedAt, Duration preparationDuration) {
        return new ServingSnapshot(this, generation, activatedAt, preparationDuration);
    }

    @Override
    public void close() {
        resources.close();
    }

    long generation() {
        return generation;
    }

    Instant activatedAt() {
        return activatedAt;
    }

    Duration preparationDuration() {
        return preparationDuration;
    }

    Map<ServingCompositionKey, PreparedComposition> roots(String rootSlot) {
        Map<ServingCompositionKey, PreparedComposition> compositions =
                roots.get(rootSlot);
        if (compositions == null) {
            throw new IllegalStateException("Missing prepared root slot " + rootSlot);
        }
        return compositions;
    }

    Variant assign(String slotName, String assignmentKey) {
        return slotState(slotName).assign(assignmentKey);
    }

    Set<String> requiredSlots(String slotName, Variant variant) {
        return slotState(slotName).requiredSlots(variant);
    }

    Map<String, ServingSlotAssignment> assignments() {
        return assignments;
    }

    List<AlgorithmDefinition> rootDefinitions(String rootSlot) {
        return roots(rootSlot).values().stream()
                .map(PreparedComposition::rootGraph)
                .map(graph -> graph.instance().algorithmDefinition())
                .distinct()
                .sorted(java.util.Comparator.comparing(definition -> definition.algorithmId().value()))
                .toList();
    }

    List<AlgorithmInstance<?>> rootInstances(String rootSlot) {
        return roots(rootSlot).values().stream()
                .map(PreparedComposition::rootGraph)
                .map(AlgorithmRepository.CachedAlgorithmGraph::instance)
                .toList();
    }

    PreparedComposition select(String rootSlot, String assignmentKey) {
        return selectRootVariant(rootSlot, assign(rootSlot, assignmentKey), slot -> assign(slot, assignmentKey));
    }

    PreparedComposition selectForcedRootVariant(String rootSlot, String assignmentKey, String rootVariantId) {
        // EMS still represents variant IDs as integers; convert only at this lookup boundary.
        Variant variant = slotState(rootSlot).variants().get(Integer.valueOf(rootVariantId));
        if (variant == null) {
            throw new IllegalArgumentException(
                    "Forced variant ID " + rootVariantId + " is not active for root slot " + rootSlot);
        }
        return selectRootVariant(rootSlot, variant, slot -> assign(slot, assignmentKey));
    }

    PreparedComposition selectCandidate(String rootSlot, AlgorithmSelection recorded, String assignmentKey) {
        var root = slotState(rootSlot);
        return selectRootVariant(rootSlot, root.variants().get(root.defaultVariantId()), slotName -> {
            var state = slotState(slotName);
            var logged = recorded == null ? null : recorded.assignments().get(slotName);
            if (logged != null) {
                var retained = state.variants().get(Integer.valueOf(logged.variantId()));
                if (retained != null) return retained;
            }
            if (state.variants().size() == 1) return state.variants().get(state.defaultVariantId());
            return assignmentKey == null ? null : state.assign(assignmentKey);
        });
    }

    private PreparedComposition selectRootVariant(String rootSlot, Variant rootVariant,
            Function<String, Variant> selectVariant) {
        TreeMap<String, Variant> selected = new TreeMap<>();
        selected.put(rootSlot, rootVariant);
        LinkedHashSet<String> resolvingSlots = new LinkedHashSet<>();
        resolvingSlots.add(rootSlot);
        for (String dependencySlot : requiredSlots(rootSlot, rootVariant)) {
            if (!selectVariant(dependencySlot, selectVariant, selected, resolvingSlots)) return null;
        }
        ServingCompositionKey key = ServingCompositionKey.from(selected);
        PreparedComposition composition = roots(rootSlot).get(key);
        if (composition == null) {
            throw new IllegalStateException(
                    "No prepared graph for root slot " + rootSlot
                            + " and selected variants " + key.variantIds());
        }
        return composition;
    }

    private boolean selectVariant(
            String slotName,
            Function<String, Variant> selectVariant,
            Map<String, Variant> selected,
            LinkedHashSet<String> resolvingSlots) {
        if (resolvingSlots.contains(slotName)) {
            throw new IllegalArgumentException(
                    "Cyclic EMS slot dependency: " + String.join(" -> ", resolvingSlots) + " -> " + slotName);
        }
        if (selected.containsKey(slotName)) {
            return true;
        }
        resolvingSlots.add(slotName);
        try {
            Variant selectedVariant = selectVariant.apply(slotName);
            if (selectedVariant == null) return false;
            selected.put(slotName, selectedVariant);
            for (String dependencySlot : requiredSlots(slotName, selectedVariant)) {
                if (!selectVariant(dependencySlot, selectVariant, selected, resolvingSlots)) return false;
            }
            return true;
        } finally {
            resolvingSlots.remove(slotName);
        }
    }

    private static Map<String, ServingSlotAssignment> assignments(
            Map<String, SlotState> slots,
            Set<String> configuredRootSlots) {
        TreeMap<String, ServingSlotAssignment> assignments = new TreeMap<>();
        slots.forEach((slotName, state) -> assignments.put(
                slotName,
                new ServingSlotAssignment(
                        configuredRootSlots.contains(slotName),
                        String.valueOf(state.defaultVariantId()),
                        state.variants().keySet().stream()
                                .map(String::valueOf)
                                .collect(java.util.stream.Collectors.toSet()))));
        return Collections.unmodifiableMap(assignments);
    }

    private SlotState slotState(String slotName) {
        SlotState state = slots.get(slotName);
        if (state == null) {
            throw new IllegalStateException("Missing active EMS slot " + slotName);
        }
        return state;
    }

    static final class SlotState {
        private final VariantAssigner variantAssigner;
        private final Map<AlgorithmMetadata, Set<String>> requiredSlotsByAlgorithm;
        private final Set<String> mandatorySlots;

        /**
         * @param requiredSlotsByAlgorithm the slots each algorithm's graph binds
         * @param mandatorySlots slots that at least one algorithm declares required (not optional)
         */
        SlotState(
                VariantAssigner variantAssigner,
                Map<AlgorithmMetadata, Set<String>> requiredSlotsByAlgorithm,
                Set<String> mandatorySlots) {
            this.variantAssigner = Objects.requireNonNull(variantAssigner, "variantAssigner must not be null");
            this.requiredSlotsByAlgorithm = Map.copyOf(
                    Objects.requireNonNull(requiredSlotsByAlgorithm, "requiredSlotsByAlgorithm must not be null"));
            this.mandatorySlots = Set.copyOf(
                    Objects.requireNonNull(mandatorySlots, "mandatorySlots must not be null"));
        }

        /** Returns this state with optional slots that do not exist in EMS no longer bound. */
        SlotState withoutSlots(Set<String> absentSlots) {
            Map<AlgorithmMetadata, Set<String>> remaining = new LinkedHashMap<>();
            requiredSlotsByAlgorithm.forEach((metadata, slots) -> {
                Set<String> kept = new LinkedHashSet<>(slots);
                kept.removeAll(absentSlots);
                remaining.put(metadata, kept);
            });
            return new SlotState(variantAssigner, remaining, mandatorySlots);
        }

        boolean isMandatory(String slotName) {
            return mandatorySlots.contains(slotName);
        }

        int defaultVariantId() {
            return variantAssigner.defaultVariantId();
        }

        Map<Integer, Variant> variants() {
            return variantAssigner.variants();
        }

        Set<String> requiredSlots(Variant variant) {
            return requiredSlots(variant.algorithm());
        }

        Set<String> requiredSlots(AlgorithmMetadata metadata) {
            Set<String> slots = requiredSlotsByAlgorithm.get(metadata);
            if (slots == null) {
                throw new IllegalStateException("No inspected definition for " + metadata.algorithmId());
            }
            return slots;
        }

        Variant assign(String assignmentKey) {
            return variantAssigner.assign(assignmentKey);
        }
    }

    private static Map<String, SlotState> immutableSlots(Map<String, SlotState> slots) {
        return Collections.unmodifiableMap(
                new TreeMap<>(Objects.requireNonNull(slots, "slots must not be null")));
    }

    private static Map<String, Map<ServingCompositionKey, PreparedComposition>> immutableRoots(
            Map<String, Map<ServingCompositionKey, PreparedComposition>> roots) {
        TreeMap<String, Map<ServingCompositionKey, PreparedComposition>> copied = new TreeMap<>();
        Objects.requireNonNull(roots, "roots must not be null").forEach((rootSlot, compositions) ->
                copied.put(rootSlot, Map.copyOf(compositions)));
        return Collections.unmodifiableMap(copied);
    }

    private static final class SnapshotResources implements AutoCloseable {
        private final List<AlgorithmRepository.CachedAlgorithmGraph> rootGraphs;
        private final AtomicBoolean closed = new AtomicBoolean();

        private SnapshotResources(
                Map<String, Map<ServingCompositionKey, PreparedComposition>> roots) {
            LinkedHashSet<AlgorithmRepository.CachedAlgorithmGraph> graphs = new LinkedHashSet<>();
            roots.values().forEach(compositions -> compositions.values().forEach(
                    composition -> graphs.add(composition.rootGraph())));
            this.rootGraphs = List.copyOf(graphs);
        }

        @Override
        public void close() {
            if (!closed.compareAndSet(false, true)) {
                return;
            }
            Closeables.closeAll(
                    "Failed to close serving snapshot",
                    rootGraphs.toArray(AutoCloseable[]::new));
        }
    }
}

record PreparedComposition(
        AlgorithmRepository.CachedAlgorithmGraph rootGraph,
        Map<String, SlotAssignment> assignments) {
    PreparedComposition {
        rootGraph = Objects.requireNonNull(rootGraph, "rootGraph must not be null");
        assignments = Collections.unmodifiableMap(
                new TreeMap<>(Objects.requireNonNull(assignments, "assignments must not be null")));
    }
}

/** Exact EMS variant combination selecting one prepared root graph. */
record ServingCompositionKey(Map<String, Integer> variantIds) {
    static ServingCompositionKey from(Map<String, Variant> selectedVariants) {
        TreeMap<String, Integer> ids = new TreeMap<>();
        selectedVariants.forEach((slotName, variant) -> ids.put(slotName, variant.variantId()));
        return new ServingCompositionKey(ids);
    }

    ServingCompositionKey {
        variantIds = Collections.unmodifiableMap(
                new TreeMap<>(Objects.requireNonNull(variantIds, "variantIds must not be null")));
    }
}
