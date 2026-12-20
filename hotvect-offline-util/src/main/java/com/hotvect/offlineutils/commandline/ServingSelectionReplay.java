package com.hotvect.offlineutils.commandline;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.core.JsonPointer;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.onlineutils.serving.AlgorithmSelection;
import com.hotvect.onlineutils.hotdeploy.util.ParameterIds;

import java.util.EnumMap;
import java.util.HashMap;
import java.util.stream.Collectors;
import java.time.Instant;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.atomic.LongAdder;

/** Routes historical requests to recorded compositions or an explicitly bound candidate root. */
final class ServingSelectionReplay<T> {
    static final String PROPERTY = "__serving_selection";
    private static final ObjectMapper MAPPER = new ObjectMapper();

    enum SkipReason { MISSING_SELECTION, UNPREPARED_SELECTION }

    record Prepared<T>(AlgorithmSelection selection, T value, Map<AlgorithmId, Set<String>> historicalParameterIds) { }

    record Match<T>(AlgorithmSelection selection, T value, String decoderInput,
                    AlgorithmSelection recordedSelection, boolean estimated) { }

    interface TimeSelection {
        AlgorithmSelection select(Instant at, AlgorithmSelection recorded, String assignmentKey);
    }

    private record HistoryVersions(Set<String> ids, Set<Instant> cutoffs) {
        boolean retains(String parameterId, boolean matchCutoff) {
            return ids.contains(parameterId) || matchCutoff && cutoffs.contains(ParameterIds.cutoff(parameterId));
        }
    }

    private static final class Indexed<T> {
        final Prepared<T> prepared;
        final Map<AlgorithmId, HistoryVersions> histories = new HashMap<>();
        final Map<AlgorithmId, AlgorithmRuntimeId> environment = new HashMap<>();

        Indexed(Prepared<T> prepared, Set<AlgorithmId> historicalAlgorithms,
                Map<Set<String>, HistoryVersions> versionIndexes) {
            this.prepared = prepared;
            prepared.historicalParameterIds().forEach((id, versions) -> histories.put(id,
                    versionIndexes.computeIfAbsent(versions, ids -> new HistoryVersions(ids,
                            ids.stream().map(ParameterIds::cutoff).collect(Collectors.toSet())))));
            for (var id : historicalAlgorithms) {
                var runtime = find(prepared.selection().runtimeId(), id);
                if (runtime != null) environment.put(id, runtime);
            }
        }
    }

    private record Resolution<T>(Indexed<T> candidate, boolean estimated) { }
    private record CandidateMatch<T>(AlgorithmSelection recorded, Indexed<T> timeSelected) { }

    private final String rootSlot;
    private final JsonPointer debugDataPointer;
    private final List<Indexed<T>> prepared;
    private final JsonPointer requestTimePointer;
    private final JsonPointer assignmentKeyPointer;
    private final TimeSelection timeSelection;
    private final boolean candidateRoot;
    private final LongAdder estimatedRecords = new LongAdder();
    private final Map<AlgorithmSelection, Optional<Resolution<T>>> resolved = new ConcurrentHashMap<>();
    private final Map<CandidateMatch<T>, Resolution<T>> candidateMatches = new ConcurrentHashMap<>();
    private final Map<AlgorithmSelection, LongAdder> selectedRecords = new ConcurrentHashMap<>();
    private final Map<AlgorithmSelection, LongAdder> predictionExamples = new ConcurrentHashMap<>();
    private final Map<SkipReason, LongAdder> skippedRecords = new EnumMap<>(SkipReason.class);
    private final LongAdder inputRecords = new LongAdder();
    private final LongAdder decoderFilteredRecords = new LongAdder();

    ServingSelectionReplay(String rootSlot, List<Prepared<T>> prepared, String debugDataJsonPointer,
            String requestTimeJsonPointer, String assignmentKeyJsonPointer, TimeSelection timeSelection,
            boolean candidateRoot, Set<AlgorithmId> historicalAlgorithms) {
        this.rootSlot = rootSlot;
        this.debugDataPointer = JsonPointer.compile(debugDataJsonPointer);
        var versionIndexes = new HashMap<Set<String>, HistoryVersions>();
        this.prepared = prepared.stream().map(candidate -> new Indexed<>(candidate, historicalAlgorithms, versionIndexes)).toList();
        this.requestTimePointer = requestTimeJsonPointer == null ? null : JsonPointer.compile(requestTimeJsonPointer);
        this.assignmentKeyPointer = assignmentKeyJsonPointer == null ? null : JsonPointer.compile(assignmentKeyJsonPointer);
        this.timeSelection = timeSelection;
        this.candidateRoot = candidateRoot;
        if (prepared.isEmpty()) {
            throw new IllegalArgumentException("Recorded-selection replay requires prepared compositions");
        }
        prepared.forEach(candidate -> {
            AlgorithmSelection selection = candidate.selection();
            if (!rootSlot.equals(selection.rootSlot())) {
                throw new IllegalArgumentException("Prepared selection has a different root slot");
            }
            selectedRecords.put(selection, new LongAdder());
            predictionExamples.put(selection, new LongAdder());
        });
        for (SkipReason reason : SkipReason.values()) {
            skippedRecords.put(reason, new LongAdder());
        }
    }

