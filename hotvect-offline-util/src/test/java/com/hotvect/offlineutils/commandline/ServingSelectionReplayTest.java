package com.hotvect.offlineutils.commandline;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.api.algodefinition.HyperparameterizedAlgorithmId;
import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;
import com.hotvect.onlineutils.serving.AlgorithmSelection;
import com.hotvect.onlineutils.serving.SlotAssignment;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

import java.util.List;
import java.util.Map;
import java.util.Set;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertSame;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

class ServingSelectionReplayTest {
    private static final ObjectMapper MAPPER = new ObjectMapper();
    private static final ParameterizedAlgorithmId ROOT = id("root", "root-parameter");
    private static final SlotAssignment ROOT_ASSIGNMENT = new SlotAssignment("1", ROOT);
    private static final SlotAssignment CHILD_A = new SlotAssignment("2", id("child", "a"));
    private static final SlotAssignment CHILD_B = new SlotAssignment("3", id("child", "b"));

    private static ParameterizedAlgorithmId id(String name, String parameter) {
        return new ParameterizedAlgorithmId(new HyperparameterizedAlgorithmId(new AlgorithmId(name, "1"), null), parameter);
    }

    private static AlgorithmSelection selection(SlotAssignment child) {
        return new AlgorithmSelection("root-slot", AlgorithmRuntimeId.leaf(ROOT),
                Map.of("root-slot", ROOT_ASSIGNMENT, "child-slot", child));
    }

    @Test
    void explicitCandidateIgnoresLoggedRootAndRetainsHistoricalDependencies() throws Exception {
        var child = id("shared-model", "old");
        var changed = id("shared-model", "new");
        var candidateId = id("candidate", "candidate-parameters");
        var assignments = Map.of("root-slot", new SlotAssignment("1", candidateId));
        var old = new AlgorithmSelection("root-slot", new AlgorithmRuntimeId(candidateId,
                Map.of("shared", AlgorithmRuntimeId.leaf(child))), assignments);
        var latest = new AlgorithmSelection("root-slot", new AlgorithmRuntimeId(candidateId,
                Map.of("shared", AlgorithmRuntimeId.leaf(changed))), assignments);
        var recorded = new AlgorithmSelection("root-slot", new AlgorithmRuntimeId(ROOT,
                Map.of("shared", AlgorithmRuntimeId.leaf(child))), Map.of("root-slot", ROOT_ASSIGNMENT));
        var router = new ServingSelectionReplay<>("root-slot", List.of(
                new ServingSelectionReplay.Prepared<>(old, "old-dependency", Map.of()),
                new ServingSelectionReplay.Prepared<>(latest, "latest-dependency", Map.of())), "", "/at", null,
                (at, logged, key) -> latest, true, Set.of(child.algorithmId()));
        var result = router.select(MAPPER.writeValueAsString(Map.of(
                "at", "2000-10-29T10:00:00Z", "__serving_selection", recorded))).orElseThrow();
        assertEquals(candidateId, result.selection().runtimeId().algorithm());
        assertEquals("old-dependency", result.value());
        assertEquals(recorded, result.recordedSelection());
        org.junit.jupiter.api.Assertions.assertFalse(result.estimated());
        assertTrue(router.select("{\"at\":\"2000-10-29T10:00:00Z\"}").orElseThrow().estimated());
        assertTrue(router.select("{}").isEmpty());
    }

    @Test
    void deliberateRootAndPrivateDependencyReplacementIsNotAnEstimate() throws Exception {
        var candidateId = id("candidate", "candidate-parameters");
        var candidate = new AlgorithmSelection("root-slot", new AlgorithmRuntimeId(candidateId,
                Map.of("private", AlgorithmRuntimeId.leaf(id("private", "experimental")))),
                Map.of("root-slot", new SlotAssignment("1", candidateId)));
        var router = new ServingSelectionReplay<>("root-slot", List.of(
                new ServingSelectionReplay.Prepared<>(candidate, "candidate", Map.of())), "", "/at", null,
                (at, logged, key) -> candidate, true, Set.of());
        var result = router.select("{\"at\":\"2000-10-29T10:00:00Z\"}").orElseThrow();
        assertEquals("candidate", result.value());
        org.junit.jupiter.api.Assertions.assertFalse(result.estimated());
    }

