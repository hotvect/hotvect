package com.hotvect.algorithmdemo;

import com.fasterxml.jackson.core.JsonPointer;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.hotvect.api.algorithms.InteractiveSearch;
import com.hotvect.api.algorithms.MultiThemedTopK;
import com.hotvect.api.algorithms.Ranker;
import com.hotvect.api.algorithms.Search;
import com.hotvect.api.algorithms.ThemedTopK;
import com.hotvect.api.algorithms.TopK;
import com.hotvect.api.data.topk.SearchFilter;
import com.hotvect.api.data.topk.SearchSuggestion;
import com.hotvect.serve.ContractViolationException;
import com.hotvect.serve.SelectedRuntime;

import java.util.ArrayList;
import java.util.HashMap;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;

/** A runtime's demo contract. Search filters may differ; primary and advanced controls stay shared. */
record DemoWorkflow(String algorithmType, List<RequestControl> requestControls) {
    private static final ObjectMapper OM = new ObjectMapper();

    static DemoWorkflow of(List<SelectedRuntime> runtimes) {
        DemoWorkflow workflow = null;
        for (SelectedRuntime runtime : runtimes) {
            DemoWorkflow candidate = of(runtime);
            if (workflow == null) {
                workflow = candidate;
            } else if (!workflow.algorithmType.equals(candidate.algorithmType)
                    || !workflow.sharedControls().equals(candidate.sharedControls())) {
                throw new IllegalArgumentException(
                        "Demo runtimes must share one algorithm type and shared request_controls; "
                                + runtime.identity().value() + " declares " + candidate + ", expected " + workflow);
            }
        }
        if (workflow == null) {
            throw new IllegalArgumentException("Demo requires at least one runtime");
        }
        return workflow;
    }

    static DemoWorkflow of(SelectedRuntime runtime) {
        return new DemoWorkflow(
                algorithmType(runtime.algorithmInstance().algorithm()),
                RequestControl.fromDefinition(runtime.algorithmInstance().algorithmDefinition()));
    }

    List<RequestControl> sharedControls() {
        return exposesFilters()
                ? requestControls.stream().filter(control -> !exposable(control)).toList()
                : requestControls;
    }

    List<RequestControl> filterControls() {
        return exposesFilters()
                ? requestControls.stream().filter(DemoWorkflow::exposable).toList()
                : List.of();
    }

    private boolean exposesFilters() {
        return "search".equals(algorithmType) || "interactive_search".equals(algorithmType);
    }

