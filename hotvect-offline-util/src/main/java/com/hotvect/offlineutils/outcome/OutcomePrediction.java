package com.hotvect.offlineutils.outcome;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.util.*;
import java.util.function.Consumer;

/** The fields used for the outcome join. All other prediction data stays on the original row. */
public record OutcomePrediction(ObjectNode json, String exampleId, String dt) {
    private static final ObjectMapper MAPPER = new ObjectMapper();

    public static OutcomePrediction parse(String line) {
        try {
            ObjectNode json = MAPPER.readValue(line, ObjectNode.class);
            return new OutcomePrediction(json, id(json, "example_id"), json.hasNonNull("dt") ? id(json, "dt") : null);
        } catch (IOException ex) {
            throw new UncheckedIOException(ex);
        }
    }

    private static String id(JsonNode node, String name) {
        if (!node.path(name).isTextual() || node.get(name).textValue().isBlank()) {
            throw new IllegalArgumentException("Expected a non-empty string for " + name);
        }
        return node.get(name).textValue();
    }

    private void actions(Consumer<ObjectNode> consume) {
        if (json.has("themes")) {
            if (!json.get("themes").isArray()) throw new IllegalArgumentException("Expected themes array");
            for (var theme : json.get("themes")) results(theme, consume);
        } else {
            results(json, consume);
        }
    }

    private static void results(JsonNode group, Consumer<ObjectNode> consume) {
        if (!group.path("result").isArray()) throw new IllegalArgumentException("Expected prediction result array");
        for (var action : group.get("result")) consume.accept((ObjectNode) action);
    }

    public SortedSet<String> actionIds() {
        var ids = new TreeSet<String>();
        actions(action -> ids.add(id(action, "action_id")));
        return ids;
    }

    public String applyRewards(Map<String, Double> rewards) {
        actions(action -> {
            String actionId = id(action, "action_id");
            Double value = rewards.get(actionId);
            if (value == null) throw new IllegalStateException("Missing outcome for " + exampleId + ", " + actionId);
            action.put("reward", value);
        });
        return json.toString();
    }
}
