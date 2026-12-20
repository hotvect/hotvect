package com.hotvect.api.algodefinition.outcome;

/** Thread-safe sink receiving generated outcomes from an {@link OutcomeGenerator}. */
@FunctionalInterface
public interface OutcomeSink<OUTCOME> {
    void write(String exampleId, String actionId, OUTCOME outcome);
}
