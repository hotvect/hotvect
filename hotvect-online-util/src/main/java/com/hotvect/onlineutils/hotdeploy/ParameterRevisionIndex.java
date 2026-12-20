package com.hotvect.onlineutils.hotdeploy;

import com.hotvect.onlineutils.experimentmanagement.models.ParameterRevision;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.util.ArrayList;
import java.util.Arrays;
import java.util.Comparator;
import java.util.HashMap;
import java.util.HashSet;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.NavigableMap;
import java.util.Optional;
import java.util.TreeMap;
import java.util.TreeSet;

/** Selects logical reconstruction paths from metadata before any archive bytes are needed. */
public final class ParameterRevisionIndex {
    public record HistoryStep(ParameterRevision artifact, List<String> parameterIds) {}

    private static final Comparator<ParameterRevision> PARAMETER_ID_ORDER = (left, right) -> Arrays.compareUnsigned(
            left.parameterId().getBytes(StandardCharsets.UTF_8), right.parameterId().getBytes(StandardCharsets.UTF_8));
    private final Map<String, ParameterRevision> byId;
    private final NavigableMap<Instant, ParameterRevision> snapshots;
    private final Map<Instant, List<ParameterRevision>> incomingPatches;

    public ParameterRevisionIndex(List<ParameterRevision> artifacts) {
        this.byId = new LinkedHashMap<>();
        this.snapshots = new TreeMap<>();
        Map<Instant, Map<Instant, ParameterRevision>> transitions = new HashMap<>();
        for (ParameterRevision artifact : artifacts) {
            if (byId.putIfAbsent(artifact.parameterId(), artifact) != null) {
                throw new IllegalArgumentException("Duplicate parameter_id: " + artifact.parameterId());
            }
            if (artifact.artifactType().equals("snapshot")) {
                snapshots.merge(artifact.trainingCutoffTime(), artifact, ParameterRevisionIndex::latest);
            } else {
                transitions.computeIfAbsent(artifact.trainingCutoffTime(), ignored -> new HashMap<>())
                        .merge(artifact.baseTrainingCutoffTime(), artifact, ParameterRevisionIndex::latest);
            }
        }
        this.incomingPatches = new HashMap<>();
        transitions.forEach((target, bases) -> incomingPatches.put(target, bases.values().stream()
                .sorted(Comparator.comparing((ParameterRevision artifact) -> artifact.baseTrainingCutoffTime())
                        .reversed())
                .toList()));
    }

    public ParameterRevision artifact(String parameterId) {
        ParameterRevision artifact = byId.get(parameterId);
        if (artifact == null) throw new IllegalArgumentException("Unknown parameter_id: " + parameterId);
        return artifact;
    }

    /** Reconstruct exactly the selected production; never advance to a later retained revision. */
    public List<ParameterRevision> resolve(String parameterId) {
        ParameterRevision target = artifact(parameterId);
        if (target.artifactType().equals("snapshot")) return List.of(target);
        Instant base = target.baseTrainingCutoffTime();
        for (ParameterRevision snapshot : snapshots.headMap(base, true).descendingMap().values()) {
            Optional<List<ParameterRevision>> patches = path(snapshot.trainingCutoffTime(), base);
            if (patches.isPresent()) {
                var result = new ArrayList<>(prepend(snapshot, patches.get()));
                result.add(target);
                return List.copyOf(result);
            }
        }
        throw new IllegalArgumentException("No snapshot and patch chain reaches " + parameterId);
    }

    /** Missing transitions from a running state, ending at the exact selected production. */
    public Optional<List<ParameterRevision>> updatesTo(Instant base, String parameterId) {
        ParameterRevision target = artifact(parameterId);
        if (target.artifactType().equals("snapshot")) return Optional.of(List.of(target));
        var bootstrap = snapshots.floorEntry(target.baseTrainingCutoffTime());
        if (bootstrap != null && bootstrap.getKey().isAfter(base)) {
            // Avoid older transitions that may have expired during a refresh outage.
            return Optional.of(resolve(parameterId));
        }
        return path(base, target.baseTrainingCutoffTime()).map(patches -> {
            var result = new ArrayList<>(patches);
            result.add(target);
            return List.copyOf(result);
        });
    }

