---
title: Dependencies and bindings
description: Distinguish Hotvect algorithm composition, injected values, data inputs, build dependencies, and runtime bindings
tags: [concepts, dependencies, composition, bindings, architecture]
---

# Dependencies and bindings

Hotvect uses “dependency” in several domains. Keeping them distinct is necessary when reasoning about composition,
training inputs, feature calculation, and runtime placement.

## Dependency vocabulary

| Kind | Declared or supplied through | Meaning |
| --- | --- | --- |
| Algorithm dependency | `dependencies` in the algorithm definition | A named child selection in the declared composition graph |
| Injected algorithm | `@InjectAlgorithm` or composite-factory `AlgorithmDependencies` | A typed child capability used by transformation or decision code |
| Feature dependency | `@Inject` and a feature namespace | One computed feature or intermediate value used by another computation |
| Data dependency | Train/test/state data specifications | Offline data required to prepare or evaluate an algorithm |
| Build dependency | Maven or Gradle | A library needed to compile or package the algorithm JAR |
| External runtime binding | Host-supplied `Algorithm` | An application object or proxy available to factories, also able to satisfy a declared dependency |

The offline guides cover whole jobs on SageMaker and [Spark state generation on Databricks](../../guides/spark-state-generation/index.md).
Placement of an individual dependency at serving time is a separate decision for the host.

## Declared child algorithms

An algorithm definition names children under `dependencies`. Hotvect resolves their definitions and parameter artifacts
recursively, then supplies instantiated children to composite factories by algorithm name. A useful composite definition
also makes its public shape and offline example contract visible:

```json
{
  "hotvect_version": "12.9.0",
  "algorithm_name": "example-ranker",
  "algorithm_version": "1.0.0",
  "dependencies": {
    "candidate-scorer": {}
  },
  "decoder_factory_classname": "org.example.ranking.ExampleRankingDecoderFactory",
  "reward_function_factory_classname": "org.example.ranking.ExampleRewardFunctionFactory",
  "algorithm_factory_classname": "org.example.ranking.ExampleRankerFactory",
  "test_data_spec": {
    "data_prefix": "ranking_examples"
  }
}
```

The dependency reference is an identifier, not a declared Java type. Its unversioned name is the key the composite
factory requests. That factory is where the parent states how the child is used:

```java
public final class ExampleRankerFactory
        implements CompositeRankerFactory<Query, Candidate> {
    @Override
    public Ranker<Query, Candidate> create(
            ExecutionContext executionContext,
            Optional<LocalStateStorage> localStateStorage,
            Optional<JsonNode> configuration,
            Map<String, InputStream> parameters,
            AlgorithmDependencies dependencies
    ) {
        BulkScorer<Query, Candidate> scorer = dependencies.only("candidate-scorer");
        return new BulkScoreGreedyRanker<>(scorer);
    }
}
```

Here the definition tells Hotvect to resolve and instantiate `candidate-scorer`; the `CompositeRankerFactory` tells
the reader and compiler that it must be a `BulkScorer<Query, Candidate>`. The parent owns the order in which it calls
children and any policy it applies around them. Add another declared child only when the factory explicitly consumes it.

`only(...)` returns the dependency's algorithm and infers its result type from the factory code.
To check dependency compatibility during composition, pass a concrete Guava `TypeToken`, for
example `dependencies.only("candidate-scorer", new TypeToken<BulkScorer<Query, Candidate>>() {})`.
This rejects the wrong algorithm interface and incompatible generic types when the dependency's contract for the
requested interface is fully resolved. Generic factory contracts such as `BulkScorer<SHARED, ACTION>` are allowed;
their unresolved type arguments are not verified. The expected `TypeToken` must still be concrete. Serving-root
registration retains its stricter requirement that the declared algorithm contract satisfy the registered type.

Private dependencies are the default and may be written as an array or object. They must use an unversioned name
because the immediate parent artifact supplies their definition:

```json
{"dependencies": ["private-encoder", "private-policy"]}
```

Shared dependencies require an exact independently registered version and permit no parent-specific override. Exact
selection allows multiple versions of the same algorithm name to coexist in an artifact set:

```json
{"dependencies": {"shared-normalizer@2.0.0": {"scope": "shared"}}}
```

Every reference to one shared `name@version` in a generation retains one runtime instance. Online refresh resolves
that exact EMS algorithm and the parameter EMS reports as its latest, recursively, even if it is not assigned to a slot.
Neither its code nor its parameters are sourced from parent bundles. With EMS 15.1.0 or later, latest means the greatest
`training_cutoff_time` (ties broken by bytewise parameter ID), so a late backfill of an older logical generation does not replace a
newer one.

A changed child parameter reconstructs affected parents with their unchanged model parameters, including through
other shared ancestors. In-flight requests keep the previous generation. Failed preparation leaves the healthy
generation active. A shared algorithm cannot contain a slot-backed dependency, even below a private child, because
its identity must not depend on a root-specific slot selection.

Offline execution preserves the same exact shared identity and scope. A fixed composition explicitly supplies the
child's own JAR and parameter artifact; an EMS snapshot records it in its required `algorithms` map. There is no
parent-bundle fallback or offline child override. Use a private dependency when code and parameters belong to the
parent. Independent registration/publication does not require a different physical JAR or a separate training job.

