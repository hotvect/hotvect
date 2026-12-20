---
title: Generate runtime state
description: Turn source files into a versioned state artifact that Hotvect can package and load with an algorithm
tags: [state, parameters, workflow, java]
difficulty: intermediate
prerequisites:
  - Completed Build your first algorithm
  - Hotvect installed from source
  - JDK 21 and Maven available
related_docs:
  - ../first-algorithm/index.md
  - ../pipeline-stages/index.md
  - ../spark-state-generation/index.md
  - ../../reference/algorithm-definition/index.md
  - ../../concepts/dependencies-and-bindings/index.md
---

# Generate runtime state

State generation turns raw files into a compact, versioned resource that an algorithm can load at runtime. Typical
outputs are a lookup table, an ID mapping, aggregate counts, or a directory of fixed assets.

Use it when the offline work is a deterministic data build rather than model fitting. Use the normal
encode–train lifecycle when a trainer learns parameters from labelled examples. State generation is also useful as a
child component: a parent algorithm can depend on the generated object without knowing how its files were built.

```text
named source paths
    → SnapshotGenerator
    → generated file or directory
    → Hotvect parameter package
    → StateFactory
    → typed runtime object
```

The generator and runtime factory are two halves of one contract. The generator writes a format; the runtime factory
must read that exact format from the packaged parameters. Local runs use a parameter source directory; Hotvect creates
a ZIP only when parameters are cached, published, or explicitly requested as a package.

## The definition fields

| Field | Role |
| --- | --- |
| `snapshot_generator_factory_classname` | Use `SnapshotGeneratorFactory` with the file runner or `SparkSnapshotGeneratorFactory` with the Spark runner. |
| `generator_runtime` | Set to `"spark"` when the generators implement the Spark interfaces. Omit it for the file runner. |
| `algorithm_factory_classname` | Runtime `StateFactory` for the packaged state. |
| `source_data` | Named input channels. Each name becomes a key in the request's `Map<String, SourceData>` (the deprecated `StateGenerator` receives `List<File>`). |
| `state_output_filename` | **Deprecated.** Optional relative path below the algorithm's parameter-source directory used as the destination directory. Omit it: the destination is the algorithm's parameter-source directory. |

Both runners construct the declared factory with a public no-argument constructor. Use the file runner when
the generator opens local or mounted paths. Choose `generator_runtime: "spark"` for a generator that needs a
`SparkSession`, including one tested with file fixtures. The standalone commands dispatch from the effective
definition. [Generate state with Spark on Databricks](../spark-state-generation/index.md) shows how to implement a
Spark factory, configure the JAR task, and test it against a selected table partition.

Hotvect resolves the location and selected intervals of each `source_data` entry before it calls the generator.
The Java request exposes these through `com.hotvect.api.algodefinition.input.SourceData`.

- `Unpartitioned` identifies a static input. `Partitioned` supplies `partitionDuration()` and a list of partitions in ascending order of `start()`. Each interval ends at `endOf(partition)`, exclusively.
- For mounted files, `source.location()` is a `SourceLocation.File`. `source.root()` gives the mounted root and `partition.path()` gives the exact mounted directory selected for that interval. Legacy local definitions can resolve `data_prefix` below `--data-base-dir`.
- For a named table, `source.location()` is a `SourceLocation.Table`. Its `identifier()` is the SQL identifier, with any SQL quoting preserved. The generator opens that table in its job session and applies the supplied interval bounds using the table’s own time columns.

A `SnapshotGeneratorFactory` accepts only these two shapes. It rejects `number_of_days` and `lag_days`, including
definitions that mix them with v12 fields; `PatchGeneratorFactory` enforces the same restriction.
Incomplete v12 specifications also fail during input planning. Patch-only sources (`read_by="patch"`) omit `window`.
The deprecated `StateGenerator` still accepts legacy-only daily sources: each `dt=YYYY-MM-DD` directory is passed
as a `P1D` partition starting at that day's midnight UTC.

