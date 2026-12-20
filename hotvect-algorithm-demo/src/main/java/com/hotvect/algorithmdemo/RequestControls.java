package com.hotvect.algorithmdemo;

import com.fasterxml.jackson.core.JsonPointer;
import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.hotvect.serve.ContractViolationException;

import java.math.BigDecimal;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

/** The demo's single operator for control input parsing, validation and RFC 6901 edits. */
final class RequestControls {
    private static final ObjectMapper OM = new ObjectMapper()
            .enable(com.fasterxml.jackson.databind.DeserializationFeature.FAIL_ON_TRAILING_TOKENS);

    static ObjectNode edit(ObjectNode example, List<RequestControl> controls, List<String> edits) {
        Map<String, RequestControl> byId = byId(controls);
        List<Map.Entry<RequestControl, JsonNode>> writes = new ArrayList<>();
        for (String edit : edits) {
            int separator = edit == null ? -1 : edit.indexOf('=');
            if (separator < 0) throw invalid("Expected ID=VALUE for request control: " + edit);
            RequestControl control = control(byId, edit.substring(0, separator));
            writes.add(Map.entry(control, parse(control, edit.substring(separator + 1))));
        }
        return apply(example, controls, writes);
    }

    /** Applies control values given in stored request units, as Search suggestions assign them. */
    static ObjectNode assign(ObjectNode example, List<RequestControl> controls, Map<String, JsonNode> assignments) {
        Map<String, RequestControl> byId = byId(controls);
        List<Map.Entry<RequestControl, JsonNode>> writes = new ArrayList<>();
        assignments.forEach((id, value) ->
                writes.add(Map.entry(control(byId, id), value == null ? OM.nullNode() : value)));
        return apply(example, controls, writes);
    }

    private static Map<String, RequestControl> byId(List<RequestControl> controls) {
        Map<String, RequestControl> byId = new LinkedHashMap<>();
        controls.forEach(control -> byId.put(control.id(), control));
        return byId;
    }

    private static RequestControl control(Map<String, RequestControl> byId, String id) {
        RequestControl control = byId.get(id);
        if (control == null) throw invalid("Unknown request control: " + id);
        return control;
    }

    private static ObjectNode apply(
            ObjectNode example, List<RequestControl> controls, List<Map.Entry<RequestControl, JsonNode>> writes) {
        ObjectNode updated = example.deepCopy();
        JsonInStringSupport.injectVirtualJsonFields(updated);
        ObjectNode before = updated.deepCopy();
        writes.forEach(write -> write(updated, write.getKey().jsonPointer(), write.getValue()));
        ObjectNode values = OM.createObjectNode();
        for (RequestControl control : controls) {
            JsonPointer pointer = JsonPointer.compile(control.jsonPointer());
            JsonNode parent = updated.at(pointer.head());
            if (!parent.isObject() && !parent.isArray()) throw invalid("Missing control parent: " + pointer);
            JsonNode value = updated.at(pointer);
            if (value.isMissingNode()) value = OM.nullNode();
            validate(control, value);
            values.set(control.id(), value);
        }
        for (RequestControl control : controls) {
            if (control.range() == null) continue;
            JsonNode lower = values.get(control.id());
            JsonNode upper = values.get(control.range().upperControlId());
            if (!lower.isNull() && !upper.isNull() && lower.decimalValue().compareTo(upper.decimalValue()) > 0) {
                throw invalid(control.label() + " lower bound must not exceed its upper bound");
            }
        }
        ObjectNode result = OM.createObjectNode();
        result.set("example_json", updated);
        result.set("values", values);
        result.set("edits", changes(before, updated));
        return result;
    }

    private static JsonNode parse(RequestControl control, String raw) {
        try {
            return switch (control.type()) {
                case TEXT, SINGLE_SELECT -> OM.getNodeFactory().textNode(raw);
                case STRING_LIST, INTEGER_LIST, KEYED_STRING_LIST -> OM.readTree(raw);
                case NUMBER, INTEGER -> {
                    if (raw.isBlank()) yield OM.nullNode();
                    BigDecimal value = new BigDecimal(raw.trim()).multiply(BigDecimal.valueOf(control.scale()));
                    yield control.type() == RequestControl.Type.INTEGER
                            ? OM.getNodeFactory().numberNode(value.longValueExact())
                            : OM.getNodeFactory().numberNode(value);
                }
            };
        } catch (JsonProcessingException failure) {
            throw invalid(control.id() + " requires a JSON " + control.type().jsonName() + " value");
        } catch (NumberFormatException | ArithmeticException failure) {
            throw invalid(control.id() + " requires " + control.type().jsonName() + " after scale " + control.scale());
        }
    }

    private static void validate(RequestControl control, JsonNode value) {
        if (value == null) throw invalid(control.id() + " requires a JSON value");
        boolean valid = switch (control.type()) {
            case TEXT -> value.isTextual();
            case SINGLE_SELECT -> value.isTextual() && (value.textValue().equals(control.resetValue())
                    || value.textValue().equals(control.clearValue())
                    || control.options().stream().anyMatch(option -> option.value().equals(value.textValue())));
            case NUMBER -> value.isNull() || value.isNumber();
            case INTEGER -> value.isNull() || value.isIntegralNumber();
            case STRING_LIST, INTEGER_LIST -> {
                boolean all = value.isArray();
                for (JsonNode item : value) all &= control.type() == RequestControl.Type.STRING_LIST
                        ? item.isTextual() : item.isIntegralNumber();
                yield all;
            }
            case KEYED_STRING_LIST -> {
                boolean all = value.isArray();
                for (JsonNode entry : value) {
                    all &= entry.isObject() && entry.size() == 2 && entry.path("key").isTextual()
                            && entry.path("value").isArray();
                    for (JsonNode item : entry.path("value")) all &= item.isTextual();
                }
                yield all;
            }
        };
        if (!valid) throw invalid(control.jsonPointer() + " must hold " + control.type().jsonName());
    }

    private static void write(ObjectNode root, String path, JsonNode value) {
        JsonPointer pointer = JsonPointer.compile(path);
        JsonNode parent = root.at(pointer.head());
        JsonPointer leaf = pointer.last();
        if (parent instanceof ObjectNode object) {
            object.set(leaf.getMatchingProperty(), value);
            // A direct edit replaces the raw string; its earlier expanded view must not overwrite it.
            object.remove(leaf.getMatchingProperty() + "__json");
        } else if (parent instanceof ArrayNode array && leaf.getMatchingIndex() >= 0
                && leaf.getMatchingIndex() < array.size()) {
            array.set(leaf.getMatchingIndex(), value);
        } else {
            throw invalid("Control pointer must name an object member or existing array element: " + path);
        }
    }

    /** Object merge patch, replacing arrays as units so edits also round-trip through --set and shared URLs. */
    private static ObjectNode changes(ObjectNode before, ObjectNode after) {
        ObjectNode patch = OM.createObjectNode();
        after.properties().forEach(field -> {
            JsonNode previous = before.get(field.getKey());
            JsonNode value = field.getValue();
            if (value.equals(previous)) return;
            patch.set(field.getKey(), previous instanceof ObjectNode oldObject && value instanceof ObjectNode newObject
                    ? changes(oldObject, newObject) : value.deepCopy());
        });
        return patch;
    }

    private static ContractViolationException invalid(String message) {
        return new ContractViolationException(message, null);
    }
}
