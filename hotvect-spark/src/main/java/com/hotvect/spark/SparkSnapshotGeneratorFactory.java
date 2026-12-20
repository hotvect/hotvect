package com.hotvect.spark;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.state.SnapshotGenerator;
import org.apache.spark.sql.SparkSession;

/** Creates a snapshot generator in the Spark driver's session. */
@FunctionalInterface
public interface SparkSnapshotGeneratorFactory {
    SnapshotGenerator getGenerator(AlgorithmDefinition definition, ClassLoader classLoader, SparkSession spark);
}
