package com.hotvect.algorithmdemo;

import com.fasterxml.jackson.core.JsonPointer;
import com.fasterxml.jackson.databind.JsonNode;

import java.util.ArrayList;
import java.util.Currency;
import java.util.HashSet;
import java.util.List;
import java.util.Locale;
import java.util.Objects;
import java.util.Set;

/**
 * One request input that interactive tools may edit, declared under {@code demo.request_controls} in an
 * algorithm definition.
 *
 * <p>{@code jsonPointer} is an RFC 6901 pointer into the example JSON read by the algorithm's test
 * decoder. The algorithm owns the meaning of the value; tools only render and write it. For Search,
 * controls with {@code filter} or {@code refinement} placement are candidates for per-request exposure; the
 * Search response determines which are shown and in what order.</p>
 *
 * <ul>
 *   <li>{@code keyed_string_list}: a list of {@code {"key": string, "value": [string]}} objects, such as values
 *       selected per group.</li>
 *   <li>{@code options}: the labelled values of a {@code single_select}; the first is its default option.</li>
 *   <li>{@code reset_value}: an optional internal reset value for a {@code single_select} filter. It means the
 *       user made no choice, so the Search response may omit the filter.</li>
 *   <li>{@code clear_value}: an optional internal value for clearing a {@code single_select} filter.</li>
 *   <li>{@code scale}: for {@code number} and {@code integer}, tools show the stored value divided by it and
 *       store the entered value multiplied by it (for example 100 to store hundredths).</li>
 *   <li>{@code range}: pairs this lower-bound control with an explicit {@code upper_control_id}; an optional
 *       ISO {@code currency} formats both endpoints. The Search response exposes the pair under the lower id.</li>
 *   <li>{@code reset_controls}: other controls in the same scope to reset when this control changes.</li>
 * </ul>
 */