    static void validateSearchFilters(
            List<SearchFilter> filters, List<RequestControl> controls, ObjectNode example) {
        Map<String, RequestControl> controlsById = new HashMap<>();
        controls.forEach(control -> controlsById.put(control.id(), control));
        Map<String, String> rangeOwners = new HashMap<>();
        controls.stream().filter(control -> control.range() != null).forEach(control ->
                rangeOwners.put(control.range().upperControlId(), control.id()));
        Map<String, SearchFilter> filtersByControlId = new HashMap<>();
        for (SearchFilter filter : filters) {
            RequestControl control = controlsById.get(filter.controlId());
            if (control == null) {
                throw new IllegalArgumentException(
                        "Search response exposes undeclared request control " + filter.controlId());
            }
            if (!exposable(control)) {
                throw new IllegalArgumentException(
                        "Search response exposes " + control.placement().jsonName() + " control " + control.id()
                                + " as a filter");
            }
            if (rangeOwners.containsKey(control.id())) {
                throw new IllegalArgumentException("Search range must be exposed under its lower control "
                        + rangeOwners.get(control.id()) + ", not " + control.id());
            }
            if ((filter.range() != null) != (control.range() != null)) {
                throw new IllegalArgumentException("Search range " + control.id()
                        + " requires both a declared numeric pair and response range data");
            }
            if (control.placement() == RequestControl.Placement.REFINEMENT
                    && (!filter.groups().isEmpty() || filter.tree() != null)) {
                throw new IllegalArgumentException(
                        "Search refinement " + control.id() + " must be a flat list without groups or tree");
            }
            boolean list = switch (control.type()) {
                case STRING_LIST, INTEGER_LIST, KEYED_STRING_LIST -> true;
                case TEXT, SINGLE_SELECT, NUMBER, INTEGER -> false;
            };
            if (!list && !(filter.values().isEmpty() && filter.groups().isEmpty()
                    && (control.type() == RequestControl.Type.SINGLE_SELECT || filter.inferredValues().isEmpty()))) {
                throw new IllegalArgumentException(
                        "Search response provides selectable values for non-list control " + control.id());
            }
            if (control.type() == RequestControl.Type.SINGLE_SELECT
                    && (filter.inferredValues().size() > 1 || filter.inferredValues().stream().anyMatch(value ->
                            control.options().stream().noneMatch(option -> option.value().equals(value.value()))))) {
                throw new IllegalArgumentException("Search filter " + control.id()
                        + " inferred value must be one declared option");
            }
            if (filter.tree() != null) {
                if (control.type() != RequestControl.Type.STRING_LIST && control.type() != RequestControl.Type.INTEGER_LIST) {
                    throw new IllegalArgumentException("Search tree requires an ungrouped list control: " + control.id());
                }
                if (control.type() == RequestControl.Type.INTEGER_LIST) {
                    for (SearchFilter.Node node : filter.tree().nodes()) {
                        try {
                            Integer.parseInt(node.value());
                        } catch (NumberFormatException failure) {
                            throw new IllegalArgumentException("Search tree " + control.id()
                                    + " node is not an integer: " + node.value(), failure);
                        }
                    }
                }
            }
            if (control.type() == RequestControl.Type.KEYED_STRING_LIST) {
                if (!filter.values().isEmpty() && filter.groups().isEmpty()) {
                    throw new IllegalArgumentException(
                            "Search filter " + control.id() + " needs groups to key its keyed_string_list values");
                }
            } else if (filter.values().stream().map(SearchFilter.Value::value).distinct().count()
                    != filter.values().size()) {
                // Groups only section a flat list; its request value identifies the option on its own.
                throw new IllegalArgumentException("Search filter " + control.id() + " repeats a value across groups");
            }
            if (control.type() == RequestControl.Type.INTEGER_LIST) {
                var selectable = new java.util.ArrayList<>(filter.values());
                selectable.addAll(filter.inferredValues());
                for (SearchFilter.Value value : selectable) {
                    try {
                        Integer.parseInt(value.value());
                    } catch (NumberFormatException failure) {
                        throw new IllegalArgumentException(
                                "Search filter " + control.id() + " value is not an integer: " + value.value(),
                                failure);
                    }
                }
            }
            filtersByControlId.put(filter.controlId(), filter);
        }
        for (RequestControl control : controls) {
            if (!exposable(control)) continue;
            JsonNode value = example.at(JsonPointer.compile(control.jsonPointer()));
            boolean active = switch (control.type()) {
                case TEXT -> value.isTextual() && !value.textValue().isBlank();
                case SINGLE_SELECT -> !value.asText().equals(control.resetValue());
                case STRING_LIST, INTEGER_LIST -> value.isArray() && !value.isEmpty();
                case KEYED_STRING_LIST -> value.isArray() && !keyedSelections(value).isEmpty();
                case NUMBER, INTEGER -> !value.isMissingNode() && !value.isNull();
            };
            if (!active) continue;
            SearchFilter filter = filtersByControlId.get(rangeOwners.getOrDefault(control.id(), control.id()));
            if (filter == null) {
                throw new IllegalArgumentException(
                        "Search response omitted active filter control " + control.id());
            }
            if (control.type() == RequestControl.Type.STRING_LIST || control.type() == RequestControl.Type.INTEGER_LIST) {
                for (JsonNode selected : value) {
                    String selectedValue = selected.asText();
                    if (filter.values().stream().noneMatch(option -> option.value().equals(selectedValue))) {
                        throw new IllegalArgumentException("Search filter " + control.id()
                                + " omitted selected value " + selectedValue);
                    }
                    if (filter.tree() != null && filter.tree().nodes().stream()
                            .noneMatch(node -> node.value().equals(selectedValue))) {
                        throw new IllegalArgumentException("Search tree " + control.id()
                                + " omitted selected value " + selectedValue);
                    }
                }
            }
            if (control.type() == RequestControl.Type.KEYED_STRING_LIST) {
                for (List<String> selected : keyedSelections(value)) {
                    if (filter.values().stream().noneMatch(option -> selected.get(0).equals(option.group())
                            && selected.get(1).equals(option.value()))) {
                        throw new IllegalArgumentException("Search filter " + control.id()
                                + " omitted selected value " + selected.get(1) + " in group " + selected.get(0));
                    }
                }
            }
        }
    }

