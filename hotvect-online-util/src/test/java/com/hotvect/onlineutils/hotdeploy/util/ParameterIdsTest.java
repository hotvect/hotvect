package com.hotvect.onlineutils.hotdeploy.util;

import java.time.Instant;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;

class ParameterIdsTest {
    private static final String ID = "training_cutoff_time_20001026T003000Z-attempt-2.0_1";

    @Test
    void readsUtcCutoff() {
        assertEquals(Instant.parse("2000-10-26T00:30:00Z"), ParameterIds.cutoff(ID));
    }

    @ParameterizedTest
    @ValueSource(strings = {"arbitrary", "training_cutoff_time_20001026T003000Z",
            "training_cutoff_time_20001026T003000Z-", "training_cutoff_time_20001026T003000Z-attempt/1"})
    void rejectsNonconventionalIdentity(String id) {
        assertThrows(IllegalArgumentException.class, () -> ParameterIds.cutoff(id));
    }

    @Test
    void rejectsInvalidCalendarDate() {
        assertThrows(java.time.DateTimeException.class,
                () -> ParameterIds.cutoff("training_cutoff_time_20000230T003000Z-attempt"));
    }
}
