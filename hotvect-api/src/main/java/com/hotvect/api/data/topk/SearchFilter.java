package com.hotvect.api.data.topk;

import com.fasterxml.jackson.annotation.JsonInclude;
import com.fasterxml.jackson.annotation.JsonProperty;

import java.util.HashSet;
import java.util.List;
import java.util.Objects;
import java.util.Set;

/**
 * A query facet with a stable filter identity and algorithm-ordered values and counts.
 * Groups distinguish values in separate domains. An optional tree provides the complete hierarchy,
 * independently of the adaptive values shortlist; focus values identify query-relevant nodes.
 * An optional range provides a numeric distribution instead of categorical values.
 * Editing widgets and request paths belong to the consuming application.
 */
public record SearchFilter(
        @JsonProperty("control_id") String controlId, String label, List<Group> groups, List<Value> values,
        @JsonInclude(JsonInclude.Include.NON_NULL) Tree tree,
        @JsonInclude(JsonInclude.Include.NON_NULL) Range range,
        @JsonProperty("shortlist_values") @JsonInclude(JsonInclude.Include.NON_EMPTY) List<Value> shortlistValues,
        @JsonProperty("inferred_values") @JsonInclude(JsonInclude.Include.NON_EMPTY) List<Value> inferredValues) {
    public SearchFilter(String controlId, String label, List<Group> groups, List<Value> values, Tree tree, Range range) {
        this(controlId, label, groups, values, tree, range, List.of(), List.of());
    }

    public SearchFilter(String controlId, String label, List<Group> groups, List<Value> values, Tree tree) {
        this(controlId, label, groups, values, tree, null);
    }

    public SearchFilter {
        if (controlId == null || controlId.isBlank()) {
            throw new IllegalArgumentException("Search filter control id must not be blank");
        }
        if (label == null || label.isBlank()) {
            throw new IllegalArgumentException("Search filter " + controlId + " needs a label");
        }
        groups = List.copyOf(Objects.requireNonNull(groups, "Search filter groups must not be null"));
        values = List.copyOf(Objects.requireNonNull(values, "Search filter values must not be null"));
        shortlistValues = shortlistValues == null ? List.of() : List.copyOf(shortlistValues);
        inferredValues = inferredValues == null ? List.of() : List.copyOf(inferredValues);
        if (!values.containsAll(shortlistValues) || new HashSet<>(shortlistValues).size() != shortlistValues.size()) {
            throw new IllegalArgumentException("Search shortlist must contain distinct offered values");
        }
        if (range != null && !inferredValues.isEmpty()) {
            throw new IllegalArgumentException("Numeric ranges cannot carry inferred categorical selections");
        }
        if (tree != null && !groups.isEmpty()) {
            throw new IllegalArgumentException("Search filter " + controlId + " cannot combine groups and a tree");
        }
        if (range != null && (tree != null || !groups.isEmpty() || !values.isEmpty())) {
            throw new IllegalArgumentException("Search filter " + controlId
                    + " cannot combine a numeric range with categorical values, groups or a tree");
        }
        Set<String> keys = new HashSet<>();
        for (Group group : groups) {
            if (!keys.add(group.key())) {
                throw new IllegalArgumentException("Search filter " + controlId + " repeats group " + group.key());
            }
        }
        Set<List<String>> seen = new HashSet<>();
        for (Value value : values) {
            if (groups.isEmpty() ? value.group() != null : !keys.contains(value.group())) {
                throw new IllegalArgumentException("Search filter " + controlId + " value " + value.value()
                        + (groups.isEmpty() ? " names a group, but the filter has none" : " needs one of its groups"));
            }
            if (!seen.add(java.util.Arrays.asList(value.group(), value.value()))) {
                throw new IllegalArgumentException("Search filter " + controlId + " repeats value " + value.value()
                        + (value.group() == null ? "" : " in group " + value.group()));
            }
        }
        boolean grouped = !groups.isEmpty();
        if (inferredValues.stream().anyMatch(value -> grouped ? !keys.contains(value.group()) : value.group() != null)) {
            throw new IllegalArgumentException("Inferred values must use the filter's declared groups");
        }
    }

    /**
     * Contiguous buckets in numeric order, in the request's stored units. Upper edges are exclusive except for
     * the final bucket. One zero-width bucket represents a constant value; an empty list means no available values.
     */
    public record Range(List<Bucket> buckets,
                        @JsonProperty("inferred_lower") @JsonInclude(JsonInclude.Include.NON_NULL) Double inferredLower,
                        @JsonProperty("inferred_upper") @JsonInclude(JsonInclude.Include.NON_NULL) Double inferredUpper) {
        public Range(List<Bucket> buckets) {
            this(buckets, null, null);
        }

        public Range {
            buckets = List.copyOf(Objects.requireNonNull(buckets, "Search range buckets must not be null"));
            for (int i = 0; i < buckets.size(); i++) {
                Bucket bucket = buckets.get(i);
                if (buckets.size() > 1 && bucket.lower() == bucket.upper()) {
                    throw new IllegalArgumentException("Only a constant Search range may have a zero-width bucket");
                }
                if (i > 0 && buckets.get(i - 1).upper() != bucket.lower()) {
                    throw new IllegalArgumentException("Search range buckets must be contiguous and ordered");
                }
            }
        }
    }

    public record Bucket(double lower, double upper, int count) {
        public Bucket {
            if (!Double.isFinite(lower) || !Double.isFinite(upper) || lower > upper || count < 0) {
                throw new IllegalArgumentException("Invalid Search range bucket: " + lower + ", " + upper + ", " + count);
            }
        }
    }

    /** Nodes are in display order, with every parent preceding its children. */
    public record Tree(List<Node> nodes, @JsonProperty("focus_values") List<String> focusValues) {
        public Tree {
            nodes = List.copyOf(Objects.requireNonNull(nodes, "Search tree nodes must not be null"));
            focusValues = List.copyOf(Objects.requireNonNull(focusValues, "Search tree focus must not be null"));
            Set<String> seen = new HashSet<>();
            for (Node node : nodes) {
                if (node.parentValue() != null && !seen.contains(node.parentValue())) {
                    throw new IllegalArgumentException("Search tree parent must precede node " + node.value());
                }
                if (!seen.add(node.value())) {
                    throw new IllegalArgumentException("Search tree repeats node " + node.value());
                }
            }
            if (!seen.containsAll(focusValues)) {
                throw new IllegalArgumentException("Search tree focus must name existing nodes");
            }
        }
    }

    public record Node(String value, String label, int count,
            @JsonProperty("parent_value") @JsonInclude(JsonInclude.Include.NON_NULL) String parentValue) {
        public Node {
            if (value == null || value.isBlank() || label == null || label.isBlank()) {
                throw new IllegalArgumentException("Search tree node needs a value and label");
            }
            if (count < 0) {
                throw new IllegalArgumentException("Search tree node " + value + " has negative count " + count);
            }
        }
    }

    public record Group(String key, String label) {
        public Group {
            if (key == null || key.isBlank()) {
                throw new IllegalArgumentException("Search filter group key must not be blank");
            }
            if (label == null || label.isBlank()) {
                throw new IllegalArgumentException("Search filter group " + key + " needs a label");
            }
        }
    }

    public record Value(String value, String label, int count, @JsonInclude(JsonInclude.Include.NON_NULL) String group) {
        public Value {
            if (value == null || value.isBlank()) {
                throw new IllegalArgumentException("Search filter value must not be blank");
            }
            if (label == null || label.isBlank()) {
                throw new IllegalArgumentException("Search filter value " + value + " needs a label");
            }
            if (count < 0) {
                throw new IllegalArgumentException("Search filter value " + value + " has negative count " + count);
            }
        }
    }
}