A source with only `uri` can accompany a windowed source in a scheduled generation. The planner waits for the
windowed inputs and passes the static input’s location to the generator. A declaration with `parameter_updates`
needs at least one windowed source. Static-only generation is available locally without `parameter_updates`.

`window` is the input history duration; `lag` is the gap between its end and the cutoff, not an arrival delay.
`partition_duration` is the duration of one input partition, independent of generation cadence. When migrating daily
sources at the same midnight cutoff, `number_of_days=N` becomes a `window` of N days, and `lag_days=L >= 1` becomes
a `lag` of L - 1 days, with `partition_duration=P1D`. For example, at `2000-10-20T00:00:00Z`, old `number_of_days=2,
lag_days=1` and new `window=P2D, lag=PT0S, partition_duration=P1D` both select October 18 and 19. Legacy zero lag
includes the cutoff day and has no equivalent nonnegative backward lag at the same cutoff.

Hotvect constructs the generator factory reflectively, then calls:

```java
SnapshotGenerator getGenerator(AlgorithmDefinition definition, ClassLoader classLoader)
```

The resulting generator implements `generate(SnapshotGenerationRequest request)`. The request contains the logical
target time (`trainingCutoffTime`), the named `SourceData` (`sources`), and the destination directory (`destinationDir`); all
paths are `java.nio.file.Path`. The destination is `destinationDir`, an existing empty directory (by default the algorithm's
parameter-source directory) that the generator fills with however many files it needs. The algorithm
definition passed to the factory carries the `source_data` windows; input provenance is recorded by Hotvect in the
parameter metadata and is not part of the request. A snapshot is generated from its committed
input window without loading predecessor state.

Existing generators that implement the deprecated `StateGeneratorFactory` and `StateGenerator`
(`apply(Map<String, List<File>> sourceFiles, File destination)`) still run unchanged in the pipeline and
`generate-snapshot`, receiving the mounted directories of each file source and the destination. A table source
requires the Spark runner. Legacy file generators also run through the legacy command:
`hv algorithm generate-state --source-path '{"records":["input.jsonl"]}' --dest-path state.txt`
(with the usual algorithm JAR/name options), which requires `StateGeneratorFactory`.
The generator owns payload traversal and format; Hotvect owns artifact metadata and packaging. Generator-specific
metadata may be null or immutable: Hotvect copies it before adding task metadata.

## Load snapshot and patch versions

The class named by `algorithm_factory_classname` defines the runtime lifecycle:

| State usage | Factory | Consumer access |
| --- | --- | --- |
| Private or shared complete snapshot | `StateFactory<S>` | Domain operations on `S extends Algorithm` |
| Shared snapshots, patches and historical replay | `ReplayableFeatureStateFactory<V>` | `ReplayableFeatureState<V>.forRequest(request)` |

An ordinary state factory implements `create(...)` and exposes its domain methods directly. It does not need a
request merely to access its loaded state. A replayable factory implements `ReplayableFeatureStateFactory<V>`
and returns plain read-only views. Hotvect supplies the `ReplayableFeatureState<V>` wrapper consumed by algorithms:

```java
public final class InventoryStateFactory implements ReplayableFeatureStateFactory<InventoryView> {
    // Implement create(...) and createPatched(...) below.
}
```

Its two construction methods are:

```java
V create(
        AlgorithmParameterMetadata snapshotMetadata,
        ExecutionContext context,
        Optional<LocalStateStorage> storage,
        Map<String, InputStream> snapshotInputs,
        Optional<JsonNode> hyperparameters);

V createPatched(
        V previous,
        AlgorithmParameterMetadata previousMetadata,
        AlgorithmParameterMetadata targetMetadata,
        ExecutionContext context,
        Optional<LocalStateStorage> storage,
        Map<String, InputStream> patchInputs,
        Optional<JsonNode> hyperparameters);
```

