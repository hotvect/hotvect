package com.hotvect.offlineutils.outcome;

import com.hotvect.api.algodefinition.outcome.*;
import com.hotvect.api.data.OfflineRequest;
import java.util.*;
import java.util.function.Consumer;
import java.util.stream.Stream;

/** Joins a bounded stream of decoded requests to the pairs selected by the evaluation. */
public final class OutcomeGeneration {
    private OutcomeGeneration() {}

    public record Requested(String dt, SortedSet<String> actionIds) {
        public Requested(String dt) { this(dt, new TreeSet<>()); }
    }

    public static void request(Map<String, Requested> requests, String dt, String exampleId, Collection<String> ids) {
        if (ids.isEmpty()) return;
        var target = requests.computeIfAbsent(exampleId, ignored -> new Requested(dt));
        if (!Objects.equals(target.dt(), dt)) throw new IllegalArgumentException("Conflicting dt for " + exampleId);
        target.actionIds().addAll(ids);
    }

    public static <R extends OfflineRequest, T> Map<String, Object> generate(
            OutcomeGenerator<R, T> generator, Map<String, Requested> requested, Stream<R> requests,
            Consumer<OutcomeRow<T>> write) throws Exception {
        Set<String> seen = java.util.concurrent.ConcurrentHashMap.newKeySet();
        var remaining = new HashMap<String, Set<String>>();
        requested.forEach((id, target) -> remaining.put(id, new HashSet<>(target.actionIds())));
        var items = requests.sequential().filter(r -> requested.containsKey(r.exampleId())).map(r -> {
            if (!seen.add(r.exampleId())) throw new IllegalArgumentException("Duplicate decoded example " + r.exampleId());
            return new OutcomeGenerationItem<>(r, List.copyOf(requested.get(r.exampleId()).actionIds()));
        });
        OutcomeSink<T> sink = (exampleId, actionId, outcome) -> {
            synchronized (remaining) {
                Set<String> ids = remaining.get(exampleId);
                if (!seen.contains(exampleId) || ids == null || !ids.contains(actionId)) {
                    throw new IllegalArgumentException("Unexpected or duplicate outcome for " + exampleId + ", " + actionId);
                }
                write.accept(new OutcomeRow<>(requested.get(exampleId).dt(), exampleId, actionId, outcome));
                ids.remove(actionId);
                if (ids.isEmpty()) remaining.remove(exampleId);
            }
        };
        Map<String, Object> metadata = generator.generate(items, sink);
        if (!remaining.isEmpty()) {
            var first = remaining.entrySet().iterator().next();
            throw new IllegalStateException("Missing outcomes for " + first.getKey() + ": " + first.getValue());
        }
        return metadata == null ? Map.of() : metadata;
    }
}
