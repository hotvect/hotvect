package com.hotvect.algorithmdemo;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.hotvect.serve.ContractViolationException;
import org.junit.jupiter.api.Test;
import java.util.List;
import static org.junit.jupiter.api.Assertions.*;

class RequestControlsTest {
    private static final ObjectMapper OM = new ObjectMapper();
    private static RequestControl control(String id, RequestControl.Type type, String pointer, int scale) {
        return new RequestControl(id, id, type, pointer, List.of(), scale, RequestControl.Placement.PRIMARY);
    }

    @Test
    void editsArrayElementsAndEscapedPointersWithoutChangingShapeAndProducesReplayablePatch() throws Exception {
        ObjectNode input = (ObjectNode) OM.readTree("""
                {"queries":[{"text":"old","language":"en"},{"text":"keep"}], "a/b":{"~query":"old"}}
                """);
        var controls = List.of(control("query", RequestControl.Type.TEXT, "/queries/0/text", 1),
                control("escaped", RequestControl.Type.TEXT, "/a~1b/~0query", 1));
        ObjectNode result = RequestControls.edit(input, controls, List.of("query=shoes", "escaped=boots"));
        assertEquals("old", input.at("/queries/0/text").asText());
        assertEquals("shoes", result.at("/example_json/queries/0/text").asText());
        assertEquals("en", result.at("/example_json/queries/0/language").asText());
        assertEquals("keep", result.at("/example_json/queries/1/text").asText());
        ObjectNode replayed = input.deepCopy();
        JsonInStringSupport.mergeOverride(replayed, (ObjectNode) result.get("edits"));
        assertEquals(result.get("example_json"), replayed);
        assertEquals("boots", result.at("/values/escaped").asText());
    }

    @Test
    void controlsInJsonStringsPreserveUneditedFieldsAndConvertDisplayUnitsExactly() throws Exception {
        ObjectNode input = OM.createObjectNode().put("payload", "{\"query\":\"old\",\"price\":null,\"keep\":1}");
        var controls = List.of(control("query", RequestControl.Type.TEXT, "/payload__json/query", 1),
                control("price", RequestControl.Type.INTEGER, "/payload__json/price", 100));
        ObjectNode result = RequestControls.edit(input, controls, List.of("query=shoes", "price=56.5"));
        ObjectNode replayed = input.deepCopy();
        JsonInStringSupport.mergeOverride(replayed, (ObjectNode) result.get("edits"));
        JsonInStringSupport.collapseVirtualJsonFields(replayed);
        assertEquals(OM.readTree("{\"query\":\"shoes\",\"price\":5650,\"keep\":1}"), OM.readTree(replayed.get("payload").asText()));
        assertThrows(ContractViolationException.class, () -> RequestControls.edit(input, controls, List.of("price=56.555")));
    }

    @Test
    void rangeEditsApplyBothBoundsBeforeValidationAndKeepTheirExistingJsonPaths() throws Exception {
        ObjectNode input = (ObjectNode) OM.readTree("{\"low\":2000,\"high\":5000,\"keep\":true}");
        var controls = RequestControl.parseAll(OM.readTree("""
                [{"id":"floor","label":"Range","type":"integer","json_pointer":"/low","scale":100,
                  "placement":"filter","range":{"upper_control_id":"ceiling"}},
                 {"id":"ceiling","label":"Maximum","type":"integer","json_pointer":"/high","scale":100,
                  "placement":"filter"}]
                """));
        var result = RequestControls.edit(input, controls, List.of("floor=60.25", "ceiling=80.5"));
        assertEquals(OM.createObjectNode().put("low", 6025L).put("high", 8050L).put("keep", true),
                result.get("example_json"));
        assertEquals(OM.createObjectNode().put("low", 6025L).put("high", 8050L), result.get("edits"));
        assertThrows(ContractViolationException.class,
                () -> RequestControls.edit(input, controls, List.of("floor=60.25")));
        var cleared = RequestControls.edit(input, controls, List.of("floor=", "ceiling="));
        assertEquals(OM.readTree("{\"low\":null,\"high\":null,\"keep\":true}"), cleared.get("example_json"));
    }

