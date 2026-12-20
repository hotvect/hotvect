package com.hotvect.api.algodefinition.outcome;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.utils.AlgorithmDefinitionReader;
import java.lang.reflect.Method;
import java.lang.reflect.Parameter;
import java.lang.reflect.Type;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.assertArrayEquals;
import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertNull;
import static org.junit.jupiter.api.Assertions.assertThrows;
import static org.junit.jupiter.api.Assertions.assertTrue;

class OutcomeContractTest {

    record SampleOutcome(
            int score,
            String note,
            double weight,
            boolean ok,
            byte[] payload,
            List<String> tags,
            List<Long> counts,
            List<Double> probs) {
    }

    private static final OutcomeSchema<SampleOutcome> SCHEMA = OutcomeSchema.<SampleOutcome>builder()
            .intField("score", false, SampleOutcome::score)
            .stringField("note", true, SampleOutcome::note)
            .doubleField("weight", false, SampleOutcome::weight)
            .booleanField("ok", false, SampleOutcome::ok)
            .bytesField("payload", true, SampleOutcome::payload)
            .stringListField("tags", true, SampleOutcome::tags)
            .longListField("counts", false, SampleOutcome::counts)
            .doubleListField("probs", true, SampleOutcome::probs)
            .build(r -> new SampleOutcome(
                    r.getInt("score"),
                    r.getString("note"),
                    r.getDouble("weight"),
                    r.getBoolean("ok"),
                    r.getBytes("payload"),
                    r.getStringList("tags"),
                    r.getLongList("counts"),
                    r.getDoubleList("probs")));

    @Test
    void schemaRoundTripsValuesAndValidatesNullabilityAndTypes() {
        SampleOutcome input = new SampleOutcome(
                3, null, 0.75, true, new byte[]{1, 2, 3}, List.of(), List.of(10L, 20L), List.of(0.1, 0.9));
        Map<String, Object> values = SCHEMA.toValues(input);
        SampleOutcome restored = SCHEMA.fromValues(values);

        assertEquals(3, restored.score());
        assertNull(restored.note());
        assertEquals(0.75, restored.weight());
        assertTrue(restored.ok());
        assertArrayEquals(new byte[]{1, 2, 3}, restored.payload());
        assertEquals(List.of(), restored.tags());
        assertEquals(List.of(10L, 20L), restored.counts());
        assertEquals(List.of(0.1, 0.9), restored.probs());

        assertThrows(IllegalArgumentException.class, () ->
                SCHEMA.fromValues(Map.of("weight", 1.0, "ok", true, "counts", List.of())));
        assertThrows(IllegalArgumentException.class, () ->
                SCHEMA.fromValues(Map.of("score", "bad", "weight", 1.0, "ok", true, "counts", List.of())));
    }

    @Test
    void fieldRejectsReservedAndInvalidNames() {
        for (String reserved : OutcomeField.RESERVED_NAMES) {
            assertThrows(IllegalArgumentException.class, () -> new OutcomeField(reserved, OutcomeFieldType.STRING, false));
        }
        assertThrows(IllegalArgumentException.class, () -> new OutcomeField("1bad", OutcomeFieldType.INT, false));
        assertThrows(IllegalArgumentException.class, () -> new OutcomeField("a-b", OutcomeFieldType.INT, false));
    }

    @Test
    void outcomeSpiContainsZeroJacksonTypesInSignatures() {
        List<Class<?>> spiTypes = List.of(
                OutcomeFieldType.class,
                OutcomeField.class,
                OutcomeRecord.class,
                OutcomeSchema.class,
                OutcomeRow.class,
                OutcomeGenerationItem.class,
                OutcomeSink.class,
                RequestDecoder.class,
                OutcomeGeneratorContext.class,
                OutcomeGenerator.class,
                OutcomeGeneratorFactory.class);
        for (Class<?> type : spiTypes) {
            for (Method method : type.getDeclaredMethods()) {
                assertNoJackson(method.getGenericReturnType());
                for (Parameter param : method.getParameters()) {
                    assertNoJackson(param.getParameterizedType());
                }
            }
        }
    }

    @Test
    void algorithmDefinitionReaderParsesOutcomeGeneratorDefinition() throws Exception {
        AlgorithmDefinitionReader reader = new AlgorithmDefinitionReader();
        AlgorithmDefinition def = reader.parse("""
                {
                  "algorithm_name": "test-outcome-gen",
                  "algorithm_version": "1",
                  "outcome_generator_factory_classname": "example.MyOutcomeGeneratorFactory",
                  "outcome_generator_parameters": {
                    "threshold": 0.5,
                    "labels": ["a", "b"],
                    "nested": {"enabled": true}
                  }
                }
                """);
        assertEquals("example.MyOutcomeGeneratorFactory", def.outcomeGeneratorFactoryName());
        assertNull(def.algorithmFactoryName());
        Map<String, Object> params = def.outcomeGeneratorParameters();
        assertEquals(0.5, params.get("threshold"));
        assertEquals(List.of("a", "b"), params.get("labels"));
        assertEquals(Map.of("enabled", true), params.get("nested"));

        assertThrows(IllegalArgumentException.class, () -> reader.parse("""
                {
                  "algorithm_name": "conflict",
                  "algorithm_version": "1",
                  "algorithm_factory_classname": "example.AlgoFactory",
                  "outcome_generator_factory_classname": "example.OutcomeFactory"
                }
                """));
    }

    private static void assertNoJackson(Type type) {
        String name = type.getTypeName();
        if (name.contains("jackson")) {
            throw new AssertionError("Public outcome SPI must not expose Jackson types: " + name);
        }
    }
}
