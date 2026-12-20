package com.hotvect.offlineutils.outcome;

import com.hotvect.api.algodefinition.outcome.*;
import com.hotvect.api.data.ranking.OfflineRankingRequest;
import java.util.*;
import java.util.stream.Stream;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.*;

class OutcomeGenerationTest {
    private final OfflineRankingRequest<String, String> request =
            OfflineRankingRequest.ofAvailableActions("example", "shared", List.of());
    private final Map<String, OutcomeGeneration.Requested> pairs = new HashMap<>();

    @Test void validatesWritesAndDetectsIncompleteGeneration() {
        OutcomeGeneration.request(pairs, "2000-12-01", "example", List.of("z", "a", "z"));
        var written = new ArrayList<OutcomeRow<Integer>>();
        OutcomeGenerator<OfflineRankingRequest<String,String>, Integer> incomplete = (items, sink) -> {
            var item = items.findFirst().orElseThrow();
            assertEquals(List.of("a", "z"), item.actionIds());
            assertThrows(IllegalArgumentException.class, () -> sink.write("example", "unknown", 4));
            sink.write("example", "z", 1);
            assertThrows(IllegalArgumentException.class, () -> sink.write("example", "z", 2));
            return Map.of();
        };
        var ex = assertThrows(IllegalStateException.class, () ->
                OutcomeGeneration.generate(incomplete, pairs, Stream.of(request), written::add));
        assertTrue(ex.getMessage().contains("example"));
        assertEquals(List.of(new OutcomeRow<>("2000-12-01", "example", "z", 1)), written);
    }

    @Test void restoresEachOccurrenceIncludingNestedThemes() {
        var p = OutcomePrediction.parse("""
                {"example_id":"e","themes":[{"result":[{"action_id":"z","rank":0}]},{"result":[]},
                  {"result":[{"action_id":"a","rank":0},{"action_id":"z","rank":1}]}]}
                """);
        assertEquals(List.of("a","z"), List.copyOf(p.actionIds()));
        var scored = OutcomePrediction.parse(p.applyRewards(Map.of("a", 1.0, "z", 0.5)));
        assertEquals(0.5, scored.json().at("/themes/0/result/0/reward").asDouble());
        assertEquals(0.5, scored.json().at("/themes/2/result/1/reward").asDouble());
        assertEquals(1, scored.json().at("/themes/2/result/1/rank").asInt());
    }
}
