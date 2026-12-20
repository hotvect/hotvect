package com.hotvect.api.algodefinition.outcome;

import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.LinkedHashSet;
import java.util.List;
import java.util.Map;
import java.util.Objects;
import java.util.Set;
import java.util.function.Function;

/**
 * Single typed field mapping for an outcome type, shared across TFRecord, Parquet, and Delta storage
 * and their read paths.
 */
public final class OutcomeSchema<OUTCOME> {
    private final List<OutcomeField> fields;
    private final Map<String, Function<OUTCOME, ?>> extractors;
    private final Function<OutcomeRecord, OUTCOME> constructor;

    private OutcomeSchema(
            List<OutcomeField> fields,
            Map<String, Function<OUTCOME, ?>> extractors,
            Function<OutcomeRecord, OUTCOME> constructor) {
        if (fields.isEmpty()) {
            throw new IllegalArgumentException("OutcomeSchema must declare at least one field");
        }
        this.fields = List.copyOf(fields);
        this.extractors = Collections.unmodifiableMap(new LinkedHashMap<>(extractors));
        this.constructor = Objects.requireNonNull(constructor, "constructor must not be null");
    }

    public static <OUTCOME> Builder<OUTCOME> builder() {
        return new Builder<>();
    }

    public List<OutcomeField> fields() {
        return fields;
    }

    /** Extracts and validates all declared field values from an outcome instance. */
    public Map<String, Object> toValues(OUTCOME outcome) {
        Objects.requireNonNull(outcome, "outcome must not be null");
        LinkedHashMap<String, Object> values = new LinkedHashMap<>(fields.size());
        for (OutcomeField field : fields) {
            Object raw = extractors.get(field.name()).apply(outcome);
            values.put(field.name(), OutcomeRecord.validateValue(field, raw));
        }
        return Collections.unmodifiableMap(values);
    }

    /** Reconstructs the typed outcome from raw field values read by a format reader. */
    public OUTCOME fromValues(Map<String, ?> rawValues) {
        return fromRecord(OutcomeRecord.of(fields, rawValues));
    }

    /** Reconstructs the typed outcome from a validated {@link OutcomeRecord}. */
    public OUTCOME fromRecord(OutcomeRecord record) {
        Objects.requireNonNull(record, "record must not be null");
        return Objects.requireNonNull(constructor.apply(record), "OutcomeSchema constructor returned null");
    }

    public static final class Builder<OUTCOME> {
        private final List<OutcomeField> fields = new ArrayList<>();
        private final Set<String> fieldNames = new LinkedHashSet<>();
        private final Map<String, Function<OUTCOME, ?>> extractors = new LinkedHashMap<>();

        private Builder() {
        }

        private Builder<OUTCOME> add(
                String name,
                OutcomeFieldType type,
                boolean nullable,
                Function<OUTCOME, ?> extractor) {
            OutcomeField field = new OutcomeField(name, type, nullable);
            Objects.requireNonNull(extractor, "extractor must not be null");
            if (!fieldNames.add(field.name().toLowerCase(java.util.Locale.ROOT))) {
                throw new IllegalArgumentException("Duplicate outcome field: " + field.name());
            }
            fields.add(field);
            extractors.put(field.name(), extractor);
            return this;
        }

        public Builder<OUTCOME> stringField(String name, boolean nullable, Function<OUTCOME, String> extractor) {
            return add(name, OutcomeFieldType.STRING, nullable, extractor);
        }

        public Builder<OUTCOME> intField(String name, boolean nullable, Function<OUTCOME, Integer> extractor) {
            return add(name, OutcomeFieldType.INT, nullable, extractor);
        }

        public Builder<OUTCOME> longField(String name, boolean nullable, Function<OUTCOME, Long> extractor) {
            return add(name, OutcomeFieldType.LONG, nullable, extractor);
        }

        public Builder<OUTCOME> floatField(String name, boolean nullable, Function<OUTCOME, Float> extractor) {
            return add(name, OutcomeFieldType.FLOAT, nullable, extractor);
        }

        public Builder<OUTCOME> doubleField(String name, boolean nullable, Function<OUTCOME, Double> extractor) {
            return add(name, OutcomeFieldType.DOUBLE, nullable, extractor);
        }

        public Builder<OUTCOME> booleanField(String name, boolean nullable, Function<OUTCOME, Boolean> extractor) {
            return add(name, OutcomeFieldType.BOOLEAN, nullable, extractor);
        }

        public Builder<OUTCOME> bytesField(String name, boolean nullable, Function<OUTCOME, byte[]> extractor) {
            return add(name, OutcomeFieldType.BYTES, nullable, extractor);
        }

        public Builder<OUTCOME> stringListField(
                String name, boolean nullable, Function<OUTCOME, List<String>> extractor) {
            return add(name, OutcomeFieldType.STRING_LIST, nullable, extractor);
        }

        public Builder<OUTCOME> longListField(
                String name, boolean nullable, Function<OUTCOME, List<Long>> extractor) {
            return add(name, OutcomeFieldType.LONG_LIST, nullable, extractor);
        }

        public Builder<OUTCOME> doubleListField(
                String name, boolean nullable, Function<OUTCOME, List<Double>> extractor) {
            return add(name, OutcomeFieldType.DOUBLE_LIST, nullable, extractor);
        }

        public OutcomeSchema<OUTCOME> build(Function<OutcomeRecord, OUTCOME> constructor) {
            return new OutcomeSchema<>(fields, extractors, constructor);
        }
    }
}
