---
title: Connect an online runtime to EMS
description: Embed HotvectServingRuntime in an application-owned Java service
tags: [serving, integration, ems, online, java]
difficulty: advanced
prerequisites:
  - A deployed EMS endpoint exposing slot state
  - Read access to the registered algorithm and parameter artifacts
  - Writable scratch storage in the serving application
related_docs:
  - ../../components/ems-runtime-client/index.md
  - ../../components/experiment-management-service/index.md
  - ../application-integration/index.md
  - ../../architecture/online-runtime/index.md
---

# Connect an online runtime to EMS

`HotvectServingRuntime` owns the EMS client, runtime-wide graph refresh, local variant assignment, algorithm downloads,
request-scoped invocation, and loaded-algorithm lifecycle. The application owns its request schema, touchpoint routing,
assignment-key extraction, response mapping, event publication, and shutdown lifecycle.

Startup and each background refresh read the configured roots and their reachable dependency slots, prepare
the selected algorithms and activate the complete graph in memory. Inference uses that graph locally.

## Choose the EMS slot namespace

Pass the EMS service root to `.ems(...)`. The Java client builds these paths for each root and its dependency slots.

| Root declaration | Active-slot request |
| --- | --- |
| Omit `.project(...)` for an existing global slot | `GET /slots/{slot}/defaultVariantAndActiveExperiments` |
| Set `.project("example-preview")` on an EMS that exposes project slots | `GET /projects/example-preview/slots/{slot}/defaultVariantAndActiveExperiments` |

Two projects can each configure a slot named `catalog` in the same runtime. Give each a distinct application
touchpoint so callers can route to it. For example, these declarations can be passed to the same runtime builder.

```java
var type = new TypeToken<Ranker<CatalogShared, Article>>() {};
var baseline = ServingSlot.builder("catalog", type)
        .project("example-baseline").touchpoints(Set.of("catalog-baseline")).build();
var preview = ServingSlot.builder("catalog", type)
        .project("example-preview").touchpoints(Set.of("catalog-preview")).build();
```

Use bare slot names in the algorithm definition. If the preview root declares a `policy` dependency with
`"scope": "slot"`, the runtime reads `example-preview/policy`. A 404 there leaves the dependency unbound
when every reachable declaration that needs it sets `"optional": true`, even if a global `policy` exists.
A missing root or required dependency rejects the whole
refresh. A transport or decoding error also rejects it. A dependency with `"scope": "shared"` and an exact
`name@version` uses the common algorithm registration and parameter selection across projects.

When verifying a migration, invoke both touchpoints and inspect `execution.selection().rootSlot()` and
`execution.selection().assignments()`. The preview invocation reports `example-preview/catalog` and, when
bound, `example-preview/policy`. Global roots continue to report bare names. Projects must match
`[a-z0-9][a-z0-9_-]*`; pass the project and slot name to their separate builder methods.

## Check parameter compatibility

A parameterized variant in the active-slot response supplies both `latest_algorithm_parameter` and
`absolute_s3_algorithm_parameter_path`. A parameterless variant omits both. Shared algorithms use the global
`/algorithms/{name}/{version}` service paths in either namespace.

The Java reader accepts a complete archive from a pre-catalogue EMS on both the latest-parameter and
by-ID endpoints. It preserves the published ID, path and `training_cutoff_time` and treats the archive as
a snapshot when the response omits all three revision fields (`artifact_type`, `base_training_cutoff_time`,
`parameter_revisions`). A missing cutoff or incomplete revision metadata fails preparation.
To enable patch chains or bounded revision queries, use an EMS that implements the 15.2.0 revision catalogue.
Check support for the project slot endpoint separately when enabling `.project(...)`.

## Declare root slots

The application declares its root slots, accepted algorithm contracts, and touchpoints directly on the
runtime. Each root slot carries one complete, fully resolved Guava `TypeToken`, such as
`new TypeToken<Ranker<PdpShared, Article>>() {}`. The runtime validates the algorithm interface and every nested type
argument as one contract. Startup or refresh rejects an EMS candidate whose loaded root does not satisfy it.
Root-slot names use the same lower-case EMS grammar as dependency slots (`[a-z0-9-]+`), and each must route at least
one non-blank application touchpoint.

## Own the runtime with the application lifecycle

Build one runtime at application startup and close it on shutdown:

