package com.hotvect.offlineutils.outcome;

import com.google.protobuf.ByteString;
import com.hotvect.api.algodefinition.outcome.*;
import com.hotvect.tensorflow.TFRecordCodec;
import org.tensorflow.proto.*;
import java.io.IOException;
import java.nio.channels.FileChannel;
import java.nio.file.Path;
import java.nio.file.StandardOpenOption;
import java.util.*;
import java.util.function.Consumer;

final class TFRecordOutcomes {
    private TFRecordOutcomes() {}

    static <T> OutcomeFiles.Writer<T> writer(Path file, OutcomeSchema<T> schema) throws IOException {
        var channel = FileChannel.open(file, StandardOpenOption.CREATE_NEW, StandardOpenOption.WRITE);
        var codec = new TFRecordCodec();
        return new OutcomeFiles.Writer<>() {
            public void write(OutcomeRow<T> row) throws IOException {
                var features = Features.newBuilder();
                features.putFeature("example_id", string(row.exampleId()));
                features.putFeature("action_id", string(row.actionId()));
                if (row.dt() != null) features.putFeature("dt", string(row.dt()));
                var values = schema.toValues(row.outcome());
                for (var field : schema.fields()) {
                    Object value = values.get(field.name());
                    if (value != null) features.putFeature(field.name(), encode(field.type(), value));
                }
                codec.write(channel, Example.newBuilder().setFeatures(features).build().toByteArray());
            }

            public void close() throws IOException { channel.close(); }
        };
    }

    private static Feature string(String value) {
        return Feature.newBuilder().setBytesList(BytesList.newBuilder().addValue(ByteString.copyFromUtf8(value))).build();
    }

    private static Feature encode(OutcomeFieldType type, Object value) {
        var feature = Feature.newBuilder();
        switch (type) {
            case STRING, DOUBLE -> { return string(value.toString()); }
            case BYTES -> feature.getBytesListBuilder().addValue(ByteString.copyFrom((byte[]) value));
            case FLOAT -> feature.getFloatListBuilder().addValue((float) value);
            case INT, LONG -> feature.getInt64ListBuilder().addValue(((Number) value).longValue());
            case BOOLEAN -> feature.getInt64ListBuilder().addValue((boolean) value ? 1 : 0);
            case STRING_LIST, DOUBLE_LIST -> {
                var bytes = feature.getBytesListBuilder();
                for (Object element : (List<?>) value) bytes.addValue(ByteString.copyFromUtf8(element.toString()));
            }
            case LONG_LIST -> {
                var ints = feature.getInt64ListBuilder();
                for (Object element : (List<?>) value) ints.addValue((long) element);
            }
        }
        return feature.build();
    }

    static <T> void read(Path file, OutcomeSchema<T> schema, Consumer<OutcomeRow<T>> consumer) throws IOException {
        var codec = new TFRecordCodec();
        try (var channel = FileChannel.open(file)) {
            byte[] bytes;
            while ((bytes = codec.read(channel)) != null) {
                var features = Example.parseFrom(bytes).getFeatures();
                var values = new HashMap<String, Object>();
                for (var field : schema.fields()) {
                    var feature = features.getFeatureOrDefault(field.name(), null);
                    if (feature != null) values.put(field.name(), decode(field.type(), feature));
                }
                consumer.accept(new OutcomeRow<>(features.containsFeature("dt") ? text(features, "dt") : null,
                        text(features, "example_id"), text(features, "action_id"), schema.fromValues(values)));
            }
        }
    }

    private static String text(Features features, String name) {
        return (String) decode(OutcomeFieldType.STRING, features.getFeatureOrThrow(name));
    }

    private static Object decode(OutcomeFieldType type, Feature feature) {
        var bytes = feature.getBytesList().getValueList();
        var ints = feature.getInt64List().getValueList();
        return switch (type) {
            case STRING -> only(bytes).toStringUtf8();
            case BYTES -> only(bytes).toByteArray();
            case DOUBLE -> Double.parseDouble(only(bytes).toStringUtf8());
            case FLOAT -> only(feature.getFloatList().getValueList());
            case BOOLEAN -> switch (Math.toIntExact(only(ints))) {
                case 0 -> false;
                case 1 -> true;
                default -> throw new IllegalArgumentException("Invalid boolean outcome");
            };
            case INT -> Math.toIntExact(only(ints));
            case LONG -> only(ints);
            case LONG_LIST -> {
                if (!feature.hasInt64List()) throw new IllegalArgumentException("Expected int64_list");
                yield ints;
            }
            case STRING_LIST, DOUBLE_LIST -> {
                if (!feature.hasBytesList()) throw new IllegalArgumentException("Expected bytes_list");
                var strings = bytes.stream().map(ByteString::toStringUtf8);
                yield type == OutcomeFieldType.STRING_LIST ? strings.toList() : strings.map(Double::valueOf).toList();
            }
        };
    }

    private static <T> T only(List<T> values) {
        if (values.size() != 1) throw new IllegalArgumentException("Expected one scalar outcome value");
        return values.getFirst();
    }
}
