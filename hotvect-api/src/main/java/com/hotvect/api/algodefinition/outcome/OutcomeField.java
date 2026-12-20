package com.hotvect.api.algodefinition.outcome;

import java.util.Objects;
import java.util.Set;
import java.util.regex.Pattern;

/** One typed column/field in an {@link OutcomeSchema}. */
public record OutcomeField(String name, OutcomeFieldType type, boolean nullable) {
    public static final Set<String> RESERVED_NAMES = Set.of(
            "dt",
            "example_id",
            "action_id",
            "run_id",
            "run_started_at");
    private static final Pattern VALID_NAME = Pattern.compile("^[a-zA-Z_][a-zA-Z0-9_]*$");

    public OutcomeField {
        Objects.requireNonNull(name, "name must not be null");
        Objects.requireNonNull(type, "type must not be null");
        if (!VALID_NAME.matcher(name).matches()) {
            throw new IllegalArgumentException(
                    "Outcome field name must match " + VALID_NAME.pattern() + ": " + name);
        }
        if (RESERVED_NAMES.contains(name.toLowerCase(java.util.Locale.ROOT))) {
            throw new IllegalArgumentException("Outcome field name is reserved by Hotvect: " + name);
        }
    }
}