Hotvect passes the artifact metadata into the factory and attaches that same metadata to its wrapper.
For a 10:00-to-11:00 patch, `previous` is the plain 10:00 view, `previousMetadata` describes that revision, and
`targetMetadata` describes the resulting 11:00 version. The factory returns only the new view; Hotvect constructs
the wrapper and its `AlgorithmInstance`.
Snapshot metadata is null when loading without a parameter package. Execution context controls resource choices,
such as realtime versus batch worker settings; the artifact determines the logical state.

`createPatched` must leave the previous state and its reachable values unchanged, even on failure. The returned state
must remain usable after the previous version is closed. Persistent immutable collections can share their unchanged
nodes; shared closeable resources need independent leases. Consume payload streams during the factory call: Hotvect
closes them on return. Release newly acquired resources if construction fails. Hotvect owns publication and closes
a view implementing standard `AutoCloseable` when its last graph or history owner releases it. Heap-only views
need no lifecycle interface.

Existing `NonCompositeStateFactory` implementations remain supported through its adapter to `StateFactory`.
New factories implement `create(...)` directly and do not need a deprecated `apply(...)` method.

For historical feature state, `V` is your read-only value or domain view and need not implement any Hotvect interface.
Online, Hotvect supplies a wrapper whose `forRequest(request)` returns the pinned view. During historical replay,
Hotvect supplies a wrapper that selects from the prepared views. Factories implement neither wrapper. See the
[feature-state contract](../../reference/java-api/index.md#state-dependencies-in-online-and-offline-execution).
Private dependencies require complete snapshot parameters. Composition preparation rejects replayable factories or
state contracts, `patch_generator_factory_classname`, and `parameter_updates.patch_interval` in private scope.
Supplying a patch as complete parameters also fails. Use shared scope for independently refreshed replayable state.
A shared replayable factory requires `parameter_updates.patch_interval`; patch configuration requires this factory.
These scope rules apply at the dependency declaration. A shared state's standalone producer can run as the root of
its own snapshot or patch generation job.

## Build a minimal state component

This synthetic component counts non-blank records. It is intentionally simple, but it exercises source resolution,
generation, packaging, and the runtime loading contract. The complete example was compiled and run through
`hv algorithm train --target parameters` with this Hotvect version.

Reuse the `pom.xml` from [Build your first algorithm](../first-algorithm/index.md) and create the source directories:

```bash
mkdir -p /tmp/hv-state-generation/src/main/java/org/example/state
mkdir -p /tmp/hv-state-generation/src/main/resources
cp /tmp/hv-first-algorithm/pom.xml /tmp/hv-state-generation/pom.xml
cd /tmp/hv-state-generation
```

Set `<hotvect.version>12.9.0</hotvect.version>` in that POM and change its artifact ID.
The existing `hotvect-api` and Jackson dependencies are sufficient.

```xml
<artifactId>record-count-state</artifactId>
```

Create `src/main/java/org/example/state/RecordCountState.java`:

```java
package org.example.state;

import com.hotvect.api.algorithms.Algorithm;

public record RecordCountState(long recordCount) implements Algorithm {}
```

Create `src/main/java/org/example/state/RecordCountStateGeneratorFactory.java`:

```java
package org.example.state;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.input.Unpartitioned;
import com.hotvect.api.algodefinition.state.SnapshotGenerator;
import com.hotvect.api.algodefinition.state.SnapshotGeneratorFactory;
import java.io.IOException;
import java.io.UncheckedIOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.stream.Stream;

public final class RecordCountStateGeneratorFactory implements SnapshotGeneratorFactory {
    @Override
    public SnapshotGenerator getGenerator(
            AlgorithmDefinition definition,
            ClassLoader classLoader) {
        return request -> {
            var destinationDir = request.destinationDir();
            if (!(request.sources().get("records") instanceof Unpartitioned records)) {
                throw new IllegalArgumentException("records must be a static source");
            }
            long recordCount = 0;
            try {
                try (Stream<Path> paths = Files.walk(records.root())) {
                    for (Path path : paths.filter(Files::isRegularFile).sorted().toList()) {
                        recordCount += countNonBlankLines(path);
                    }
                }
                Files.writeString(
                        destinationDir.resolve("record-count.txt"),
                        recordCount + System.lineSeparator(),
                        StandardCharsets.UTF_8);
            } catch (IOException error) {
                throw new UncheckedIOException(error);
            }

            Map<String, Object> metadata = new LinkedHashMap<>();
            metadata.put("record_count", recordCount);
            return metadata;
        };
    }

    private static long countNonBlankLines(Path path) throws IOException {
        try (Stream<String> lines = Files.lines(path, StandardCharsets.UTF_8)) {
            return lines.filter(line -> !line.isBlank()).count();
        }
    }
}
```

The `records` entry declares only `data_prefix`, so it arrives as `Unpartitioned` and the generator walks its root
directory. Sorting the paths makes the read order stable.

Create `src/main/java/org/example/state/RecordCountStateFactory.java`:

```java
package org.example.state;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.state.StateFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.execution.ExecutionContext;
import java.io.IOException;
import java.io.InputStream;
import java.io.UncheckedIOException;
import java.nio.charset.StandardCharsets;
import java.util.Map;
import java.util.Objects;
import java.util.Optional;

public final class RecordCountStateFactory
        implements StateFactory<RecordCountState> {
    @Override
    public RecordCountState create(
            AlgorithmParameterMetadata snapshotMetadata,
            ExecutionContext context,
            Optional<LocalStateStorage> storage,
            Map<String, InputStream> snapshotInputs,
            Optional<JsonNode> hyperparameters) {
        InputStream input = Objects.requireNonNull(
                snapshotInputs.get("record-count.txt"),
                "Missing record-count.txt");
        try (input) {
            String value = new String(input.readAllBytes(), StandardCharsets.UTF_8).trim();
            return new RecordCountState(Long.parseLong(value));
        } catch (IOException error) {
            throw new UncheckedIOException(error);
        }
    }
}
```

The input-map key is the generated path relative to this algorithm's directory in the parameter source or ZIP package.

Create `src/main/resources/example-record-count-state-algorithm-definition.json`:

```json
{
  "algorithm_name": "example-record-count-state",
  "algorithm_version": "1.0.0",
  "algorithm_factory_classname": "org.example.state.RecordCountStateFactory",
  "snapshot_generator_factory_classname": "org.example.state.RecordCountStateGeneratorFactory",
  "source_data": {
    "records": {
      "data_prefix": "record-source"
    }
  }
}
```

The resource name must be `<algorithm_name>-algorithm-definition.json`.

## Generate and package it

Create neutral input data below the declared prefix:

```bash
mkdir -p data/record-source
printf 'alpha\nbeta\n\n' > data/record-source/records-a.txt
printf 'gamma\n' > data/record-source/records-b.txt
```

Build the algorithm package and request the parameter package in a fresh output directory.

```bash
mvn package
state_output=$(mktemp -d)

hv algorithm train \
  --algorithm-name example-record-count-state \
  --algorithm-jar target/record-count-state-1.0.0.jar \
  --data-base-dir data \
  --output-base-dir "$state_output" \
  --training-cutoff-time 2000-01-02T00:00:00Z \
  --target parameters
```

The parameter ID includes a fresh run suffix. Inspect the single ZIP from this invocation.

```bash
unzip -l "$state_output"/example-record-count-state@1.0.0/*/*.parameters.zip
unzip -p "$state_output"/example-record-count-state@1.0.0/*/*.parameters.zip \
  example-record-count-state/record-count.txt
```

The final command prints:

```text
3
```

Hotvect resolved `data/record-source`, passed it under the `records` channel, generated
`record-count.txt`, wrote generator metadata, and assembled the state, `algorithm-parameters.json`, and the
generator report `generate-state-metadata.json` under the algorithm's directory. Because this command uses
`--target parameters`, it also materialized that source as a ZIP. A state component skips encode, train, predict,
evaluation, and performance testing; its lifecycle result is the generated state and, when requested, its package.

Everything the generator writes under the destination directory becomes part of the parameter source recursively; the
runtime factory reads those files by their path relative to that directory. `state_output_filename` is deprecated and
logs a warning when set. When a state component is prepared as a dependency, it
writes directly into the top-level source; the child does not need an intermediate ZIP.

## Run only the generator

Use `hv algorithm generate-snapshot` with a JSON request to test generation without source resolution or packaging.
For a file-backed generator, `request.json` gives the local source directory as `root`. Replace the example path with the absolute path on the worker.

```json
{
  "training_cutoff_time": "2000-01-08T00:00:00Z",
  "sources": {"records": {"root": "/data/record-source"}},
  "destination_dir": "scratch/state"
}
```

For a partitioned input, add `partition_duration` and `partitions`. The worker passes each selected start time.
Mounted files also carry their exact paths. The standalone file runner accepts `events`. The Spark job entry point accepts the named table `offers`.
Both are examples of entries in the request’s `sources` object.

```json
{
  "events": {
    "root": "/data/events",
    "partition_duration": "PT5M",
    "partitions": [{"path": "/data/events/dt=2000-01-08/hour=10/minute=00", "start": "2000-01-08T10:00:00Z"}]
  },
  "offers": {
    "table": "catalog.shop.offers",
    "partition_duration": "PT15M",
    "partitions": [{"start": "2000-01-08T10:00:00Z"}]
  }
}
```

A source supplies exactly one of `root`, a local directory, or `table`, a SQL table identifier such as
`` catalog.`seasonal-offers` ``.

```bash
hv algorithm generate-snapshot \
  --algorithm-name example-record-count-state \
  --algorithm-jar target/record-count-state-1.0.0.jar \
  --request request.json \
  --metadata-path scratch/metadata
```

The request supplies the source map and destination directory. This command writes the generator payload and task metadata
only; it does not publish or create a parameter ZIP.

## Incremental patches

A `PatchGeneratorFactory` receives `PatchGenerationRequest`: `baseTrainingCutoffTime`, `trainingCutoffTime`,
`sources`, and `destinationDir`. The resolved `SourceData` values and output directory follow the snapshot API.
The generator writes only the patch payload. Hotvect owns metadata, publication, and patch ordering.

Configure `patch_generator_factory_classname` alongside the snapshot generator and
`parameter_updates.patch_interval`. Snapshot and patch commands both receive `sources` and `destination_dir` in
their JSON request; a patch additionally requires `base_training_cutoff_time < training_cutoff_time`. A `read_by` source is
included only in requests for the artifact type that reads it. Parameter metadata independently records the full
source locations and consumed partition labels in `inputs`.

For algorithms with `patch_interval`, snapshot and patch cutoffs must both align to that interval from the UTC
epoch. Hotvect rejects a manual snapshot at 00:10 with 15-minute patches; 00:15 is valid even when scheduled
snapshots run daily. This lets the newest snapshot join the same patch chain. Snapshot-only algorithms keep
their source-partition alignment rules.

Run `hv algorithm generate-patch --algorithm-jar state.jar --algorithm-name state --request patch.json`.
The command requires the patch SPI and rejects snapshot or legacy generators. Patch payloads cover their committed
`patch_window` (the patch interval by default), without loading a predecessor model into the generator.
Readers select history by algorithm name/version and logical cutoffs. They do not compare recorded definitions or
source locations, or reconstruct the producer's partition selection. A patch applies only to a state at its declared
base cutoff. For example, a snapshot at 10:00 and a patch from 10:15 to 10:30 leave a gap. Serving the 10:30
revision requires the missing 10:00 to 10:15 transition or a matching complete snapshot from which the target
can be reconstructed. A retained serving graph continues to serve its previous revision while preparation retries.
See [incremental shared state](../../whats-new/incremental-parameter-state/index.md) for offline selection and retention.

## Next

- [Generate state with Spark on Databricks](../spark-state-generation/index.md) walks through a table-backed state generator.
- [Schedule training from committed inputs](../training-preparation/index.md) covers generation cadence and publication.
- [Dependencies and bindings](../../concepts/dependencies-and-bindings/index.md) explains how a parent consumes a state component.
