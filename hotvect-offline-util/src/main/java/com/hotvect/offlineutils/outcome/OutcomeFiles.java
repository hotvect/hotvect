package com.hotvect.offlineutils.outcome;

import com.hotvect.api.algodefinition.outcome.OutcomeRow;
import com.hotvect.api.algodefinition.outcome.OutcomeSchema;
import java.io.Closeable;
import java.io.IOException;
import java.nio.file.Path;
import java.util.function.Consumer;

/** A file contains one typed outcome per example and action. Its suffix selects the storage format. */
public final class OutcomeFiles {
    private OutcomeFiles() {}

    public interface Writer<T> extends Closeable {
        void write(OutcomeRow<T> row) throws IOException;
    }

    public static <T> Writer<T> writer(Path file, OutcomeSchema<T> schema) throws IOException {
        return isParquet(file) ? parquetWriter(new org.apache.parquet.io.LocalOutputFile(file), schema) : TFRecordOutcomes.writer(file, schema);
    }

    /** Write a Parquet artifact on a driver-accessible distributed filesystem. */
    public static <T> Writer<T> parquetWriter(org.apache.parquet.io.OutputFile file, OutcomeSchema<T> schema)
            throws IOException {
        return ParquetOutcomes.writer(file, schema);
    }

    public static <T> void read(Path file, OutcomeSchema<T> schema, Consumer<OutcomeRow<T>> consumer)
            throws IOException {
        if (isParquet(file)) {
            ParquetOutcomes.read(file, schema, consumer);
        } else {
            TFRecordOutcomes.read(file, schema, consumer);
        }
    }

    private static boolean isParquet(Path file) {
        String name = file.getFileName().toString();
        if (name.endsWith(".parquet")) return true;
        if (name.endsWith(".tfrecord") || name.endsWith(".tfrecords")) return false;
        throw new IllegalArgumentException("Expected a .parquet, .tfrecord or .tfrecords outcome file: " + file);
    }
}
