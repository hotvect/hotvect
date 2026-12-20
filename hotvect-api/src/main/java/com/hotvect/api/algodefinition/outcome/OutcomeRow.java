package com.hotvect.api.algodefinition.outcome;

import java.util.Objects;

/** One persisted or read outcome entry keyed by {@code (exampleId, actionId)} and optional test-data {@code dt}. */
public record OutcomeRow<OUTCOME>(String dt, String exampleId, String actionId, OUTCOME outcome) {
    public OutcomeRow {
        if (dt != null && dt.isBlank()) {
            throw new IllegalArgumentException("dt must be null or non-blank");
        }
        Objects.requireNonNull(exampleId, "exampleId must not be null");
        if (exampleId.isBlank()) {
            throw new IllegalArgumentException("exampleId must not be blank");
        }
        Objects.requireNonNull(actionId, "actionId must not be null");
        if (actionId.isBlank()) {
            throw new IllegalArgumentException("actionId must not be blank");
        }
        Objects.requireNonNull(outcome, "outcome must not be null");
    }
}
