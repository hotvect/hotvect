package com.hotvect.offlineutils.outcome;

import com.hotvect.api.algodefinition.outcome.*;
import com.hotvect.tensorflow.TFRecordCodec;
import org.tensorflow.proto.Example;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import java.nio.channels.FileChannel;
import java.nio.file.Path;
import java.util.*;
import static org.junit.jupiter.api.Assertions.*;

class OutcomeFilesTest {
    @TempDir Path temp;
    record Value(String label, List<Long> longs, List<String> strings, List<Double> doubles) {}
    private static final double EXACT = Math.nextUp(1.0);
    private final OutcomeSchema<Value> schema = OutcomeSchema.<Value>builder()
            .stringField("label", true, Value::label).longListField("longs", true, Value::longs)
            .stringListField("strings", true, Value::strings).doubleListField("doubles", true, Value::doubles)
            .intField("i", false, v -> Integer.MIN_VALUE).longField("l", false, v -> Long.MAX_VALUE)
            .floatField("f", false, v -> -0.5f).doubleField("d", false, v -> EXACT)
            .booleanField("b", false, v -> false).bytesField("raw", false, v -> new byte[]{0, -1})
            .build(r -> {
                assertEquals(Integer.MIN_VALUE, r.getInt("i"));
                assertEquals(Long.MAX_VALUE, r.getLong("l"));
                assertEquals(-0.5f, r.getFloat("f"));
                assertEquals(EXACT, r.getDouble("d"));
                assertFalse(r.getBoolean("b"));
                assertArrayEquals(new byte[]{0, -1}, r.getBytes("raw"));
                return new Value(r.getString("label"), r.getLongList("longs"), r.getStringList("strings"),
                        r.getDoubleList("doubles"));
            });

    @ParameterizedTest @ValueSource(strings = {"parquet", "tfrecord"})
    void readsTypedValuesNullsAndEmptyLists(String format) throws Exception {
        var file = temp.resolve("outcomes." + format);
        List<OutcomeRow<Value>> expected = List.of(
                new OutcomeRow<>("2000-12-01", "e", "a", new Value("ß", List.of(Long.MIN_VALUE), List.of(""), List.of(EXACT))),
                new OutcomeRow<>(null, "e", "b", new Value(null, List.of(), null, List.of())),
                new OutcomeRow<>(null, "e", "c", new Value("", null, List.of(), null)));
        try (var out = OutcomeFiles.writer(file, schema)) {
            for (var row : expected) out.write(row);
        }
        var received = new ArrayList<OutcomeRow<Value>>();
        OutcomeFiles.read(file, schema, received::add);
        assertEquals(expected, received);
        if (format.equals("tfrecord")) {
            try (var channel = FileChannel.open(file)) {
                var nativeExample = Example.parseFrom(new TFRecordCodec().read(channel)).getFeatures();
                assertEquals("ß", nativeExample.getFeatureOrThrow("label").getBytesList().getValue(0).toStringUtf8());
            }
        }
    }
}
