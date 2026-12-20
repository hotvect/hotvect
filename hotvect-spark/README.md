# Spark state generation

`com.hotvect.spark.SparkStateGeneration` is a driver entry point for snapshot and patch generators that read Spark SQL tables. Build it with JDK 21 and `mvn -Pspark -pl hotvect-spark -am package`. The module compiles against Spark SQL 4.0.1 for Scala 2.13 with Maven scope `provided`.

Install the versioned `hotvect-spark-*-jar-with-dependencies.jar` assembly as a library on the JAR task. It bundles the Hotvect runtime. The cluster provides Spark and Scala. Algorithm projects compile against the thin `hotvect-spark` artifact with Maven scope `provided`.

For managed Databricks execution, configure named string job parameters and pass these JAR task arguments in order.

```text
{{job.parameters.operation}}
--algorithm-jar={{job.parameters.algorithm_jar}}
--algorithm-definition={{job.parameters.algorithm_definition}}
--request={{job.parameters.request}}
--metadata-path={{job.parameters.metadata_path}}
--additional-jars={{job.parameters.additional_jars}}
```

Hotvect stages the algorithm JAR, optional definition file, additional JARs and request under a per-attempt directory on the configured UC volume and starts the job through Jobs RunNow. Use a driver library controlled by the job owner. Give the submitting identity permission to run the job and stage inputs on its configured UC volume. The execution identity needs read access to the selected source data and write access to its output directory.

The adapter registers the selected algorithm JAR and every `--additional-jars` entry with the driver's `SparkSession.addArtifact`. Spark distributes those files to executors for algorithm-defined UDFs and closures. The compute must support JVM JAR tasks and this Spark API.

For direct use from a trusted driver, pass files readable from that driver. A Databricks Unity Catalog volume can supply those files.

```text
generate-snapshot
--algorithm-jar /Volumes/example_catalog/example_schema/example_volume/artifacts/example-state.jar
--algorithm-definition example-state
--request /Volumes/example_catalog/example_schema/example_volume/requests/snapshot.json
--metadata-path /Volumes/example_catalog/example_schema/example_volume/results/run-1/metadata
```

For a patch, use `generate-patch` and a patch request document. The arguments follow the JVM generation CLI. `--algorithm-definition` also accepts a file containing the complete effective algorithm definition, and `--additional-jars` accepts comma-separated driver-readable JARs. Each request selects the resolved table, logical partition starts, cutoff and payload destination. The algorithm writes the payload there. The task writes its generator metadata to `metadata.json` under `--metadata-path`, which defaults to `metadata`.

Declare the factory in the existing `snapshot_generator_factory_classname` or `patch_generator_factory_classname` field. In the algorithm JAR, implement `com.hotvect.spark.SparkSnapshotGeneratorFactory` or `com.hotvect.spark.SparkPatchGeneratorFactory`. Use a public no-argument constructor, and set `"generator_runtime": "spark"` in the definition. The runner passes the driver's session to the factory method.

```java
public final class OffersSnapshotFactory implements SparkSnapshotGeneratorFactory {
    @Override
    public SnapshotGenerator getGenerator(AlgorithmDefinition definition, ClassLoader classLoader, SparkSession spark) {
        return request -> writeSnapshot(spark, request);
    }
}
```

Compile the algorithm against `hotvect-spark` and Spark SQL with Maven scope `provided`. The usual `hv algorithm generate-snapshot` and `generate-patch` commands send these definitions to the managed job selected in the Hotvect configuration. Code already running in a driver can call `SparkStateGeneration.run(session, args)` with its session. The caller owns the session’s lifetime.

For a partitioned input, the algorithm can read its table and constrain its own SQL using the selected starts and duration.

```java
Partitioned input = (Partitioned) request.sources().get("offers");
SourceLocation.Table table = (SourceLocation.Table) input.location();
Dataset<Row> offers = spark.table(table.identifier());
```

Use the table's actual partition columns in the algorithm. For example, a table partitioned by UTC epoch seconds can select `offers.col("partition_start").isin(input.partitions().stream().map(p -> p.start().getEpochSecond()).toArray())`. Hotvect leaves column names, predicates and transformations to the algorithm.

## Workspace-file transport

When a UC output volume is unnecessary, configure:

```json
{
  "databricks": {
    "job_id": 123,
    "workspace_root": "/Workspace/Users/application-id/state-jobs"
  }
}
```