record RequestControl(
        String id,
        String label,
        Type type,
        String jsonPointer,
        List<Option> options,
        int scale,
        Placement placement,
        RangeBinding range,
        List<String> resetControls,
        String resetValue,
        String clearValue) {
    private static final Set<String> FIELDS =
            Set.of("id", "label", "type", "json_pointer", "options", "scale", "placement", "range",
                    "reset_controls", "reset_value", "clear_value");
    private static final Set<String> OPTION_FIELDS = Set.of("value", "label");

    RequestControl(String id, String label, Type type, String jsonPointer, List<Option> options,
            int scale, Placement placement) {
        this(id, label, type, jsonPointer, options, scale, placement, null, List.of(), null, null);
    }

    RequestControl(String id, String label, Type type, String jsonPointer, List<Option> options,
            int scale, Placement placement, RangeBinding range) {
        this(id, label, type, jsonPointer, options, scale, placement, range, List.of(), null, null);
    }

    public record RangeBinding(String upperControlId, String currency) {
        public RangeBinding {
            upperControlId = requireNonBlank(upperControlId, "range.upper_control_id");
            if (currency != null) Currency.getInstance(currency);
        }
    }

    public enum Type {
        TEXT, SINGLE_SELECT, STRING_LIST, INTEGER_LIST, KEYED_STRING_LIST, NUMBER, INTEGER;

        public String jsonName() {
            return name().toLowerCase(Locale.ROOT);
        }
    }

    /**
     * {@code primary} controls are always visible, {@code filter} controls sit next to results, {@code refinement}
     * controls show each value a Search response offers as a one-click toggle, {@code advanced} are collapsed.
     */
    public enum Placement {
        PRIMARY, FILTER, REFINEMENT, ADVANCED;

        public String jsonName() {
            return name().toLowerCase(Locale.ROOT);
        }
    }

    public record Option(String value, String label) {
        public Option {
            value = requireNonBlank(value, "options[].value");
            label = requireNonBlank(label, "options[].label");
        }
    }

    public RequestControl {
        id = requireNonBlank(id, "id");
        label = requireNonBlank(label, "label");
        type = Objects.requireNonNull(type, "type must not be null");
        jsonPointer = requireNonBlank(jsonPointer, "json_pointer");
        if (!jsonPointer.startsWith("/")) {
            throw new IllegalArgumentException("request control " + id + " json_pointer must start with /");
        }
        if (java.util.regex.Pattern.compile("~(?![01])").matcher(jsonPointer).find()) {
            throw new IllegalArgumentException("request control " + id + " json_pointer has an invalid RFC 6901 escape");
        }
        JsonPointer.compile(jsonPointer);
        options = List.copyOf(Objects.requireNonNull(options, "options must not be null"));
        resetControls = List.copyOf(Objects.requireNonNull(resetControls, "reset_controls must not be null"));
        if (resetControls.stream().anyMatch(String::isBlank) || resetControls.contains(id)
                || resetControls.stream().distinct().count() != resetControls.size()) {
            throw new IllegalArgumentException("request control " + id + " has invalid reset_controls");
        }
        placement = Objects.requireNonNull(placement, "placement must not be null");
        if (type == Type.SINGLE_SELECT) {
            if (options.isEmpty() || options.stream().map(Option::value).distinct().count() != options.size()) {
                throw new IllegalArgumentException("request control " + id + " needs distinct options");
            }
        } else if (!options.isEmpty()) {
            throw new IllegalArgumentException("request control " + id + " only single_select accepts options");
        }
        if (resetValue != null) {
            resetValue = requireNonBlank(resetValue, "reset_value");
            if (type != Type.SINGLE_SELECT || placement != Placement.FILTER) {
                throw new IllegalArgumentException("request control " + id + " reset_value requires a single_select filter");
            }
        }
        if (clearValue != null) {
            requireNonBlank(clearValue, "clear_value");
            if (type != Type.SINGLE_SELECT || placement != Placement.FILTER
                    || options.stream().anyMatch(option -> option.value().equals(clearValue))) {
                throw new IllegalArgumentException("request control " + id
                        + " clear_value requires a single_select filter and must not be an option");
            }
        }
        if (placement == Placement.REFINEMENT && type != Type.STRING_LIST && type != Type.INTEGER_LIST) {
            throw new IllegalArgumentException(
                    "request control " + id + " refinement placement requires string_list or integer_list");
        }
        if (scale <= 0) {
            throw new IllegalArgumentException("request control " + id + " scale must be positive");
        }
        if (scale != 1 && type != Type.NUMBER && type != Type.INTEGER) {
            throw new IllegalArgumentException("request control " + id + " only number and integer accept scale");
        }
        if (range != null && (placement != Placement.FILTER || (type != Type.NUMBER && type != Type.INTEGER))) {
            throw new IllegalArgumentException("request control " + id + " range requires a numeric filter control");
        }
    }

    static List<RequestControl> fromDefinition(com.hotvect.api.algodefinition.AlgorithmDefinition definition) {
        JsonNode demo = definition.rawAlgorithmDefinition().get("demo");
        if (demo == null) return List.of();
        requireFields(demo, Set.of("request_controls"), "demo");
        return parseAll(demo.get("request_controls"));
    }

    /** Parses the {@code request_controls} array; an absent field declares no controls. */
    static List<RequestControl> parseAll(JsonNode node) {
        if (node == null) {
            return List.of();
        }
        if (!node.isArray()) {
            throw new IllegalArgumentException("request_controls must be an array");
        }
        List<RequestControl> controls = new ArrayList<>();
        Set<String> ids = new HashSet<>();
        Set<String> pointers = new HashSet<>();
        for (JsonNode element : node) {
            RequestControl control = parse(element);
            if (!ids.add(control.id())) {
                throw new IllegalArgumentException("duplicate request control id: " + control.id());
            }
            if (!pointers.add(control.jsonPointer())) {
                throw new IllegalArgumentException("duplicate request control json_pointer: " + control.jsonPointer());
            }
            controls.add(control);
        }
        Set<String> upperControls = new HashSet<>();
        for (RequestControl lower : controls) {
            if (lower.range() == null) continue;
            RequestControl upper = controls.stream().filter(control ->
                    control.id().equals(lower.range().upperControlId())).findFirst().orElseThrow(() ->
                    new IllegalArgumentException("request control " + lower.id() + " names an unknown range upper control"));
            if (upper.range() != null || upper.type() != lower.type() || upper.scale() != lower.scale()
                    || upper.placement() != Placement.FILTER || !upperControls.add(upper.id())) {
                throw new IllegalArgumentException("request control " + lower.id()
                        + " range needs an unpaired upper filter with the same numeric type and scale");
            }
        }
        for (RequestControl source : controls) {
            for (String id : source.resetControls()) {
                RequestControl target = controls.stream().filter(control -> control.id().equals(id)).findFirst()
                        .orElseThrow(() -> new IllegalArgumentException(
                                "request control " + source.id() + " names unknown reset control " + id));
                boolean sourceView = source.placement() == Placement.FILTER || source.placement() == Placement.REFINEMENT;
                boolean targetView = target.placement() == Placement.FILTER || target.placement() == Placement.REFINEMENT;
                if (sourceView != targetView) {
                    throw new IllegalArgumentException("request control " + source.id()
                            + " reset control " + id + " must have the same scope");
                }
            }
        }
        return List.copyOf(controls);
    }

    private static RequestControl parse(JsonNode node) {
        requireFields(node, FIELDS, "request_controls entries");
        List<Option> options = new ArrayList<>();
        JsonNode optionsNode = node.get("options");
        if (optionsNode != null) {
            if (!optionsNode.isArray()) {
                throw new IllegalArgumentException("request control options must be an array of {value, label} objects");
            }
            for (JsonNode option : optionsNode) {
                requireFields(option, OPTION_FIELDS, "request control options");
                options.add(new Option(text(option.get("value"), "options[].value"), text(option.get("label"), "options[].label")));
            }
        }
        JsonNode scale = node.get("scale");
        if (scale != null && (!scale.canConvertToExactIntegral() || !scale.canConvertToInt())) {
            throw new IllegalArgumentException("request control scale must be a 32-bit integer");
        }
        RangeBinding range = null;
        if (node.has("range")) {
            JsonNode binding = node.get("range");
            requireFields(binding, Set.of("upper_control_id", "currency"), "request control range");
            range = new RangeBinding(text(binding.get("upper_control_id"), "range.upper_control_id"),
                    binding.has("currency") ? text(binding.get("currency"), "range.currency") : null);
        }
        List<String> resetControls = new ArrayList<>();
        if (node.has("reset_controls")) {
            JsonNode resets = node.get("reset_controls");
            if (!resets.isArray()) {
                throw new IllegalArgumentException("request control reset_controls must be an array of control ids");
            }
            for (JsonNode target : resets) resetControls.add(text(target, "reset_controls[]"));
        }
        return new RequestControl(
                text(node.get("id"), "id"),
                text(node.get("label"), "label"),
                enumValue(Type.class, text(node.get("type"), "type")),
                text(node.get("json_pointer"), "json_pointer"),
                options,
                scale == null ? 1 : scale.intValue(),
                enumValue(Placement.class, text(node.get("placement"), "placement")),
                range,
                resetControls,
                node.has("reset_value") ? text(node.get("reset_value"), "reset_value") : null,
                node.has("clear_value") ? text(node.get("clear_value"), "clear_value") : null);
    }

    private static void requireFields(JsonNode node, Set<String> allowed, String what) {
        if (!node.isObject()) {
            throw new IllegalArgumentException(what + " must be objects");
        }
        node.fieldNames().forEachRemaining(field -> {
            if (!allowed.contains(field)) {
                throw new IllegalArgumentException("unknown field in " + what + ": " + field);
            }
        });
    }

    private static String text(JsonNode node, String field) {
        if (node == null || !node.isTextual()) {
            throw new IllegalArgumentException("request control " + field + " must be a string");
        }
        return node.textValue();
    }

    private static <E extends Enum<E>> E enumValue(Class<E> type, String value) {
        for (E constant : type.getEnumConstants()) {
            if (constant.name().toLowerCase(Locale.ROOT).equals(value)) {
                return constant;
            }
        }
        throw new IllegalArgumentException("unknown request control " + type.getSimpleName().toLowerCase(Locale.ROOT)
                + ": " + value);
    }

    private static String requireNonBlank(String value, String field) {
        if (value == null || value.isBlank()) {
            throw new IllegalArgumentException("request control " + field + " must not be blank");
        }
        return value;
    }
}