    /** Suggestions assign every primary and filter control, and each value must be valid for its control. */
    static void validateSearchSuggestions(
            List<SearchSuggestion> suggestions, List<RequestControl> controls, ObjectNode example) {
        Map<String, RequestControl> controlsById = new HashMap<>();
        controls.forEach(control -> controlsById.put(control.id(), control));
        for (SearchSuggestion suggestion : suggestions) {
            String name = "Interactive Search suggestion " + suggestion.label();
            Map<String, JsonNode> assignments = new LinkedHashMap<>();
            suggestion.assignments().forEach((id, value) -> {
                RequestControl control = controlsById.get(id);
                if (control == null) {
                    throw new IllegalArgumentException(name + " assigns undeclared request control " + id);
                }
                if (control.placement() == RequestControl.Placement.ADVANCED) {
                    throw new IllegalArgumentException(name + " assigns advanced control " + id);
                }
                assignments.put(id, OM.valueToTree(value));
            });
            List<String> missing = controls.stream()
                    .filter(control -> control.placement() != RequestControl.Placement.ADVANCED)
                    .map(RequestControl::id).filter(id -> !assignments.containsKey(id)).toList();
            if (!missing.isEmpty()) {
                throw new IllegalArgumentException(
                        name + " must assign every primary and filter control; missing " + missing);
            }
            try {
                RequestControls.assign(example, controls, assignments);
            } catch (ContractViolationException failure) {
                throw new IllegalArgumentException(name + " assigns an invalid value: " + failure.getMessage(), failure);
            }
        }
    }

    private static boolean exposable(RequestControl control) {
        return control.placement() == RequestControl.Placement.FILTER
                || control.placement() == RequestControl.Placement.REFINEMENT;
    }

    /** The {@code [key, value]} pairs selected in a {@code keyed_string_list} request value. */
    private static List<List<String>> keyedSelections(JsonNode entries) {
        List<List<String>> selected = new ArrayList<>();
        for (JsonNode entry : entries) {
            for (JsonNode value : entry.path("value")) {
                selected.add(List.of(entry.path("key").asText(), value.asText()));
            }
        }
        return selected;
    }

    static String algorithmType(Object algorithm) {
        if (algorithm instanceof MultiThemedTopK<?, ?>) {
            return "multi_themed_topk";
        }
        if (algorithm instanceof InteractiveSearch<?, ?>) {
            return "interactive_search";
        }
        if (algorithm instanceof Search<?, ?>) {
            return "search";
        }
        if (algorithm instanceof ThemedTopK<?, ?>) {
            return "themed_topk";
        }
        if (algorithm instanceof TopK<?, ?>) {
            return "topk";
        }
        if (algorithm instanceof Ranker<?, ?>) {
            return "ranker";
        }
        throw new IllegalArgumentException("Demo supports Ranker, TopK, ThemedTopK, MultiThemedTopK, Search and InteractiveSearch roots; got "
                + algorithm.getClass().getName());
    }

    ObjectNode toJson() {
        ObjectNode root = OM.createObjectNode();
        root.put("algorithm_type", algorithmType);
        ArrayNode controls = root.putArray("request_controls");
        for (RequestControl control : requestControls) {
            ObjectNode node = controls.addObject();
            node.put("id", control.id());
            node.put("label", control.label());
            node.put("type", control.type().jsonName());
            node.put("json_pointer", control.jsonPointer());
            if (control.type() == RequestControl.Type.SINGLE_SELECT) {
                ArrayNode options = node.putArray("options");
                control.options().forEach(option -> options.addObject()
                        .put("value", option.value()).put("label", option.label()));
                if (control.resetValue() != null) node.put("reset_value", control.resetValue());
                if (control.clearValue() != null) node.put("clear_value", control.clearValue());
            }
            if (control.type() == RequestControl.Type.NUMBER || control.type() == RequestControl.Type.INTEGER) {
                node.put("scale", control.scale());
            }
            if (control.range() != null) {
                ObjectNode range = node.putObject("range");
                range.put("upper_control_id", control.range().upperControlId());
                if (control.range().currency() != null) range.put("currency", control.range().currency());
            }
            if (!control.resetControls().isEmpty()) {
                ArrayNode resets = node.putArray("reset_controls");
                control.resetControls().forEach(resets::add);
            }
            node.put("placement", control.placement().jsonName());
        }
        return root;
    }
}
