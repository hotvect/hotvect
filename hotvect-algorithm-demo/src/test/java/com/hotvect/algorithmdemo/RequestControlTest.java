package com.hotvect.algorithmdemo;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.utils.AlgorithmDefinitionReader;
import org.junit.jupiter.api.Test;
import java.util.List;
import static org.junit.jupiter.api.Assertions.*;

class RequestControlTest {
    private final AlgorithmDefinitionReader reader = new AlgorithmDefinitionReader();
    @Test
    void parsesRequestControls() throws Exception {
        AlgorithmDefinition definition = reader.parse("""
                {"algorithm_name":"search", "algorithm_version":"1", "algorithm_factory_classname":"example.Search",
                 "demo":{"request_controls":[
                   {"id":"query", "label":"Query", "type":"text", "json_pointer":"/shared/query", "placement":"primary"},
                   {"id":"sort", "label":"Sort", "type":"single_select", "json_pointer":"/shared/sort",
                    "options":[{"value":"RELEVANCE","label":"Relevance"},{"value":"PRICE_ASC","label":"Price: low to high"}],
                    "placement":"advanced"},
                   {"id":"brands", "label":"Brand", "type":"string_list", "json_pointer":"/shared/brands",
                    "placement":"filter"},
                   {"id":"categories", "label":"Category", "type":"integer_list", "json_pointer":"/shared/categories",
                    "placement":"filter"},
                   {"id":"sizes", "label":"Size", "type":"keyed_string_list", "json_pointer":"/shared/sizes",
                    "placement":"filter"},
                   {"id":"min_price", "label":"Price from", "type":"integer", "json_pointer":"/shared/min_price",
                    "scale":100, "placement":"filter"}]}}
                """);

        assertEquals(
                List.of(
                        new RequestControl("query", "Query", RequestControl.Type.TEXT, "/shared/query",
                                List.of(), 1, RequestControl.Placement.PRIMARY),
                        new RequestControl("sort", "Sort", RequestControl.Type.SINGLE_SELECT, "/shared/sort",
                                List.of(new RequestControl.Option("RELEVANCE", "Relevance"),
                                        new RequestControl.Option("PRICE_ASC", "Price: low to high")),
                                1, RequestControl.Placement.ADVANCED),
                        new RequestControl("brands", "Brand", RequestControl.Type.STRING_LIST, "/shared/brands",
                                List.of(), 1, RequestControl.Placement.FILTER),
                        new RequestControl("categories", "Category", RequestControl.Type.INTEGER_LIST,
                                "/shared/categories", List.of(), 1, RequestControl.Placement.FILTER),
                        new RequestControl("sizes", "Size", RequestControl.Type.KEYED_STRING_LIST, "/shared/sizes",
                                List.of(), 1, RequestControl.Placement.FILTER),
                        new RequestControl("min_price", "Price from", RequestControl.Type.INTEGER, "/shared/min_price",
                                List.of(), 100, RequestControl.Placement.FILTER)),
                RequestControl.fromDefinition(definition));
    }

    @Test
    void rangePairsUseExplicitCompatibleUpperControls() throws Exception {
        var mapper = new com.fasterxml.jackson.databind.ObjectMapper();
        var definition = mapper.readTree("""
                [{"id":"floor", "label":"Price", "type":"integer", "json_pointer":"/low", "scale":100,
                  "placement":"filter", "range":{"upper_control_id":"ceiling", "currency":"EUR"}},
                 {"id":"ceiling", "label":"Maximum", "type":"integer", "json_pointer":"/high", "scale":100,
                  "placement":"filter"}]
                """);
        var controls = RequestControl.parseAll(definition);
        assertEquals(definition.get(0).get("range"),
                new DemoWorkflow("search", controls).toJson().at("/request_controls/0/range"));
        for (String invalid : List.of(
                definition.toString().replace("\"upper_control_id\":\"ceiling\"", "\"upper_control_id\":\"missing\""),
                definition.toString().replace("\"upper_control_id\":\"ceiling\"", "\"upper_control_id\":\"floor\""),
                definition.toString().replace("\"json_pointer\":\"/high\",\"scale\":100", "\"json_pointer\":\"/high\",\"scale\":1"),
                definition.toString().replace("\"id\":\"ceiling\",\"label\":\"Maximum\",\"type\":\"integer\"",
                        "\"id\":\"ceiling\",\"label\":\"Maximum\",\"type\":\"number\""))) {
            assertThrows(IllegalArgumentException.class, () -> RequestControl.parseAll(mapper.readTree(invalid)));
        }
    }

    @Test
    void resetControlsMustNameDistinctControlsInTheSameScope() throws Exception {
        var mapper = new com.fasterxml.jackson.databind.ObjectMapper();
        String controls = """
                [{"id":"choice","label":"Choice","type":"single_select","json_pointer":"/choice",
                  "placement":"filter","options":[{"value":"auto","label":"Automatic"}],
                  "reset_controls":["items"]},
                 {"id":"items","label":"Items","type":"string_list","json_pointer":"/items","placement":"filter"}]
                """;
        var parsed = RequestControl.parseAll(mapper.readTree(controls));
        assertEquals(List.of("items"), parsed.get(0).resetControls());
        assertEquals(mapper.readTree("[\"items\"]"),
                new DemoWorkflow("search", parsed).toJson().at("/request_controls/0/reset_controls"));
        for (String invalid : List.of(
                controls.replace("[\"items\"]", "[\"missing\"]"),
                controls.replace("[\"items\"]", "[\"choice\"]"),
                controls.replace("[\"items\"]", "[\"items\",\"items\"]"),
                controls.replace("[\"items\"]", "\"items\""),
                controls.replace("\"placement\":\"filter\"}]", "\"placement\":\"primary\"}]"))) {
            assertThrows(IllegalArgumentException.class, () -> RequestControl.parseAll(mapper.readTree(invalid)));
        }
    }