Configure exactly one of `volume_root` or `workspace_root`. For Workspace mode,
use `workspace_state.py` as the job's `spark_python_task`, with the same arguments
as above plus `--runner-jar` pointing at the versioned runner assembly. Do not
install that Workspace JAR as a cluster library. The bootstrap copies the runner,
algorithm, domain JARs and Workspace file inputs to driver-local scratch, invokes
`SparkStateGeneration.run` in the task's Spark session, and uploads a compressed
`result.zip` containing `output/` and `metadata/`. Hotvect retrieves that archive
and uses its ordinary parameter packaging/publication path.

The submitting identity needs permission to run the job and write the private
Workspace root; the execution identity needs access to those files and source
tables. The cluster must support Spark 4 / Scala 2.13 / Java 21 and the Databricks
SDK. Workspace files have a 500 MB per-file limit. Measure artifact/chain size;
the adapter surfaces upload failures without switching storage backends.
Keep attempt files until publication and journal reconciliation complete.

A scheduled state can declare only static `source_data` table URIs. Hotvect
synthesizes cutoff-aligned snapshot/patch opportunities; the generator must
check source progress before emitting output. Windowed inputs still require
their normal readiness checks.

For a generator that compares recomputed values against the actual published
base, set `"patch_requires_parameter_history": true`. Scheduled patches receive
the reserved file source `published_parameter_history`, localized from the
latest retained snapshot through the exact base cutoff. The generator should
use `ParameterStore.inspect` and `ParameterStore.resolve` to replay it and must
reject a missing base/chain. Snapshot requests do not receive history. This
option does not invent a predecessor for manually submitted patch requests;
direct callers must provide the history themselves.

## Outcome generation with Delta reuse

`com.hotvect.spark.SparkOutcomeGeneration` takes a fixed generator composition or a generator JAR and
definition. Use a Spark 4 driver with Delta 4, a writable Delta location and driver-readable algorithm artifacts.
The original predictions carry the test data's `dt`. Both the generator and reward function execute on the driver.
Spark joins the prediction keys to the relevant date partitions and streams the results to the driver.
On Databricks, a Unity Catalog volume can hold the input files, reuse table, scored predictions and metadata.
Use `/Volumes/<catalog>/<schema>/<volume>/...` paths accessible to the driver and Spark.
The runner writes its temporary Parquet and scored JSONL files through the driver mount. Spark reads those
files and commits the reusable outcomes to Delta.

```text
generate-outcome
--composition /path/to/generator.json
--domain-model-jar /path/to/domain.jar
--source /path/to/test-data
--predictions /path/to/predictions
--reuse-root /path/to/outcome-tables
--metadata-path /path/to/run-1/generation
```

Each generator name and version has an append-only Delta table under `--reuse-root`, partitioned by the
original `dt`. At lookup the driver pins a table version and selects missing `(dt, example_id, action_id)`
keys. If runs overlap, both can generate the same key. Future lookups choose the earliest `run_started_at`,
then `run_id`. Generation records its pinned snapshot and any new commit in `metadata.json`.
A generator exception or missing output commits the completed rows before failing the run. A retry can
reuse them. A driver process that disappears before the commit can leave calls to repeat.

With the default paths, each generation writes `metadata/run-<run-id>/generation/metadata.json` on the
driver. The CLI prints the full file path. Driver code can pass the returned `metadata_file` directly
to `--generation-metadata`. Each score pinned to that generation gets its own
`metadata/run-<run-id>/scoring/<score-id>/metadata.json`. Scoring the latest outcomes creates a new
run directory with `scoring/metadata.json`. To place these files on a Unity Catalog volume,
pass a separate `--metadata-path` for each command, as in the examples.

By default, `apply-reward` joins predictions to the latest Delta snapshot available when scoring starts.

```text
apply-reward
--composition /path/to/generator.json
--domain-model-jar /path/to/domain.jar
--reward-jar /path/to/predictor.jar
--reward-function example.GainFactory
--predictions /path/to/predictions
--reuse-root /path/to/outcome-tables
--dest /path/to/run-1/scored
--metadata-path /path/to/run-1/scoring
```

To rescore the exact outcomes from a generation, add `--generation-metadata /path/to/run-1/generation/metadata.json`.
This selects the original snapshot plus that run's additions, even if another run committed outcomes for
the same actions. To try a different reward, use the same generation metadata and a new destination.
Omit `--reward-jar` if the generator's JAR supplies the reward factory.
A date is required on every prediction, including empty results. In a driver application, call
`SparkOutcomeGeneration.run(session, args)` with the same arguments.
