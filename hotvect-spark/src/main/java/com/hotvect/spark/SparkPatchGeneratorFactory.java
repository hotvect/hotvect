package com.hotvect.spark;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.state.PatchGenerator;
import org.apache.spark.sql.SparkSession;

/** Creates a patch generator in the Spark driver's session. */
@FunctionalInterface
public interface SparkPatchGeneratorFactory {
    PatchGenerator getGenerator(AlgorithmDefinition definition, ClassLoader classLoader, SparkSession spark);
}