    /**
     * Reachable history from an explicit lower-bound snapshot, including later snapshot rollovers.
     * Select one state per logical time, preferring snapshots at that time.
     * All production IDs at that time alias that state, including a patch and a
     * snapshot that reach the same time. Producers guarantee logical equivalence.
     */
    public List<HistoryStep> historyFrom(String parameterId) {
        ParameterRevision first = artifact(parameterId);
        if (!first.artifactType().equals("snapshot")) {
            throw new IllegalArgumentException("History must start with a snapshot: " + parameterId);
        }
        List<ParameterRevision> chain = new ArrayList<>();
        chain.add(first);
        var reachable = new HashSet<Instant>();
        reachable.add(first.trainingCutoffTime());
        var times = new TreeSet<>(snapshots.keySet());
        times.addAll(incomingPatches.keySet());
        for (Instant time : times.tailSet(first.trainingCutoffTime(), false)) {
            ParameterRevision choice = snapshots.get(time);
            if (choice == null) {
                choice = incomingPatches.getOrDefault(time, List.of()).stream()
                        .filter(patch -> reachable.contains(patch.baseTrainingCutoffTime()))
                        .findFirst().orElse(null);
            }
            if (choice != null) {
                chain.add(choice);
                reachable.add(time);
            }
        }
        Map<Instant, List<String>> identities = new HashMap<>();
        for (ParameterRevision artifact : byId.values()) {
            identities.computeIfAbsent(artifact.trainingCutoffTime(), ignored -> new ArrayList<>()).add(artifact.parameterId());
        }
        return chain.stream().map(canonical -> new HistoryStep(canonical,
                        identities.get(canonical.trainingCutoffTime()).stream().sorted().toList()))
                .toList();
    }

    /** Ordered changes between two exact logical states; absence never selects a newer snapshot. */
    public List<ParameterRevision> updates(Instant base, Instant target) {
        return path(base, target).orElseThrow(
                () -> new IllegalArgumentException("No patch chain from " + base + " to " + target));
    }

    /** Strictly increasing transitions form a DAG. Keep one edge per reachable time, not copied paths. */
    private Optional<List<ParameterRevision>> path(Instant base, Instant target) {
        var times = new TreeSet<>(incomingPatches.keySet());
        var reachable = new HashSet<Instant>();
        reachable.add(base);
        Map<Instant, ParameterRevision> selected = new HashMap<>();
        for (Instant time : times.headSet(target, true)) {
            if (!time.isAfter(base)) continue;
            ParameterRevision choice = incomingPatches.getOrDefault(time, List.of()).stream()
                    .filter(patch -> reachable.contains(patch.baseTrainingCutoffTime()))
                    .findFirst().orElse(null);
            if (choice != null) {
                selected.put(time, choice);
                reachable.add(time);
            }
        }
        if (!reachable.contains(target)) return Optional.empty();
        List<ParameterRevision> reverse = new ArrayList<>();
        Instant cursor = target;
        while (!base.equals(cursor)) {
            ParameterRevision artifact = selected.get(cursor);
            reverse.add(artifact);
            cursor = artifact.baseTrainingCutoffTime();
        }
        return Optional.of(List.copyOf(reverse.reversed()));
    }

    private static ParameterRevision latest(ParameterRevision left, ParameterRevision right) {
        return PARAMETER_ID_ORDER.compare(left, right) >= 0 ? left : right;
    }

    private static List<ParameterRevision> prepend(ParameterRevision snapshot, List<ParameterRevision> patches) {
        List<ParameterRevision> result = new ArrayList<>();
        result.add(snapshot);
        result.addAll(patches);
        return List.copyOf(result);
    }
}
