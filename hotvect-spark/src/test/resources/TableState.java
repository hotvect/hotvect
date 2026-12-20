package fixture;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.input.Partitioned;
import com.hotvect.api.algodefinition.input.SourceLocation;
import com.hotvect.api.algodefinition.state.*;
import com.hotvect.spark.SparkPatchGeneratorFactory;
import com.hotvect.spark.SparkSnapshotGeneratorFactory;
import org.apache.spark.sql.SparkSession;

import java.io.UncheckedIOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Map;

public final class TableState {
    private final SparkSession session;

    public TableState(SparkSession session) {
        this.session = session;
    }

    public static final class Snapshot implements SparkSnapshotGeneratorFactory {
        @Override
        public SnapshotGenerator getGenerator(AlgorithmDefinition definition, ClassLoader loader, SparkSession session) {
            verifyLoader(loader);
            var state = new TableState(session);
            return request -> state.write((Partitioned) request.sources().get("offers"), request.destinationDir());
        }
    }

    public static final class Patch implements SparkPatchGeneratorFactory {
        @Override
        public PatchGenerator getGenerator(AlgorithmDefinition definition, ClassLoader loader, SparkSession session) {
            verifyLoader(loader);
            var state = new TableState(session);
            return request -> state.write((Partitioned) request.sources().get("offers"), request.destinationDir());
        }
    }

    private static void verifyLoader(ClassLoader loader) {
        if (loader != TableState.class.getClassLoader() || loader != Thread.currentThread().getContextClassLoader()) {
            throw new AssertionError("Expected the driver to invoke the independently packaged algorithm");
        }
    }

    public static final class Units implements org.apache.spark.sql.api.java.UDF1<Long, Long> {
        @Override public Long call(Long value) throws Exception {
            if (org.apache.spark.TaskContext.get() == null) throw new AssertionError("Expected an executor task");
            return ExecutorUnits.read(value);
        }
    }

    private Map<String, Object> write(Partitioned source, Path destination) {
        String identifier = ((SourceLocation.Table) source.location()).identifier();
        var offers = session.table(identifier);
        Object[] starts = source.partitions().stream().map(p -> p.start().getEpochSecond()).toArray();
        var units = org.apache.spark.sql.functions.udf(new Units(), org.apache.spark.sql.types.DataTypes.LongType);
        long sum = offers.filter(offers.col("partition_start").isin(starts))
                .agg(org.apache.spark.sql.functions.sum(units.apply(offers.col("units")))).first().getLong(0);
        try {
            Files.writeString(destination.resolve("stock.txt"), Long.toString(sum));
        } catch (java.io.IOException e) {
            throw new UncheckedIOException(e);
        }
        return Map.of("units", sum, "session", session.conf().get("hotvect.test.session"));
    }
}


// This class is packaged in a separate JAR supplied only through --additional-jars.
final class ExecutorUnits {
    static Long read(Long value) throws ClassNotFoundException {
        Class.forName(ExecutorUnits.class.getName(), false, Thread.currentThread().getContextClassLoader());
        return value;
    }
}