    @Test
    void parsesListsAndRejectsUnknownControlsInvalidValuesAndMissingArrayElements() throws Exception {
        ObjectNode input = (ObjectNode) OM.readTree("{\"categories\":[],\"sizes\":[],\"queries\":[\"first\"]}");
        var controls = List.of(control("categories", RequestControl.Type.INTEGER_LIST, "/categories", 1),
                control("sizes", RequestControl.Type.KEYED_STRING_LIST, "/sizes", 1));
        ObjectNode result = RequestControls.edit(input, controls,
                List.of("categories=[7,42]", "sizes=[{\"key\":\"shoes\",\"value\":[\"38\",\"39\"]},{\"key\":\"tops\",\"value\":[\"M\"]}]"));
        assertEquals(OM.readTree("[7,42]"), result.at("/values/categories"));
        assertEquals(OM.readTree("[{\"key\":\"shoes\",\"value\":[\"38\",\"39\"]},{\"key\":\"tops\",\"value\":[\"M\"]}]"), result.at("/values/sizes"));
        for (String invalid : List.of("categories=[7,\"x\"]", "categories=", "sizes=shoes", "sizes=[1]", "unknown=x", "no-equals")) {
            assertThrows(ContractViolationException.class, () -> RequestControls.edit(input, controls, List.of(invalid)));
        }
        ObjectNode punctuation = RequestControls.edit(input,
                List.of(control("values", RequestControl.Type.STRING_LIST, "/categories", 1)),
                List.of("values=[\"red, blue\",\"key:value\"]"));
        assertEquals("red, blue", punctuation.at("/values/values/0").asText());
        assertEquals("key:value", punctuation.at("/values/values/1").asText());
        assertThrows(ContractViolationException.class, () -> RequestControls.edit(input,
                List.of(control("query", RequestControl.Type.TEXT, "/queries/1", 1)), List.of("query=bad")));
        var select = new RequestControl("sort", "Sort", RequestControl.Type.SINGLE_SELECT, "/sort",
                List.of(new RequestControl.Option("RELEVANCE", "Relevance")), 1, RequestControl.Placement.PRIMARY);
        assertThrows(ContractViolationException.class, () -> RequestControls.edit(input, List.of(select), List.of("sort=bad")));
    }
    @Test
    void rejectsTrailingJsonInListInput() throws Exception {
        var input = OM.createObjectNode().set("values", OM.createArrayNode());
        var controls = List.of(control("values", RequestControl.Type.STRING_LIST, "/values", 1));
        for (String raw : List.of("values=[] []", "values=[] garbage", "values=[] true")) {
            assertThrows(ContractViolationException.class,
                    () -> RequestControls.edit((ObjectNode) input, controls, List.of(raw)), raw);
        }
    }

    @Test
    void acceptsDeclaredResetAndClearValuesWithoutMakingThemSelectableOptions() throws Exception {
        var controls = RequestControl.parseAll(OM.readTree("""
                [{"id":"choice","label":"Choice","type":"single_select","json_pointer":"/choice",
                  "placement":"filter","options":[{"value":"all","label":"All"},{"value":"one","label":"One"}],
                  "reset_value":"infer","clear_value":"none"}]
                """));
        var input = OM.createObjectNode().put("choice", "infer");
        assertEquals("infer", RequestControls.edit(input, controls, List.of()).at("/values/choice").asText());
        assertEquals("one", RequestControls.edit(input, controls, List.of("choice=one")).at("/values/choice").asText());
        assertEquals("none", RequestControls.edit(input, controls, List.of("choice=none")).at("/values/choice").asText());
        assertEquals("infer", RequestControls.assign(input.put("choice", "one"), controls,
                java.util.Map.of("choice", OM.getNodeFactory().textNode("infer"))).at("/values/choice").asText());
        assertThrows(ContractViolationException.class,
                () -> RequestControls.edit(input, controls, List.of("choice=other")));
    }

    @Test
    void nestedJsonStringControlsRoundTripThroughTheExecutionPatch() throws Exception {
        ObjectNode inner = OM.createObjectNode().put("query", "before").put("keep", 7);
        ObjectNode middle = OM.createObjectNode().put("inner", inner.toString()).put("keep", true);
        ObjectNode input = OM.createObjectNode().put("outer", middle.toString());
        var controls = List.of(control("query", RequestControl.Type.TEXT, "/outer__json/inner__json/query", 1));
        var result = RequestControls.edit(input, controls, List.of("query=after"));
        ObjectNode replayed = input.deepCopy();
        JsonInStringSupport.mergeOverride(replayed, (ObjectNode) result.get("edits"));
        JsonInStringSupport.collapseVirtualJsonFields(replayed);
        var outer = OM.readTree(replayed.path("outer").textValue());
        assertTrue(outer.path("keep").booleanValue());
        assertFalse(outer.has("inner__json"));
        assertEquals(OM.createObjectNode().put("query", "after").put("keep", 7),
                OM.readTree(outer.path("inner").textValue()));
    }

    @Test
    void editingRawJsonStringDoesNotRestoreItsOldVirtualView() throws Exception {
        ObjectNode input = OM.createObjectNode().put("payload", "{\"query\":\"before\"}");
        var result = RequestControls.edit(input,
                List.of(control("payload", RequestControl.Type.TEXT, "/payload", 1)),
                List.of("payload={\"query\":\"after\"}"));
        ObjectNode updated = (ObjectNode) result.get("example_json");
        JsonInStringSupport.collapseVirtualJsonFields(updated);
        assertEquals("after", OM.readTree(updated.path("payload").textValue()).path("query").textValue());
    }

}