    private static String input(Object property) {
        try {
            return MAPPER.writeValueAsString(Map.of(ServingSelectionReplay.PROPERTY, property));
        } catch (JsonProcessingException error) {
            throw new AssertionError(error);
        }
    }

    private static ServingSelectionReplay<String> replay(Map<AlgorithmSelection, String> candidates) {
        return new ServingSelectionReplay<>("root-slot", candidates.entrySet().stream()
                .map(entry -> new ServingSelectionReplay.Prepared<>(entry.getKey(), entry.getValue(),
                        Map.<AlgorithmId, Set<String>>of())).toList(), "", null, null, null, false, Set.of());
    }

    @Test
    void matchesTheExactRecordedCompositionAndReportsPredictionCounts() throws JsonProcessingException {
        var replay = replay(Map.of(selection(CHILD_A), "a", selection(CHILD_B), "b"));
        var selected = replay.select(MAPPER.writeValueAsString(Map.of(
                ServingSelectionReplay.PROPERTY, selection(CHILD_B), "example_id", "example-1"))).orElseThrow();
        assertEquals("b", selected.value());
        assertEquals(MAPPER.readTree("{\"example_id\":\"example-1\"}"), MAPPER.readTree(selected.decoderInput()));
        replay.recordPredictions(selected.selection(), 2);
        var report = replay.report();
        assertEquals(1L, report.get("input_record_count"));
        assertEquals(1L, report.get("selected_record_count"));
        assertEquals(2L, report.get("retained_example_count"));
        var compositions = (List<?>) report.get("compositions");
        assertEquals(2, compositions.size());
    }

