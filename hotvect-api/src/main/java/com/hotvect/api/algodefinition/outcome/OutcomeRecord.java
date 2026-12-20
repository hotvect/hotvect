package com.hotvect.api.algodefinition.outcome;

import java.util.ArrayList;
import java.util.Collections;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.util.Objects;

/**
 * Immutable typed field values read back from an outcome storage format (TFRecord, Parquet, or Delta).
 */
public final class OutcomeRecord {
    private final Map<String, Object> values;

    private OutcomeRecord(Map<String, Object> values) {
        this.values = Collections.unmodifiableMap(values);
    }

    /** Validates and copies raw storage values against the declared fields. */
    public static OutcomeRecord of(List<OutcomeField> fields, Map<String, ?> rawValues) {
        Objects.requireNonNull(fields, "fields must not be null");
        Objects.requireNonNull(rawValues, "rawValues must not be null");
        LinkedHashMap<String, Object> validated = new LinkedHashMap<>(fields.size());
        for (OutcomeField field : fields) {
            Object raw = rawValues.get(field.name());
            validated.put(field.name(), validateValue(field, raw));
        }
        return new OutcomeRecord(validated);
    }

    static Object validateValue(OutcomeField field, Object value) {
        if (value == null) {
            if (!field.nullable()) {
                throw new IllegalArgumentException("Non-null outcome field is null: " + field.name());
            }
            return null;
        }
        return switch (field.type()) {
            case STRING -> {
                if (!(value instanceof String s)) {
                    throw typeMismatch(field, "String", value);
                }
                yield s;
            }
            case INT -> {
                if (!(value instanceof Integer i)) {
                    throw typeMismatch(field, "Integer", value);
                }
                yield i;
            }
            case LONG -> {
                if (!(value instanceof Long l)) {
                    throw typeMismatch(field, "Long", value);
                }
                yield l;
            }
            case FLOAT -> {
                if (!(value instanceof Float f)) {
                    throw typeMismatch(field, "Float", value);
                }
                yield f;
            }
            case DOUBLE -> {
                if (!(value instanceof Double d)) {
                    throw typeMismatch(field, "Double", value);
                }
                yield d;
            }
            case BOOLEAN -> {
                if (!(value instanceof Boolean b)) {
                    throw typeMismatch(field, "Boolean", value);
                }
                yield b;
            }
            case BYTES -> {
                if (!(value instanceof byte[] b)) {
                    throw typeMismatch(field, "byte[]", value);
                }
                yield b.clone();
            }
            case STRING_LIST -> copyTypedList(field, value, String.class);
            case LONG_LIST -> copyTypedList(field, value, Long.class);
            case DOUBLE_LIST -> copyTypedList(field, value, Double.class);
        };
    }

    private static <T> List<T> copyTypedList(OutcomeField field, Object value, Class<T> elementType) {
        if (!(value instanceof List<?> rawList)) {
            throw typeMismatch(field, "List<" + elementType.getSimpleName() + ">", value);
        }
        List<T> copy = new ArrayList<>(rawList.size());
        for (Object element : rawList) {
            if (element == null || !elementType.isInstance(element)) {
                throw new IllegalArgumentException(
                        "Outcome field " + field.name() + " list elements must be non-null "
                                + elementType.getSimpleName() + ", got: "
                                + (element == null ? "null" : element.getClass().getName()));
            }
            copy.add(elementType.cast(element));
        }
        return List.copyOf(copy);
    }

    private static IllegalArgumentException typeMismatch(OutcomeField field, String expected, Object actual) {
        return new IllegalArgumentException(
                "Outcome field " + field.name() + " expects " + expected + ", got: " + actual.getClass().getName());
    }

    public boolean isNull(String name) {
        return requireDeclared(name) == null;
    }

    public Object get(String name) {
        Object value = requireDeclared(name);
        return value instanceof byte[] bytes ? bytes.clone() : value;
    }

    public String getString(String name) {
        return (String) requireDeclared(name);
    }

    public Integer getInt(String name) {
        return (Integer) requireDeclared(name);
    }

    public Long getLong(String name) {
        return (Long) requireDeclared(name);
    }

    public Float getFloat(String name) {
        return (Float) requireDeclared(name);
    }

    public Double getDouble(String name) {
        return (Double) requireDeclared(name);
    }

    public Boolean getBoolean(String name) {
        return (Boolean) requireDeclared(name);
    }

    public byte[] getBytes(String name) {
        byte[] bytes = (byte[]) requireDeclared(name);
        return bytes == null ? null : bytes.clone();
    }

    @SuppressWarnings("unchecked")
    public List<String> getStringList(String name) {
        return (List<String>) requireDeclared(name);
    }

    @SuppressWarnings("unchecked")
    public List<Long> getLongList(String name) {
        return (List<Long>) requireDeclared(name);
    }

    @SuppressWarnings("unchecked")
    public List<Double> getDoubleList(String name) {
        return (List<Double>) requireDeclared(name);
    }

    public Map<String, Object> asMap() {
        var snapshot = new LinkedHashMap<String, Object>(values);
        snapshot.replaceAll((name, value) -> value instanceof byte[] bytes ? bytes.clone() : value);
        return Collections.unmodifiableMap(snapshot);
    }

    private Object requireDeclared(String name) {
        Objects.requireNonNull(name, "name must not be null");
        if (!values.containsKey(name)) {
            throw new IllegalArgumentException("Unknown outcome field: " + name);
        }
        return values.get(name);
    }
}
