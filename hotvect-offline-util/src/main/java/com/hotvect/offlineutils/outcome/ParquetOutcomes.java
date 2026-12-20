package com.hotvect.offlineutils.outcome;

import com.hotvect.api.algodefinition.outcome.*;
import org.apache.parquet.conf.PlainParquetConfiguration;
import org.apache.parquet.example.data.Group;
import org.apache.parquet.example.data.simple.SimpleGroupFactory;
import org.apache.parquet.hadoop.ParquetReader;
import org.apache.parquet.hadoop.api.ReadSupport;
import org.apache.parquet.hadoop.example.ExampleParquetWriter;
import org.apache.parquet.hadoop.example.GroupReadSupport;
import org.apache.parquet.io.LocalInputFile;
import org.apache.parquet.io.OutputFile;
import org.apache.parquet.io.api.Binary;
import org.apache.parquet.schema.MessageType;
import org.apache.parquet.schema.MessageTypeParser;
import java.io.IOException;
import java.nio.file.Path;
import java.util.*;
import java.util.function.Consumer;

final class ParquetOutcomes {
    private ParquetOutcomes() {}

    private static MessageType parquetSchema(OutcomeSchema<?> schema) {
        var definition = new StringBuilder("message outcome { optional binary dt (STRING); "
                + "required binary example_id (STRING); required binary action_id (STRING); ");
        for (var field : schema.fields()) {
            definition.append(field.nullable() ? "optional " : "required ");
            String primitive = switch (field.type()) {
                case STRING, STRING_LIST -> "binary %s (STRING);";
                case BYTES -> "binary %s;";
                case INT -> "int32 %s;";
                case LONG, LONG_LIST -> "int64 %s;";
                case FLOAT -> "float %s;";
                case DOUBLE, DOUBLE_LIST -> "double %s;";
                case BOOLEAN -> "boolean %s;";
            };
            if (isList(field.type())) {
                definition.append("group ").append(field.name()).append(" (LIST) { repeated group list { required ")
                        .append(primitive.formatted("element")).append(" } } ");
            } else {
                definition.append(primitive.formatted(field.name())).append(' ');
            }
        }
        return MessageTypeParser.parseMessageType(definition.append('}').toString());
    }

    private static boolean isList(OutcomeFieldType type) {
        return switch (type) {
            case STRING_LIST, LONG_LIST, DOUBLE_LIST -> true;
            default -> false;
        };
    }

    static <T> OutcomeFiles.Writer<T> writer(OutputFile file, OutcomeSchema<T> schema) throws IOException {
        var type = parquetSchema(schema);
        var groups = new SimpleGroupFactory(type);
        var writer = ExampleParquetWriter.builder(file)
                .withConf(new PlainParquetConfiguration()).withType(type).build();
        return new OutcomeFiles.Writer<>() {
            public void write(OutcomeRow<T> row) throws IOException {
                Group group = groups.newGroup().append("example_id", row.exampleId()).append("action_id", row.actionId());
                if (row.dt() != null) group.add("dt", row.dt());
                var values = schema.toValues(row.outcome());
                for (var field : schema.fields()) {
                    Object value = values.get(field.name());
                    if (value instanceof List<?> elements) {
                        Group list = group.addGroup(field.name());
                        for (Object element : elements) add(list.addGroup("list"), "element", field.type(), element);
                    } else if (value != null) {
                        add(group, field.name(), field.type(), value);
                    }
                }
                writer.write(group);
            }

            public void close() throws IOException { writer.close(); }
        };
    }

    private static void add(Group group, String name, OutcomeFieldType type, Object value) {
        switch (type) {
            case STRING, STRING_LIST -> group.add(name, (String) value);
            case BYTES -> group.add(name, Binary.fromConstantByteArray((byte[]) value));
            case INT -> group.add(name, (int) value);
            case LONG, LONG_LIST -> group.add(name, (long) value);
            case FLOAT -> group.add(name, (float) value);
            case DOUBLE, DOUBLE_LIST -> group.add(name, (double) value);
            case BOOLEAN -> group.add(name, (boolean) value);
        }
    }

    static <T> void read(Path file, OutcomeSchema<T> schema, Consumer<OutcomeRow<T>> consumer) throws IOException {
        var builder = new ParquetReader.Builder<Group>(new LocalInputFile(file), new PlainParquetConfiguration()) {
            @Override protected ReadSupport<Group> getReadSupport() { return new GroupReadSupport(); }
        };
        try (var reader = builder.build()) {
            Group group;
            while ((group = reader.read()) != null) {
                var values = new HashMap<String, Object>();
                for (var field : schema.fields()) {
                    if (group.getFieldRepetitionCount(field.name()) == 0) continue;
                    if (isList(field.type())) {
                        var list = group.getGroup(field.name(), 0);
                        var elements = new ArrayList<>();
                        for (int i = 0; i < list.getFieldRepetitionCount("list"); i++) {
                            elements.add(get(list.getGroup("list", i), "element", field.type()));
                        }
                        values.put(field.name(), elements);
                    } else {
                        values.put(field.name(), get(group, field.name(), field.type()));
                    }
                }
                consumer.accept(new OutcomeRow<>(group.getFieldRepetitionCount("dt") == 0 ? null : group.getString("dt", 0),
                        group.getString("example_id", 0), group.getString("action_id", 0), schema.fromValues(values)));
            }
        }
    }

    private static Object get(Group group, String name, OutcomeFieldType type) {
        return switch (type) {
            case STRING, STRING_LIST -> group.getString(name, 0);
            case BYTES -> group.getBinary(name, 0).getBytes();
            case INT -> group.getInteger(name, 0);
            case LONG, LONG_LIST -> group.getLong(name, 0);
            case FLOAT -> group.getFloat(name, 0);
            case DOUBLE, DOUBLE_LIST -> group.getDouble(name, 0);
            case BOOLEAN -> group.getBoolean(name, 0);
        };
    }
}