    @Test
    void missingAndUnpreparedSelectionsAreCountedAsSkipped() {
        var replay = replay(Map.of(selection(CHILD_A), "a"));
        assertTrue(replay.select("{}").isEmpty());
        assertTrue(replay.select(input(new AlgorithmSelection("root-slot", AlgorithmRuntimeId.leaf(ROOT),
                Map.of("root-slot", ROOT_ASSIGNMENT)))).isEmpty());
        assertTrue(replay.select(input(selection(CHILD_B))).isEmpty());
        var reasons = (Map<?, ?>) replay.report().get("skip_reasons");
        assertEquals(1L, reasons.get("missing_selection"));
        assertEquals(2L, reasons.get("unprepared_selection"));
        assertEquals(3L, replay.report().get("input_record_count"));
        assertEquals(0L, replay.report().get("retained_example_count"));
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void readsConfiguredDebugPayloadAndPreservesOriginalDecoderInput(boolean encoded) throws JsonProcessingException {
        var selection = selection(CHILD_A);
        var replay = new ServingSelectionReplay<>("root-slot", List.of(
                new ServingSelectionReplay.Prepared<>(selection, "a", Map.<AlgorithmId, Set<String>>of())),
                "/metadata/0/debug~1data~0", null, null, null, false, Set.of());
        var debug = Map.of(ServingSelectionReplay.PROPERTY, selection, "other_debug", List.of(1, 2));
        String record = MAPPER.writeValueAsString(Map.of(
                "metadata", List.of(Map.of("debug/data~", encoded ? MAPPER.writeValueAsString(debug) : debug)),
                "reward", 1));
        var match = replay.select(record).orElseThrow();
        assertEquals(selection, match.selection());
        assertEquals(record, match.decoderInput());
        assertTrue(replay.select("{}").isEmpty());
        assertTrue(replay.select("{\"metadata\":[{\"debug/data~\":null}]}").isEmpty());
        assertEquals(2L, ((Map<?, ?>) replay.report().get("skip_reasons")).get("missing_selection"));
    }

    @ParameterizedTest
    @ValueSource(strings = {"\"not JSON\"", "\"\"", "\"[]\"", "[]", "42"})
    void malformedDebugPayloadFails(String debug) {
        var replay = new ServingSelectionReplay<>("root-slot", List.of(
                new ServingSelectionReplay.Prepared<>(selection(CHILD_A), "a", Map.<AlgorithmId, Set<String>>of())),
                "/debug", null, null, null, false, Set.of());
        assertThrows(IllegalArgumentException.class, () -> replay.select("{\"debug\":" + debug + "}"));
    }

    @Test
    void malformedAndWrongRootSelectionsFailFast() {
        var replay = replay(Map.of(selection(CHILD_A), "a"));
        assertThrows(IllegalArgumentException.class, () -> replay.select(input("bad metadata")));
        assertThrows(IllegalArgumentException.class,
                () -> replay.select(input(Map.of("rootSlot", "root-slot", "assignments", Map.of()))));
        assertThrows(IllegalArgumentException.class, () -> replay.select(input(new AlgorithmSelection(
                "other", AlgorithmRuntimeId.leaf(ROOT), Map.of("other", ROOT_ASSIGNMENT)))));
    }

    @Test
    void runtimeIdentityMustMatchEvenWhenSlotAssignmentsDo() {
        var replay = replay(Map.of(selection(CHILD_A), "a"));
        var staleShared = new AlgorithmSelection("root-slot", AlgorithmRuntimeId.leaf(id("root", "older-shared")),
                selection(CHILD_A).assignments());
        assertTrue(replay.select(input(staleShared)).isEmpty());
        assertEquals(1L, ((Map<?, ?>) replay.report().get("skip_reasons")).get("unprepared_selection"));
    }

    @Test
    void selectedRecordsCanBeDecoderFilteredAndCountsRemainConcurrent() {
        var replay = replay(Map.of(selection(CHILD_A), "a"));
        var selected = replay.select(input(selection(CHILD_A))).orElseThrow();
        replay.recordPredictions(selected.selection(), 0);
        java.util.stream.IntStream.range(0, 1000).parallel().forEach(i -> {
            var match = replay.select(input(selection(CHILD_A))).orElseThrow();
            replay.recordPredictions(match.selection(), 1);
        });
        assertEquals(1001L, replay.report().get("selected_record_count"));
        assertEquals(1000L, replay.report().get("retained_example_count"));
        assertEquals(1L, replay.report().get("decoder_filtered_record_count"));
    }

    private static AlgorithmSelection withState(String parameterId) {
        return new AlgorithmSelection("root-slot",
                new AlgorithmRuntimeId(ROOT, Map.of("state", AlgorithmRuntimeId.leaf(id("state", parameterId)))),
                Map.of("root-slot", ROOT_ASSIGNMENT));
    }

    @Test
    void matchesRetainedStateVersionsAcrossSnapshotsWithoutRelaxingModelOrSlotIdentity() {
        String snapshot = "training_cutoff_time_20000922T000000Z-snapshot";
        String patch = "training_cutoff_time_20000922T001500Z-patch";
        String latest = "training_cutoff_time_20000922T003000Z-latest";
        String unretained = "training_cutoff_time_20000921T234500Z-unretained";
        var state = new AlgorithmId("state", "1");
        var prepared = withState(latest);
        var replay = new ServingSelectionReplay<>("root-slot", List.of(
                new ServingSelectionReplay.Prepared<>(prepared, "recent", Map.of(state, Set.of(latest))),
                new ServingSelectionReplay.Prepared<>(prepared, "history", Map.of(state, Set.of(snapshot, patch, latest)))), "", null, null, null, false, Set.of());
        for (String parameterId : List.of(snapshot, patch)) {
            var selection = withState(parameterId);
            var match = replay.select(input(selection)).orElseThrow();
            assertEquals("history", match.value());
            assertEquals(selection, match.selection());
            assertEquals(selection, match.recordedSelection());
            replay.recordPredictions(selection, 1);
        }
        assertEquals("history", replay.select(input(withState(unretained))).orElseThrow().value());
        assertTrue(replay.select(input(new AlgorithmSelection("root-slot",
                new AlgorithmRuntimeId(id("root", "other-model"), withState(snapshot).runtimeId().dependencies()),
                prepared.assignments()))).isEmpty());
        assertTrue(replay.select(input(new AlgorithmSelection("root-slot", withState(snapshot).runtimeId(),
                Map.of("root-slot", new SlotAssignment("2", ROOT))))).isEmpty());
        java.util.stream.IntStream.range(0, 1000).parallel().forEach(i -> {
            var match = replay.select(input(withState(snapshot))).orElseThrow();
            replay.recordPredictions(match.selection(), 1);
        });
        assertEquals(1003L, replay.report().get("selected_record_count"));
        assertEquals(1002L, replay.report().get("retained_example_count"));
        assertEquals(2L, ((Map<?, ?>) replay.report().get("skip_reasons")).get("unprepared_selection"));
    }

    @Test
    void exactIdentityDoesNotRequireOneHistoryToContainEveryOtherHistory() {
        var state = new AlgorithmId("state", "1");
        String earlier = "training_cutoff_time_20000922T000000Z-earlier";
        String later = "training_cutoff_time_20000922T003000Z-later";
        var replay = new ServingSelectionReplay<>("root-slot", List.of(
                new ServingSelectionReplay.Prepared<>(withState(earlier), "earlier", Map.of(state, Set.of(earlier))),
                new ServingSelectionReplay.Prepared<>(withState(later), "later", Map.of(state, Set.of(later)))), "", null, null, null, false, Set.of());
        assertEquals("earlier", replay.select(input(withState(earlier))).orElseThrow().value());
        assertEquals("later", replay.select(input(withState("training_cutoff_time_20000922T003000Z-rebuilt")))
                .orElseThrow().value());
        assertThrows(IllegalArgumentException.class,
                () -> replay.select(input(withState("training_cutoff_time_20000921T234500Z-unavailable"))));
    }
    @Test
    void missingOrUnavailableRecordedSelectionsUseHistoricalConfigurationAndAreMarked() throws Exception {
        var expected = selection(CHILD_A);
        var replay = new ServingSelectionReplay<>("root-slot", List.of(
                new ServingSelectionReplay.Prepared<>(expected, "expected", Map.of())), "", "/at", "/key",
                (at, recorded, key) -> at.isBefore(java.time.Instant.parse("2000-10-30T01:00:00Z")) ? expected : null, false, Set.of());
        var old = selection(CHILD_B);
        String stale = MAPPER.writeValueAsString(Map.of(ServingSelectionReplay.PROPERTY, old,
                "at", "2000-10-30T00:15:00Z", "key", "customer"));
        var match = replay.select(stale).orElseThrow();
        assertEquals(expected, match.selection());
        assertEquals(old, match.recordedSelection());
        assertTrue(match.estimated());
        var withoutRecorded = replay.select("{\"at\":\"2000-10-30T00:30:00Z\",\"key\":\"customer\"}").orElseThrow();
        assertTrue(withoutRecorded.estimated());
        assertNull(withoutRecorded.recordedSelection());
        assertTrue(replay.select("{\"at\":\"2000-10-30T01:00:00Z\",\"key\":\"customer\"}").isEmpty());
        assertEquals(2L, replay.report().get("estimated_selection_record_count"));
    }

    @Test
    void retainedLoggedSelectionWinsOverTimeEstimate() {
        var expected = selection(CHILD_A);
        var replay = new ServingSelectionReplay<>("root-slot", List.of(
                new ServingSelectionReplay.Prepared<>(expected, "recorded", Map.of())), "", "/at", null,
                (at, recorded, key) -> { throw new AssertionError("Exact selection must win"); }, false, Set.of());
        var match = replay.select(input(expected)).orElseThrow();
        assertEquals("recorded", match.value());
        assertEquals(false, match.estimated());
    }

    @Test
    void indexesRetainedCutoffsOnceAndReusesMatchClassification() {
        var versions = new CountingSet();
        var time = java.time.Instant.parse("2000-10-01T00:00:00Z");
        var format = java.time.format.DateTimeFormatter.ofPattern("uuuuMMdd'T'HHmmss'Z'")
                .withZone(java.time.ZoneOffset.UTC);
        for (int i = 0; i < 672; i++) {
            versions.values.add("training_cutoff_time_" + format.format(time.plusSeconds(i * 900L)) + "-actual");
        }
        String latest = versions.values.getLast();
        var replay = new ServingSelectionReplay<>("root-slot", List.of(new ServingSelectionReplay.Prepared<>(
                withState(latest), "history", Map.of(new AlgorithmId("state", "1"), versions))),
                "", null, null, null, false, Set.of());
        String row = input(withState(latest.replace("-actual", "-rebuilt")));
        assertFalse(replay.select(row).orElseThrow().estimated());
        versions.visits = 0;
        for (int i = 0; i < 100; i++) assertFalse(replay.select(row).orElseThrow().estimated());
        assertEquals(0, versions.visits, "Repeated rows must not enumerate retained parameter IDs");
        assertEquals(0L, replay.report().get("estimated_selection_record_count"));
    }

    @Test
    void cachesCandidateEnvironmentMissesAcrossRequestTimesAndKeys() throws Exception {
        var histories = new CountingHistories();
        var candidates = new java.util.ArrayList<ServingSelectionReplay.Prepared<String>>();
        for (int i = 0; i < 200; i++) {
            candidates.add(new ServingSelectionReplay.Prepared<>(withState("p" + i), "candidate" + i, histories));
        }
        var replay = new ServingSelectionReplay<>("root-slot", candidates, "", "/at", "/key",
                (at, recorded, key) -> candidates.getLast().selection(), true, Set.of(new AlgorithmId("state", "1")));
        var row = MAPPER.createObjectNode();
        row.set(ServingSelectionReplay.PROPERTY, MAPPER.valueToTree(withState("unretained")));
        row.put("at", "2000-10-30T00:00:00Z");
        assertTrue(replay.select(row.toString()).orElseThrow().estimated());
        histories.accesses = 0;
        for (int i = 0; i < 100; i++) {
            row.put("key", "customer-" + i);
            row.put("at", java.time.Instant.parse("2000-10-30T00:00:00Z").plusSeconds(i).toString());
            var match = replay.select(row.toString()).orElseThrow();
            assertEquals("candidate199", match.value());
            assertTrue(match.estimated());
        }
        assertEquals(0, histories.accesses, "An unretained environment must not rescan prepared compositions per row");
    }

    @Test
    void preservesInputBytesWhenRootSelectionIsAbsent() {
        var selected = selection(CHILD_A);
        var replay = new ServingSelectionReplay<>("root-slot", List.of(
                new ServingSelectionReplay.Prepared<>(selected, "prepared", Map.of())), "", "/at", null,
                (at, recorded, key) -> selected, false, Set.of());
        String input = "{  \"at\" : \"2000-10-30T00:00:00Z\", \"reward\":1.00 }";
        assertSame(input, replay.select(input).orElseThrow().decoderInput());
    }

    private static final class CountingSet extends java.util.AbstractSet<String> {
        private final java.util.LinkedHashSet<String> values = new java.util.LinkedHashSet<>();
        private int visits;
        public int size() { return values.size(); }
        public boolean contains(Object value) { return values.contains(value); }
        public java.util.Iterator<String> iterator() {
            var iterator = values.iterator();
            return new java.util.Iterator<>() {
                public boolean hasNext() { return iterator.hasNext(); }
                public String next() { visits++; return iterator.next(); }
            };
        }
    }

    private static final class CountingHistories extends java.util.HashMap<AlgorithmId, Set<String>> {
        private int accesses;
        public Set<String> get(Object key) { accesses++; return super.get(key); }
        public boolean containsKey(Object key) { accesses++; return super.containsKey(key); }
    }

}
