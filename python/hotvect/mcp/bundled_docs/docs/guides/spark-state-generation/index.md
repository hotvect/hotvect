---
title: Generate state with Spark on Databricks
description: Build a table-backed snapshot, configure a managed JAR task, and publish scheduled snapshots and patches
tags: [spark, databricks, state, scheduling]
---

# Generate state with Spark on Databricks

A Spark state generator reads a named table or volume files and writes the payload an algorithm's runtime factory
loads. You can run one request with `hv algorithm generate-snapshot` or `generate-patch`. The periodic training
tick can also select committed intervals, run the generator, and publish the result for other algorithms.

## Build the generator

This example counts the records in selected table partitions. It reuses the
[`RecordCountStateFactory` from the file example](../state-generation/index.md#build-a-minimal-state-component),
which reads a single integer from `record-count.txt`. In that algorithm project, use Hotvect 12.9.0 and add
`com.hotvect:hotvect-spark:12.9.0` and `org.apache.spark:spark-sql_2.13:4.0.1` as Maven dependencies,
both with scope `provided`. The job provides the Hotvect runner, Spark and Scala.

Create `src/main/java/org/example/state/TableCountSnapshotFactory.java`. Here the table has a `BIGINT` column
named `partition_start` containing the UTC epoch second at the start of each partition. Adapt the predicate to
the producer's actual columns. Hotvect supplies the selected intervals and the algorithm applies them.

```java
package org.example.state;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.input.Partitioned;
import com.hotvect.api.algodefinition.input.SourceLocation;
import com.hotvect.api.algodefinition.state.SnapshotGenerator;
import com.hotvect.spark.SparkSnapshotGeneratorFactory;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.nio.file.Files;
import java.util.Map;
import org.apache.spark.sql.SparkSession;

public final class TableCountSnapshotFactory implements SparkSnapshotGeneratorFactory {
    @Override
    public SnapshotGenerator getGenerator(AlgorithmDefinition definition, ClassLoader loader, SparkSession spark) {
        return request -> {
            var source = (Partitioned) request.sources().get("records");
            var table = (SourceLocation.Table) source.location();
            var rows = spark.table(table.identifier());
            Object[] starts = source.partitions().stream().map(p -> p.start().getEpochSecond()).toArray();
            long count = rows.filter(rows.col("partition_start").isin(starts)).count();
            try {
                Files.writeString(request.destinationDir().resolve("record-count.txt"), Long.toString(count));
            } catch (IOException error) {
                throw new UncheckedIOException(error);
            }
            return Map.of("record_count", count);
        };
    }
}
```

Save the definition as `src/main/resources/example-table-count-algorithm-definition.json` and run `mvn package`.
The `readiness` object is an example for a publication provider that accepts a `stream` name. The standalone
command below takes an explicit request. The periodic tick uses `source_data` and the readiness provider
to construct that request.

```json
{
  "hotvect_version": "12.9.0",
  "algorithm_name": "example-table-count",
  "algorithm_version": "1.0.0",
  "algorithm_factory_classname": "org.example.state.RecordCountStateFactory",
  "snapshot_generator_factory_classname": "org.example.state.TableCountSnapshotFactory",
  "generator_runtime": "spark",
  "source_data": {
    "records": {
      "uri": "table:example_catalog.example_schema.example_records",
      "window": "PT15M",
      "lag": "PT0S",
      "partition_duration": "PT15M",
      "readiness": {"stream": "example_records"}
    }
  },
  "parameter_updates": {"snapshot_interval": "PT15M"}
}
```

## Configure the managed job

1. From the Hotvect 12.9.0 source tree, build the runner with JDK 21 and
   `mvn -Pspark -pl hotvect-spark -am package`. Install
   `hotvect-spark/target/hotvect-spark-12.9.0-jar-with-dependencies.jar` as a library on a Databricks JAR task.
   Set its main class to `com.hotvect.spark.SparkStateGeneration`. Use compute compatible with Spark SQL 4.0.1,
   Scala 2.13, JVM JAR tasks and `SparkSession.addArtifact`. The runner uses that API to distribute algorithm
   classes, including UDFs and any additional JARs, to executors.
2. Give the submitting identity permission to run the job and stage and download files on its Unity Catalog
   volume. The execution identity must be able to read the algorithm and request files and selected sources, and
   write the payload and metadata on the volume.
3. Define the six named string job parameters below and give the JAR task these six argument strings in order.
   `additional_jars` can be an empty string.

```text
{{job.parameters.operation}}
--algorithm-jar={{job.parameters.algorithm_jar}}
--algorithm-definition={{job.parameters.algorithm_definition}}
--request={{job.parameters.request}}
--metadata-path={{job.parameters.metadata_path}}
--additional-jars={{job.parameters.additional_jars}}
```

On the submitting host, install the `databricks` extra for the matching Hotvect version and configure
Databricks SDK workspace credentials. Add the job ID and an absolute volume root to the Hotvect config.

```json
{
  "databricks": {
    "job_id": 12345,
    "volume_root": "/Volumes/example_catalog/example_schema/example_volume/state-jobs"
  }
}
```

## Run a single snapshot

Save the following as `snapshot.json`. At the 10:15 UTC cutoff the example reads the interval
`[10:00, 10:15)`. In the resolved request, `table` is the SQL identifier. A table partition carries its start
and inherits its duration from the source. A file partition also needs its selected directory in `path`.

```json
{
  "training_cutoff_time": "2000-01-08T10:15:00Z",
  "sources": {
    "records": {
      "table": "example_catalog.example_schema.example_records",
      "partition_duration": "PT15M",
      "partitions": [{"start": "2000-01-08T10:00:00Z"}]
    }
  },
  "destination_dir": "scratch/table-count/state"
}
```

```bash
hv --config-path config.json algorithm generate-snapshot \
  --algorithm-jar target/record-count-state-1.0.0.jar \
  --algorithm-name example-table-count \
  --request snapshot.json \
  --metadata-path scratch/table-count/report
cat scratch/table-count/state/record-count.txt
cat scratch/table-count/report/metadata.json
```

The command stages the request and JARs under `<volume_root>/runs/<job_id>/<attempt>/`, displays the run URL,
waits for completion and copies the generated files and report back to the caller. Existing `/Volumes/...` paths
and table identifiers pass through to the driver. For a local file fixture the submitter uploads the static root
or just the selected partition directories. Set driver JVM options on the Databricks job. Use fresh local output
and metadata directories for each request so files from a previous run cannot be mistaken for generated output.

## Publish state from the training tick

Register and activate the state algorithm in EMS. Configure the tick's `schedule`, `parameter_store`,
`databricks` and, for partitioned tables, the
[`input_readiness` provider](../../reference/config/index.md#input_readiness-optional).
Run `hv schedule training explain` and look for a `submit` action with `"backend": "databricks"` once the
input has been published. The periodic `hv schedule training tick` submits the job and records the attempt.
A later tick collects the payload and metadata, packages the parameter ZIP, publishes it to the S3 parameter
store and registers it in EMS. Reserve local scratch space on the tick host for both the payload and the ZIP.

The generator must produce one independently publishable state with no algorithm dependencies. A SageMaker
parent can consume it as a shared child after publication. For scheduled Spark inputs use `table:` or
`file:` locations. A volume-backed `file:` source can use an external readiness provider when the tick host
cannot inspect the volume's partition markers. The standalone commands return files to the caller. Periodic
ticks handle managed Spark publication and recovery. Manual training retry, backfill and initial training
cannot submit a Spark publication job.

For patches, implement `SparkPatchGeneratorFactory`, set `patch_generator_factory_classname` and
`parameter_updates.patch_interval`, and use a replayable state factory to load snapshots and apply the
payloads. A `generate-patch` request supplies both `base_training_cutoff_time` and `training_cutoff_time`.
The [snapshot and patch contract](../state-generation/index.md#incremental-patches) describes the input
windows and the runtime factory's ownership of each state version.
