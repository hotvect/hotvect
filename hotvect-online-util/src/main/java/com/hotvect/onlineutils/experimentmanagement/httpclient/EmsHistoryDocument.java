package com.hotvect.onlineutils.experimentmanagement.httpclient;

import com.fasterxml.jackson.annotation.JsonProperty;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.datatype.jsr310.JavaTimeModule;
import java.io.IOException;
import java.nio.file.Path;
import java.time.Instant;
import java.util.List;

/** Reusable HTTP export for historical prediction and backtests. Periods are [from, through). */
public record EmsHistoryDocument(
        @JsonProperty("root_slot") String rootSlot,
        Instant from, Instant through,
        @JsonProperty("captured_at") Instant capturedAt,
        List<Period> periods) {
    public record Period(Instant from, Instant through, EmsStateSnapshotDocument state) {
        public boolean contains(Instant at) { return !at.isBefore(from) && at.isBefore(through); }
    }

    public static EmsHistoryDocument read(Path path) throws IOException {
        return new ObjectMapper().registerModule(new JavaTimeModule()).readValue(path.toFile(), EmsHistoryDocument.class);
    }
}
