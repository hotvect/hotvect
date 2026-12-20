package com.hotvect.onlineutils.hotdeploy;

import com.hotvect.api.algodefinition.ParameterizedAlgorithmId;
import com.hotvect.api.algodefinition.HyperparameterizedAlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.data.Request;
import com.hotvect.api.data.ranking.OfflineRankingRequest;
import java.time.Duration;
import java.time.Instant;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.TreeMap;
import java.util.stream.IntStream;
import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.*;

class FeatureStateHistoryTest {
    private static final Instant START = Instant.parse("2000-10-26T00:00:00Z");
    private static final Duration STEP = Duration.ofMinutes(15);
    private static final String FIRST = "training_cutoff_time_20001026T000000Z-first";
    private static final String SAME_CUTOFF = "training_cutoff_time_20001026T000000Z-other";
    private static final String SECOND = "training_cutoff_time_20001026T001500Z-second";
    private static final String UNRETAINED = "training_cutoff_time_20001025T234500Z-expired";

    @Test
    void loggedIdWinsThenExactCutoffWithoutRequiringTime() {
        String exact = "exact";
        String equivalent = "same-cutoff";
        var history = new FeatureStateHistory<>(new AlgorithmId("state", "1"), Map.of(FIRST, exact),
                new TreeMap<>(Map.of(START, equivalent)), STEP, STEP, true);
        assertEquals("exact", history.forRequest(request(null, Map.of("state", FIRST))));
        assertEquals("same-cutoff", history.forRequest(request(null, Map.of("state", SAME_CUTOFF))));
        assertEquals("exact", history.forRequest(request(START.plusSeconds(86400), Map.of("state", FIRST))));
    }

    @Test
    void explicitCandidateIgnoresBothLoggedIdAndEquivalentCutoff() {
        var history = new FeatureStateHistory<>(new AlgorithmId("state", "1"), Map.of(FIRST, "first"),
                new TreeMap<>(Map.of(START, "first", START.plus(STEP), "second")), STEP, Duration.ZERO, false);
        assertEquals("second", history.forRequest(request(START.plus(STEP), Map.of("state", FIRST))));
        assertEquals("second", history.forRequest(request(START.plus(STEP), Map.of("state", SAME_CUTOFF))));
        assertThrows(IllegalArgumentException.class, () -> history.forRequest(request(null, Map.of("state", FIRST))));
    }

    @Test
    void missingIdentityAndCutoffUseOccurredAtWithDelay() {
        var history = history("state", STEP);
        assertEquals("first", history.forRequest(request(START.plusSeconds(1799), Map.of())));
        assertEquals("second", history.forRequest(request(START.plusSeconds(1800), Map.of("state", UNRETAINED))));
    }

    @Test
    void estimationNeedsTimeAndRejectsUncoveredPeriods() {
        var history = history("state", STEP);
        assertThrows(IllegalArgumentException.class, () -> history.forRequest(request(null, Map.of("state", UNRETAINED))));
        assertThrows(IllegalArgumentException.class, () -> history.forRequest(request(null, Map.of())));
        assertThrows(IllegalArgumentException.class, () -> history.forRequest(request(START.plusSeconds(899), Map.of())));
        assertThrows(IllegalArgumentException.class, () -> history.forRequest(request(START.plusSeconds(2700), Map.of())));
        var gap = new FeatureStateHistory<String>(new AlgorithmId("state", "1"), Map.of(),
                new TreeMap<>(Map.of(START, "first", START.plusSeconds(1800), "third")), STEP, Duration.ZERO, true);
        assertThrows(IllegalArgumentException.class, () -> gap.forRequest(request(START.plusSeconds(900), Map.of())));
    }

    @Test
    void selectedPlainValueSurvivesOtherRequestsAndLazyParallelTraversal() {
        Map<String, Integer> first = Map.of("value", 1);
        Map<String, Integer> second = Map.of("value", 2);
        var history = new FeatureStateHistory<>(new AlgorithmId("state", "1"), Map.of(FIRST, first, SECOND, second),
                new TreeMap<>(Map.of(START, first, START.plus(STEP), second)), STEP, Duration.ZERO, true);
        Object selected = history.forRequest(request(START, Map.of()));
        assertSame(first, selected);
        var deferred = IntStream.range(0, 100).parallel().mapToObj(ignored -> selected);
        assertSame(second, history.forRequest(request(START.plus(STEP), Map.of())));
        assertTrue(deferred.allMatch(value -> value == first));
    }

    @Test
    void independentStatesReadTheirOwnLoggedIdentityFromTheSameRequest() {
        Request<?> request = request(START.plusSeconds(1800), Map.of("one", FIRST, "two", SECOND));
        assertEquals("first", history("one", STEP).forRequest(request));
        assertEquals("second", history("two", STEP).forRequest(request));
    }

    @Test
    void lookupTraversesNestedAlgorithmsAndMatchesVersionNotJustName() {
        var recorded = new AlgorithmRuntimeId(identity("root", "1", "model"), Map.of(
                "a-other-version", AlgorithmRuntimeId.leaf(identity("state", "2", FIRST)),
                "b-parent", new AlgorithmRuntimeId(identity("ranker", "1", "model"), Map.of(
                        "features", AlgorithmRuntimeId.leaf(identity("state", "1", SECOND))))));
        var request = OfflineRankingRequest.ofAvailableActions("row", "shared", List.of(),
                FeatureStoreResponseContainer.empty(), Map.of(), null, recorded);
        assertEquals("second", history("state", STEP).forRequest(request));
    }

    private static ParameterizedAlgorithmId identity(String name, String version, String parameterId) {
        return new ParameterizedAlgorithmId(new HyperparameterizedAlgorithmId(new AlgorithmId(name, version), null), parameterId);
    }

    private static FeatureStateHistory<String> history(String name, Duration delay) {
        String first = "first";
        String second = "second";
        return new FeatureStateHistory<>(new AlgorithmId(name, "1"), Map.of(FIRST, first, SECOND, second),
                new TreeMap<>(Map.of(START, first, START.plus(STEP), second)), STEP, delay, true);
    }

    private static Request<?> request(Instant occurredAt, Map<String, String> ids) {
        Map<String, AlgorithmRuntimeId> dependencies = new LinkedHashMap<>();
        ids.forEach((name, parameterId) -> dependencies.put(name, AlgorithmRuntimeId.leaf(identity(name, "1", parameterId))));
        AlgorithmRuntimeId recorded = ids.isEmpty() ? null
                : new AlgorithmRuntimeId(identity("root", "1", "NA"), dependencies);
        return OfflineRankingRequest.ofAvailableActions("row", "shared", List.of(),
                FeatureStoreResponseContainer.empty(), Map.of(), occurredAt, recorded);
    }
}