    Optional<Match<T>> select(String inputRecord) {
        inputRecords.increment();
        final JsonNode record;
        try {
            record = MAPPER.readTree(inputRecord);
        } catch (JsonProcessingException error) {
            throw new IllegalArgumentException("Slot evaluation input must be a JSON object", error);
        }
        if (record == null || !record.isObject()) {
            throw new IllegalArgumentException("Slot evaluation input must be a JSON object");
        }
        JsonNode debug = record.at(debugDataPointer);
        if (debug.isTextual()) {
            try {
                debug = MAPPER.readTree(debug.textValue());
                if (debug == null || debug.isMissingNode()) {
                    throw new IllegalArgumentException("Empty request debug JSON at " + debugDataPointer);
                }
            } catch (JsonProcessingException error) {
                throw new IllegalArgumentException("Malformed request debug JSON at " + debugDataPointer, error);
            }
        }
        AlgorithmSelection recorded = null;
        if (debug != null && !debug.isMissingNode() && !debug.isNull()) {
            if (!debug.isObject()) {
                throw new IllegalArgumentException("Request debug data must be a JSON object or a JSON-encoded object");
            }
            JsonNode property = debug.get(PROPERTY);
            if (property != null && !property.isNull()) {
                try {
                    recorded = MAPPER.treeToValue(property, AlgorithmSelection.class);
                } catch (JsonProcessingException | IllegalArgumentException error) {
                    throw new IllegalArgumentException("Malformed " + PROPERTY + ": " + property, error);
                }
                if (!rootSlot.equals(recorded.rootSlot())) {
                    throw new IllegalArgumentException(PROPERTY + " names a different root slot: " + recorded.rootSlot());
                }
            }
        }
        AlgorithmSelection executed = recorded;
        Resolution<T> selected = recorded == null || candidateRoot ? null : resolveCached(recorded);
        boolean estimated = selected != null && selected.estimated();
        if (selected == null && timeSelection != null) {
            JsonNode timestamp = record.at(requestTimePointer);
            if (!timestamp.isMissingNode() && !timestamp.isNull()) {
                Instant at = java.time.OffsetDateTime.parse(timestamp.textValue()).toInstant();
                JsonNode key = assignmentKeyPointer == null ? null : record.at(assignmentKeyPointer);
                executed = timeSelection.select(at, recorded, key == null || key.isNull() || key.isMissingNode()
                        ? null : key.asText());
                selected = executed == null ? null : resolveCached(executed);
                estimated = selected != null;
            }
        }
        if (selected == null) return skip(recorded == null ? SkipReason.MISSING_SELECTION : SkipReason.UNPREPARED_SELECTION);
        if (candidateRoot) {
            // Cache by recorded and prepared identity, never by customer assignment key or request time.
            var match = new CandidateMatch<>(recorded, selected.candidate());
            selected = candidateMatches.computeIfAbsent(match, this::resolveCandidate);
            executed = selected.candidate().prepared.selection();
            estimated = selected.estimated();
        }
        if (estimated) estimatedRecords.increment();
        selectedRecords.computeIfAbsent(executed, ignored -> new LongAdder()).increment();
        predictionExamples.computeIfAbsent(executed, ignored -> new LongAdder());
        String decoderInput = inputRecord;
        if (debugDataPointer.matches() && record.has(PROPERTY)) {
            ((ObjectNode) record).remove(PROPERTY);
            decoderInput = record.toString();
        }
        return Optional.of(new Match<>(executed, selected.candidate().prepared.value(), decoderInput, recorded, estimated));
    }

    private Resolution<T> resolveCached(AlgorithmSelection selection) {
        return resolved.computeIfAbsent(selection, key -> Optional.ofNullable(resolve(key))).orElse(null);
    }

    private Resolution<T> resolveCandidate(CandidateMatch<T> match) {
        Indexed<T> selected = match.timeSelected();
        if (retainsEnvironment(match.recorded(), selected)) return new Resolution<>(selected, false);
        // Deliberate root/private replacement is not estimation. Retain a stale pod's dependencies when prepared.
        for (var candidate : prepared) {
            if (candidate.prepared.selection().runtimeId().algorithm()
                    .equals(selected.prepared.selection().runtimeId().algorithm())
                    && retainsEnvironment(match.recorded(), candidate)) {
                return new Resolution<>(candidate, false);
            }
        }
        return new Resolution<>(selected, true);
    }

    private boolean retainsEnvironment(AlgorithmSelection recorded, Indexed<T> candidate) {
        for (var assignment : candidate.prepared.selection().assignments().entrySet()) {
            if (assignment.getKey().equals(rootSlot)) continue;
            if (recorded == null || !assignment.getValue().equals(recorded.assignments().get(assignment.getKey()))) {
                return false;
            }
        }
        for (var entry : candidate.environment.entrySet()) {
            AlgorithmId id = entry.getKey();
            AlgorithmRuntimeId logged = recorded == null ? null : find(recorded.runtimeId(), id);
            if (logged == null) return false;
            HistoryVersions history = candidate.histories.get(id);
            if (history == null) {
                if (!entry.getValue().algorithm().equals(logged.algorithm())) return false;
            } else if (!history.retains(logged.algorithm().parameterId(), true)) {
                return false;
            }
        }
        return true;
    }