Slot-backed dependencies deliberately omit an algorithm version because EMS selects the actual algorithm. The
dependency key is also the EMS slot name; there is no separate alias. Stage 2 requires every selected variant to
supply exactly one algorithm:

```json
{"dependencies": {"candidate-scorers": {"scope": "slot"}}}
```

The runtime reads the EMS slot `candidate-scorers` and exposes its selected algorithm under the dependency key
`candidate-scorers`. The factory obtains it with `dependencies.only("candidate-scorers")`.

When a live root specifies an EMS project, all reachable slot dependencies use the same project. Shared
algorithm registrations still resolve by name and version. [Choose the EMS slot namespace](../../guides/connect-online-runtime-to-ems/index.md#choose-the-ems-slot-namespace)

Add `"optional": true` to declare a slot the algorithm can run without. The runtime then treats an EMS slot that does not
exist (HTTP 404), or a fixed-composition `slot_bindings` entry that is omitted, as unbound, and the factory receives an
empty result from `dependencies.optional(...)` instead of failing. Only a missing slot is tolerated: a bound slot is
still loaded and checked, other EMS failures still fail, and a required declaration of the same slot anywhere in the
graph keeps it required.

The factory-facing dependency names in these examples are `private-encoder`, `private-policy`, `shared-normalizer`, and
`candidate-scorers`; `@version` is never part of a factory dependency lookup. It fixes the shared algorithm's code
identity in both online and offline execution.

The dependency graph must be acyclic. A direct or indirect cycle cannot produce a finite construction or preparation
order; the current loaders do not provide a useful general cycle-resolution mechanism.

Use [Parent and child algorithms](../../guides/patterns/parent-child/index.md) for targeting, overrides, offline
preparation, and artifact inspection.

## Host-provided bindings

The containing application can supply named `Algorithm` bindings when it creates the serving runtime. Composite
algorithm, transformer and vectorizer factories receive these objects alongside their resolved algorithm dependencies,
through `AlgorithmDependencies`. This applies to modern `create(...)` and published legacy factories alike.

Host-only services such as a feature-store client do not need a `dependencies` entry or a packaged child definition.
A factory can request the client for ONLINE input and use request-embedded data for OFFLINE input. Declaring a
host-only service as a packaged child would instead require offline preparation to resolve that nonexistent artifact.

When a host binding matches a declared child, it satisfies that dependency directly; Hotvect does not load the
child's artifact. Packaged private/shared children and EMS slots still require their normal graph declarations.
Bindings are available to every root and shared dependency graph. Unused bindings do not need to be consumed and do
not become part of a shared algorithm's runtime identity.

A slot-backed dependency is selected by EMS and therefore cannot also have an application binding under the same
dependency key. The runtime rejects that collision instead of choosing one source.

The host owns the external object's transport, discovery, authentication, batching, retries, and resource lifecycle.
Hotvect does not close the binding with its constructed graph. It also does not generate a remote proxy or
declaratively place arbitrary children on other machines.

## Injected algorithms in generated transformers

For generated ranking transformers, `@InjectAlgorithm("dependency-name")` requests a typed algorithm dependency in a
feature method. Stage 2 accepts one concrete `Algorithm` type and requires the dependency to resolve exactly one
algorithm:

```java
@InjectAlgorithm("candidate-scorers") Policy policy
```

The parameter corresponds to `dependencies.only(name, typeToken)`. `typeToken` is always a concrete `TypeToken<X>`,
including when `X` is non-generic; `AlgorithmDependencies` has no `Class`-argument lookup overload. The processor
rejects maps, collections, wildcards, type variables, raw generic algorithms, and other non-concrete shapes. It adds an explicit typed
constructor argument and a public `ALGORITHM_DEPENDENCY_<DEPENDENCY_NAME>_TYPE` constant, where the dependency name
is converted to an uppercase Java identifier. Constants are allocated in dependency-name order; if two names convert
to the same identifier, later constants receive `_2`, `_3`, and so on before `_TYPE`. The composite factory supplies
that generated constant to `only(...)`, rather than recreating a token by hand.

This is different from `@Inject("feature-name")`, which refers to a feature or intermediate value in the computation
graph.

## Current placement and direction

Current Hotvect supports:

- child algorithms loaded into the application JVM;
- host-provided external objects or proxies bound by name;
- model inference delegated to managed local Python worker processes;
- whole offline jobs submitted to SageMaker.

Private children receive parameter streams from their own algorithm namespace in their parent graph's selected
parameter ZIP. A shared child receives its independently selected artifact; all parents in that generation use the
one constructed instance. Parents may record shared provenance, but cannot supply the child's parameter bytes.
Parameterless graphs can omit ZIPs entirely.

The architectural direction is to preserve the declared dependency graph as more implementations move to specialized
processes or services. That direction does not make distribution operationally invisible: serialization, batching,
latency, timeouts, failures, and resource limits must remain explicit and testable.

See [Runtime topologies](../../architecture/runtime-topologies/index.md) for the supported topology matrix.