    @Test
    void singleSelectFilterCanDeclareInternalResetAndClearValues() throws Exception {
        var mapper = new com.fasterxml.jackson.databind.ObjectMapper();
        String controls = """
                [{"id":"choice","label":"Choice","type":"single_select","json_pointer":"/choice",
                  "placement":"filter","options":[{"value":"all","label":"All"},{"value":"one","label":"One"}],
                  "reset_value":"infer","clear_value":"none"}]
                """;
        var parsed = RequestControl.parseAll(mapper.readTree(controls));
        assertEquals("infer", parsed.getFirst().resetValue());
        assertEquals("infer", new DemoWorkflow("search", parsed).toJson()
                .at("/request_controls/0/reset_value").asText());
        assertEquals("none", new DemoWorkflow("search", parsed).toJson()
                .at("/request_controls/0/clear_value").asText());
        for (String invalid : List.of(
                controls.replace("\"reset_value\":\"infer\"", "\"reset_value\":\"\""),
                controls.replace("\"reset_value\":\"infer\"", "\"reset_value\":7"),
                controls.replace("\"clear_value\":\"none\"", "\"clear_value\":\"one\""),
                controls.replace("\"clear_value\":\"none\"", "\"clear_value\":\"\""),
                controls.replace("\"placement\":\"filter\"", "\"placement\":\"primary\""),
                controls.replace("\"type\":\"single_select\"", "\"type\":\"text\"")
                        .replace(",\"options\":[{\"value\":\"all\",\"label\":\"All\"},{\"value\":\"one\",\"label\":\"One\"}]", ""))) {
            assertThrows(IllegalArgumentException.class, () -> RequestControl.parseAll(mapper.readTree(invalid)));
        }
    }

    @Test
    void rejectsInvalidRequestControlsWhenLoadingTheDefinition() {
        String text = """
                {"id":"%s", "label":"Query", "type":"text", "json_pointer":"%s", "placement":"primary"}""";
        for (String controls : List.of(
                "{}",
                "[" + text.formatted("query", "shared/query") + "]",
                "[" + text.formatted("query", "/shared/query") + "," + text.formatted("query", "/shared/other") + "]",
                "[" + text.formatted("query", "/shared/query") + "," + text.formatted("other", "/shared/query") + "]",
                "[{\"id\":\"k\",\"label\":\"K\",\"type\":\"integer\",\"json_pointer\":\"/k\","
                        + "\"placement\":\"primary\",\"options\":[\"1\"]}]",
                "[{\"id\":\"m\",\"label\":\"M\",\"type\":\"single_select\",\"json_pointer\":\"/m\","
                        + "\"placement\":\"primary\"}]",
                "[{\"id\":\"k\",\"label\":\"K\",\"type\":\"slider\",\"json_pointer\":\"/k\","
                        + "\"placement\":\"primary\"}]",
                "[{\"id\":\"k\",\"label\":\"K\",\"type\":\"integer\",\"json_pointer\":\"/k\","
                        + "\"placement\":\"primary\",\"default\":10}]",
                "[{\"id\":\"m\",\"label\":\"M\",\"type\":\"single_select\",\"json_pointer\":\"/m\","
                        + "\"placement\":\"primary\",\"options\":[\"TERM\"]}]",
                "[{\"id\":\"m\",\"label\":\"M\",\"type\":\"single_select\",\"json_pointer\":\"/m\","
                        + "\"placement\":\"primary\",\"options\":[{\"value\":\"A\",\"label\":\"A\"},"
                        + "{\"value\":\"A\",\"label\":\"B\"}]}]",
                "[{\"id\":\"q\",\"label\":\"Q\",\"type\":\"text\",\"json_pointer\":\"/q\","
                        + "\"placement\":\"primary\",\"scale\":100}]",
                "[{\"id\":\"k\",\"label\":\"K\",\"type\":\"integer\",\"json_pointer\":\"/k\","
                        + "\"placement\":\"primary\",\"scale\":0}]",
                "[{\"id\":\"k\",\"label\":\"K\",\"type\":\"integer\",\"json_pointer\":\"/k\","
                        + "\"placement\":\"primary\",\"facet\":\"brand\"}]")) {
            IllegalArgumentException failure = assertThrows(IllegalArgumentException.class, () -> RequestControl.fromDefinition(reader.parse("""
                    {"algorithm_name":"search", "algorithm_version":"1",
                     "algorithm_factory_classname":"example.Search", "demo":{"request_controls":%s}}
                    """.formatted(controls))), controls);
            assertTrue(failure.getMessage().contains("request"), failure.getMessage());
        }
    }

    @Test
    void rejectsOverflowingScalesAndMalformedPointerEscapes() throws Exception {
        for (String scale : List.of("4294967297", "2147483648", "1.5", "null")) {
            var node = new com.fasterxml.jackson.databind.ObjectMapper().readTree("""
                    [{"id":"price", "label":"Price", "type":"integer", "json_pointer":"/price",
                      "placement":"primary", "scale":%s}]
                    """.formatted(scale));
            assertThrows(IllegalArgumentException.class, () -> RequestControl.parseAll(node), scale);
        }
        for (String pointer : List.of("/bad~", "/bad~2escape")) {
            assertThrows(IllegalArgumentException.class, () -> new RequestControl("q", "Query",
                    RequestControl.Type.TEXT, pointer, List.of(), 1, RequestControl.Placement.PRIMARY), pointer);
        }
    }

}