    private static AlgorithmRuntimeId find(AlgorithmRuntimeId runtime, AlgorithmId id) {
        if (runtime.algorithm().algorithmId().equals(id)) return runtime;
        for (var dependency : runtime.dependencies().values()) {
            AlgorithmRuntimeId found = find(dependency, id);
            if (found != null) return found;
        }
        return null;
    }

    private Resolution<T> resolve(AlgorithmSelection selection) {
        var candidates = prepared.stream()
                .filter(candidate -> candidate.prepared.selection().assignments().equals(selection.assignments())
                        && matchesRuntime(selection.runtimeId(), candidate.prepared.selection().runtimeId(), candidate.prepared.historicalParameterIds()))
                .toList();
        for (var candidate : candidates) {
            if (retainsSelection(selection.runtimeId(), candidate.histories, false)) return new Resolution<>(candidate, false);
        }
        for (var candidate : candidates) {
            if (retainsSelection(selection.runtimeId(), candidate.histories, true)) return new Resolution<>(candidate, false);
        }
        // Pinned snapshots may start at different dates. Use all available history for time estimation,
        // so the order of EMS documents cannot discard older coverage.
        if (candidates.isEmpty()) return null;
        for (var candidate : candidates) {
            if (candidates.stream().allMatch(other -> coversHistory(selection.runtimeId(),
                    candidate.prepared.historicalParameterIds(), other.prepared.historicalParameterIds()))) return new Resolution<>(candidate, true);
        }
        throw new IllegalArgumentException("Prepared compositions have incompatible feature-state histories for "
                + selection.runtimeId() + "; prepare a common history covering the replay period");
    }

    private static boolean retainsSelection(AlgorithmRuntimeId runtime, Map<AlgorithmId, HistoryVersions> histories,
            boolean matchCutoff) {
        HistoryVersions history = histories.get(runtime.algorithm().algorithmId());
        return (history == null || history.retains(runtime.algorithm().parameterId(), matchCutoff))
                && runtime.dependencies().values().stream().allMatch(child -> retainsSelection(child, histories, matchCutoff));
    }

    private static boolean coversHistory(AlgorithmRuntimeId runtime, Map<AlgorithmId, Set<String>> candidate,
            Map<AlgorithmId, Set<String>> other) {
        AlgorithmId id = runtime.algorithm().hyperparameterizedAlgorithmId().algorithmId();
        Set<String> versions = other.get(id);
        return (versions == null || candidate.getOrDefault(id, Set.of()).containsAll(versions))
                && runtime.dependencies().values().stream().allMatch(child -> coversHistory(child, candidate, other));
    }

    private static boolean matchesRuntime(AlgorithmRuntimeId recorded, AlgorithmRuntimeId prepared,
            Map<AlgorithmId, Set<String>> histories) {
        if (!recorded.algorithm().hyperparameterizedAlgorithmId().equals(prepared.algorithm().hyperparameterizedAlgorithmId())
                || !recorded.dependencies().keySet().equals(prepared.dependencies().keySet())) {
            return false;
        }
        boolean historical = histories.containsKey(prepared.algorithm().hyperparameterizedAlgorithmId().algorithmId());
        if (!historical && !recorded.algorithm().equals(prepared.algorithm())) {
            return false;
        }
        return recorded.dependencies().entrySet().stream().allMatch(entry ->
                matchesRuntime(entry.getValue(), prepared.dependencies().get(entry.getKey()), histories));
    }

    void recordPredictions(AlgorithmSelection selection, int count) {
        if (count == 0) {
            decoderFilteredRecords.increment();
        }
        predictionExamples.get(selection).add(count);
    }

    private Optional<Match<T>> skip(SkipReason reason) {
        skippedRecords.get(reason).increment();
        return Optional.empty();
    }

    Map<String, Object> report() {
        Map<String, Long> reasons = new java.util.TreeMap<>();
        skippedRecords.forEach((reason, count) -> reasons.put(reason.name().toLowerCase(java.util.Locale.ROOT), count.sum()));
        long selectedCount = selectedRecords.values().stream().mapToLong(LongAdder::sum).sum();
        long skippedCount = reasons.values().stream().mapToLong(Long::longValue).sum();
        long exampleCount = predictionExamples.values().stream().mapToLong(LongAdder::sum).sum();
        return Map.of(
                "input_record_count", inputRecords.sum(),
                "selected_record_count", selectedCount,
                "estimated_selection_record_count", estimatedRecords.sum(),
                "skipped_record_count", skippedCount,
                "skip_reasons", reasons,
                "decoder_filtered_record_count", decoderFilteredRecords.sum(),
                "retained_example_count", exampleCount,
                "compositions", PredictTask.emsCompositionMetadata(predictionExamples));
    }
}
