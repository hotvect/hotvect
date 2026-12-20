---
title: Java API map
description: Curated entry points to Hotvect's public Java contracts and version-matched Javadocs
tags: [reference, java, api, factories, algorithms]
---

# Java API map

Hotvect's containing applications and algorithm JARs meet at `hotvect-api`. Keep that module runtime-owned and package
algorithm implementation modules in the algorithm JAR.

## Public modules

| Module | Use |
| --- | --- |
| `hotvect-api` | Stable host/algorithm contracts: shapes, data, factories, instances, execution context |
| `hotvect-core` | Algorithm-side feature transformation implementations and annotations |
| `hotvect-processor` | Compile-time generated transformer processor |
| `hotvect-catboost` | CatBoost transformer, encoding, training, and scoring integration |
| `hotvect-onnx` | ONNX feature types and ranking scorers; see [ONNX scoring](../onnx/index.md) |
| `hotvect-tensorflow` | TensorFlow generated feature types, JSON schema generation, and TFRecord encoding; inference is supplied by an algorithm-owned worker integration |
| Java `hotvect-python` | Managed Python worker runtime integration |
| `hotvect-online-util` | Dynamic online loading, algorithm repository, and ONNX native-model helpers |
| `hotvect-offline-util` | JVM offline tasks and command-line runner |
| `hotvect-spark` | Optional Spark module for snapshot and patch generators. See [state generation](../../guides/state-generation/index.md). |

## Algorithm contracts

| Contract | Purpose |
| --- | --- |
| `com.hotvect.api.algorithms.Algorithm` | Base lifecycle contract; algorithms are `AutoCloseable` |
| `Ranker`, `Scorer`, `BulkScorer` | Order or score caller-supplied candidates |
| `TopK`, `ThemedTopK`, `MultiThemedTopK` | Select actions, one named list, or ordered themes with one list each |
| `Search`, `InteractiveSearch` | Return results, eligible counts and filters. `InteractiveSearch` also suggests next requests. |
| `AlgorithmDefinition` | Declarative identity, factories, and configuration; it never owns constructed children |
| `AlgorithmInstance` | One constructed node value: definition, parameter metadata, instantiated algorithm, and declared `TypeToken` contract |
| `HyperparameterizedAlgorithmId` | Algorithm code and effective hyperparameter identity |
| `ParameterizedAlgorithmId` | One algorithm's code, hyperparameters, and parameters, excluding dependencies |
| `AlgorithmRuntimeId` | Parameterized algorithm identity plus recursively resolved child identities |
| `AlgorithmDependencies` | Typed access to each resolved singleton child algorithm through `only(...)` |
| `ExecutionContext` | Workload mode plus input semantic supplied to factories |
| `AlgorithmGraph` (`hotvect-online-util`) | Direct-load owner of graph topology, recursive identity, classloaders, and lifecycle |

The legacy `State` marker is deprecated for removal. State generation uses the definition's state-generator factory
and offline workflow rather than a new implementation of that marker.

### Invocation lifetime and parallel batches

Synchronous algorithm operations must finish all work using the algorithm or its dependencies before returning or
throwing. The containing application must wait for invocations to exit before closing their graph. This lets the
serving runtime retain a generation for the duration of each invocation, including failures during model replacement.

ONNX and CatBoost scorers use the same `JoinedTasks` utility for parallel batch execution. It preserves encounter
order and joins sibling work before propagating a failure. A failed request can therefore wait for a slow sibling;
native inference is not cancelled. Streaming scorers close their batch stream after its workers finish.

`StreamingRankingTransformer.prepareBatchStream` must return batches in request action order. Parallel consumption
requires read-only shared transformation state and stateless intermediate stream operations, as generated transformers
provide. Complete stateful operations such as sorting sequentially during preparation: JDK parallel stateful stages
can schedule work outside the scorer's joined tasks. Preparation and batch callbacks must also finish their own work
before returning or throwing.

## Factory contracts

`SimpleAlgorithmFactory` receives execution context, optional local-state storage, and algorithm configuration.
Non-composite parameterized factories additionally receive their dependency and parameter streams. Composite factories
additionally receive `AlgorithmDependencies`. `only(name)` requires one selected algorithm; `name` is always the
unversioned dependency key. Its return type is inferred from the factory code:

```java
BulkScorer<Query, Candidate> scorer = dependencies.only("candidate-scorer");
```

Callers that want dependency compatibility checks during composition can pass Guava's `TypeToken`, which preserves
the expected type arguments at the dynamic boundary:

```java
import com.google.common.reflect.TypeToken;

BulkScorer<Query, Candidate> scorer = dependencies.only(
        "candidate-scorer",
        new TypeToken<BulkScorer<Query, Candidate>>() {});
```

The typed lookup rejects incompatible algorithm interfaces and, when the dependency's contract for the requested
interface is fully resolved, incompatible generic arguments. Unresolved generic factory arguments are allowed without
verifying generic compatibility. This does not relax serving-root contract validation.

A slot-backed dependency declared `"optional": true` may be unbound. Read it with `optional(name, typeToken)`, which
returns an empty `Optional` when no algorithm is bound and otherwise performs the same type check as `only`:

```java
Optional<BulkScorer<Query, Candidate>> scorer = dependencies.optional(
        "candidate-scorer",
        new TypeToken<BulkScorer<Query, Candidate>>() {});
```

`AlgorithmDependencies` has no `Class`-argument lookup overload. The expected `TypeToken` must always be concrete,
including for non-generic algorithm types. Generated transformers require a concrete algorithm type for
each `@InjectAlgorithm` parameter and emit public `TypeToken` constants for their exact injected contracts. New
composite factories implement the single context- and local-storage-aware `create(...)` method shown above.