```java
import com.google.common.reflect.TypeToken;
import com.hotvect.api.algorithms.Ranker;
import com.hotvect.api.data.featurestore.FeatureStore;
import com.hotvect.onlineutils.serving.HotvectServingRuntime;
import com.hotvect.onlineutils.serving.ServingSlot;
import java.net.URI;
import java.nio.file.Path;
import java.time.Duration;
import java.time.Instant;
import java.util.Set;

HotvectServingRuntime runtime = HotvectServingRuntime.builder()
        .ems(URI.create("https://experiments.example.com"))
        .slot(ServingSlot.builder(
                        "pdp-ranking",
                        new TypeToken<Ranker<PdpShared, Article>>() {})
                .touchpoints(Set.of("pdp"))
                .build())
        .slot(ServingSlot.builder(
                        "catalog",
                        new TypeToken<Ranker<CatalogShared, Article>>() {})
                .touchpoints(Set.of("catalog"))
                .build())
        .scratchDirectory(Path.of("/var/run/application/hotvect-scratch"))
        .localStateRoot(Path.of("/var/lib/application/hotvect-state"))
        .refreshPeriod(Duration.ofMinutes(5))
        .tokenSupplier(tokenProvider::currentToken)
        .dependency("feature-store", FeatureStore.class, applicationFeatureStore)
        .build();
```

`build()` completes the initial slot reads and algorithm downloads before it returns. The optional named dependencies
are application-owned and remain open when the runtime closes. `dependency(...)` always receives the dependency's
contract: use a `Class` for a non-generic interface such as `FeatureStore`, or a concrete `TypeToken` when the
interface carries type arguments. `localStateRoot(...)` is optional; without it Hotvect uses
`scratchDirectory(...)/algorithm-state`. Scratch files remain under `scratchDirectory(...)`.

## Invoke and log

Invoke each configured application touchpoint locally with the request's stable assignment key:

```java
import com.hotvect.api.algorithms.Ranker;
import com.hotvect.api.data.ranking.RankingResponse;
import com.hotvect.onlineutils.serving.AlgorithmExecution;
import com.hotvect.onlineutils.serving.AlgorithmSelection;

AlgorithmExecution<RankingResponse<Article>> execution = runtime.invoke(
        "pdp",
        assignmentKey,
        request);

RankingResponse<Article> response = execution.result();
AlgorithmSelection selection = execution.selection();
```

The runtime selects and invokes the algorithm while keeping its immutable generation reachable for the complete call.
The algorithm is never returned as a caller-owned handle. The application publishes its own event schema;
`AlgorithmSelection` supplies the root slot, variant assignments, and algorithm identity.
Invocation uses immutable in-memory snapshots, so this path does not call EMS or artifact storage.

The general `TopKRequest` overload returns `TopKResponse` for `TopK`, `ThemedTopK`, `Search` and `InteractiveSearch` touchpoints.
Use `invokeThemedTopK(...)`, `invokeSearch(...)` or `invokeInteractiveSearch(...)` for a statically typed response.
Grouped `MultiThemedTopK` slots have a separate response and invocation method. See
[Invoke a grouped TopK slot](../application-integration/index.md#invoke-a-grouped-topk-slot).

## Monitor the active generation

A refresh that fails, or that returns a candidate violating a declared slot contract, is rejected and the previous
complete generation keeps serving. This is deliberate: a bad EMS state never partially replaces the live graph. The
cost is that the runtime can serve a frozen generation indefinitely while every request still succeeds.

```java
ServingRuntimeStatus status = runtime.status();

Duration activationAge = Duration.between(status.activatedAt(), Instant.now());
ServingRefreshFailure failure = status.lastFailure();
```

`status.generation()` and `status.activatedAt()` identify the locally active graph; `activationAge` is the signal to
alert on. `lastFailure()` reports the latest rejected complete candidate without exposing classloader, artifact, or
graph internals. Call `runtime.refreshNow()` only when an operator explicitly needs a complete refresh; it never
refreshes one slot in isolation.

The local activation boundary does not make EMS reads transactional: the runtime reads EMS slots independently while
constructing the candidate, then either publishes that entire candidate in this JVM or retains the previous one.

## Verification checklist

- every public touchpoint maps to exactly one declared slot;
- each slot declares the complete algorithm invocation type;
- the initial build loads default and active experiment artifacts before readiness;
- invocation for a fixed assignment key is stable and performs no control-plane call;
- runtime generation and activation age are monitored and alert before a frozen generation reaches production impact;
- the application event includes the selected identities;
- shutdown closes the runtime before application-owned dependencies close.
