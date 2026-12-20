package com.hotvect.api.algodefinition.state;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import java.io.File;
import java.lang.reflect.Method;
import java.lang.reflect.Modifier;
import java.util.Arrays;
import java.util.List;
import java.util.Map;
import java.util.function.BiFunction;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.assertArrayEquals;
import static org.junit.jupiter.api.Assertions.assertEquals;

/** Generators compiled against Hotvect 11.2.2 and earlier link against exactly these abstract methods. */
@SuppressWarnings("deprecation")
class LegacyStateGeneratorContractTest {

    @Test
    void stateGeneratorKeepsItsReleasedShape() throws Exception {
        assertArrayEquals(new Class<?>[]{BiFunction.class}, StateGenerator.class.getInterfaces());
        assertEquals(List.of(StateGenerator.class.getDeclaredMethod("apply", Map.class, File.class)),
                abstractMethods(StateGenerator.class));
        assertEquals(Map.class, StateGenerator.class.getDeclaredMethod("apply", Map.class, File.class).getReturnType());
    }

    @Test
    void stateGeneratorFactoryKeepsItsReleasedShape() throws Exception {
        Method getGenerator = StateGeneratorFactory.class.getDeclaredMethod(
                "getGenerator", AlgorithmDefinition.class, ClassLoader.class);
        assertEquals(0, StateGeneratorFactory.class.getInterfaces().length);
        assertEquals(List.of(getGenerator), abstractMethods(StateGeneratorFactory.class));
        assertEquals(StateGenerator.class, getGenerator.getReturnType());
    }

    private static List<Method> abstractMethods(Class<?> type) {
        return Arrays.stream(type.getDeclaredMethods())
                .filter(method -> Modifier.isAbstract(method.getModifiers()))
                .toList();
    }
}