The runtime retains the deprecated published-v10 composite factory signatures so existing algorithm JARs whose
factories receive `Map<String, AlgorithmInstance<?>>` remain executable. That contract, like the Stage 2 runtime,
represents exactly one algorithm per dependency.

Common entry points include:

- `SimpleAlgorithmFactory` and `CompositeAlgorithmFactory`;
- `RankerFactory`, `CompositeRankerFactory`, and `BulkScorerFactory`;
- `RankingTransformerFactory` and `CompositeRankingTransformerFactory`;
- `StateFactory.create(...)` for complete snapshot state;
- `ReplayableFeatureStateFactory<V>` for shared snapshot/patch revisions with historical replay;
- `SnapshotGeneratorFactory` (the deprecated `StateGeneratorFactory` remains supported) and `PatchGeneratorFactory`;
- `LocalStateStorage`, for an opaque private directory allocated by a containing runtime;
- decoder, encoder, vectorizer, transformer, and reward-function factories.

State factories receive artifact metadata, execution context, optional local storage, payload streams and
hyperparameters. Patch construction also receives the previous plain view and its metadata, and must leave that view unchanged.
Both methods return a complete state; Hotvect attaches the supplied metadata and owns publication and retirement.
The deprecated `NonCompositeStateFactory` adapts existing factories to `StateFactory`; new implementations only
need `create(...)`, without the deprecated `apply(...)` method. See [state generation](../../guides/state-generation/index.md).

`LocalStateStorage.allocateDirectory()` transfers cleanup ownership to the caller. Delete an allocation when factory
construction fails, or from the returned algorithm's `close()` after successful construction. Hotvect always supplies
the lazy allocator. A direct factory uses the system temporary directory by default; containing runtimes derive it from
their scratch directory or set an explicit root.

## Data contracts

The API defines request, response, decision, example, and outcome types for ranking and TopK workflows. Containing
applications should adapt their domain objects at the boundary instead of leaking runner-specific JSON or file formats
into the algorithm interface.

Read [Ranking and prediction contracts](../ranking-and-prediction-contracts/index.md) for exact ordering, adapter,
tie-breaking, metadata, and batch-output rules. Read
[Feature-store integration](../../concepts/feature-store-integration/index.md) for the asynchronous capability and
partial-failure contract.

### State dependencies in online and offline execution

Shared feature-state dependencies that need historical selection expose `ReplayableFeatureState<V>`, where `V` is a read-only domain view, map, or other value.
`V` need not implement `Algorithm`. Consumers select once for the request, then pass that value through their
feature calculations:

```java
var inventory = dependencies.only("inventory", new TypeToken<ReplayableFeatureState<InventoryView>>() {});
return request -> {
    InventoryView view = inventory.forRequest(request);
    return rank(request, view);
};
```

Implement `ReplayableFeatureStateFactory<InventoryView>`. Its snapshot `create(...)` and patch
`createPatched(...)` methods return plain `InventoryView` objects. Patch construction receives the previous view
and its metadata alongside the target metadata. Developers do not implement `ReplayableFeatureState`. Hotvect
provides a wrapper that returns the pinned view online or selects from prepared views during historical replay.
Consumers request that interface with their concrete value type, so both execution paths use the same code.
A view owning resources can implement standard `AutoCloseable`; Hotvect closes it after its last owner releases it.

Ordinary snapshot state uses `StateFactory<S>` with `S extends Algorithm` and exposes its domain operations directly.
Private scope supports only this complete-snapshot lifecycle. Replayable factories and state contracts, patch generators,
and `patch_interval` require shared scope; unsupported combinations fail during composition preparation. See the
[state generation contracts](../../guides/state-generation/index.md#load-snapshot-and-patch-versions).

Historical selection tries, in order:

1. The retained logged parameter ID for this algorithm.
2. The exact training cutoff parsed from that ID.
3. The latest cutoff at or before `request.occurredAt() - assumed_delay`.

The third step requires a timestamp and rejects missing coverage: the selected cutoff must be less than one
`patch_interval` before the effective request time. The first two steps do not require a timestamp.
Malformed v12 parameter IDs are errors, not permission to estimate.

`Request.occurredAt()` is a nullable `Instant`, shared by ranking and TopK requests. An offline request can also carry
the recorded `AlgorithmRuntimeId` through nullable `OfflineRequest.recordedRuntimeId()`. This is the existing
recursive graph identity from `AlgorithmSelection.runtimeId()`, including models and feature states:

```java
var request = OfflineRankingRequest.ofAvailableActions(
        exampleId, shared, actions, loggedFeatureStoreResponses,
        additionalProperties, occurredAt, recordedRuntimeId);
```

Use `null` when no recorded identity is available. History finds its parameter ID by algorithm name and version
in this tree. Slot assignments remain with the replay router. Never substitute the worker's processing time for
the original request timestamp. Online execution returns its pinned view without requiring a timestamp.

History selection performs no artifact I/O or patch application. The selected value can be captured by lazy streams
and parallel tasks; there is no thread-local context to propagate. The owning graph keeps its revisions alive.
Consumers must not mutate or close borrowed values, or retain them beyond that graph's lifetime.

Generated transformers can select a view in an `@SharedFeature` using `SharedContext.request()` and inject that
plain value into candidate features. See [generated transformers](../generated-transformer-backends/index.md#select-feature-state-once-per-request).

## Javadocs

The Maven build attaches a Javadoc artifact for published Java modules. Use the Javadocs matching the exact Hotvect
version in the containing runtime or algorithm build. Do not use a newer API page as evidence that an older runtime
provides the same method.

For loading and module ownership, read [Algorithm JAR loading](../../concepts/jar-loading/index.md) and
[Version compatibility](../version-compatibility/index.md).
