---
title: Refresh shared parameter state without retraining its parents
description: Snapshots, patches, online refresh and offline replay of shared parameter state, since Hotvect 12.3.0
tags: [release-notes, parameters, serving, offline]
---

# Refresh shared parameter state without retraining its parents

Since 12.3.0. Builds on [training reuse](../training-reuse/index.md): private children remain owned by their parent,
and independently produced shared children require their own target and compatible publication.

## What is it?

A shared child can publish a complete daily parameter snapshot and intraday patches. Ready patch intervals can be
generated, published and registered concurrently from their committed inputs, even before earlier patches finish.
EMS selects the target revision by cutoff and then bytewise parameter ID. Online workers load a registered snapshot
and the connected patches needed to reach that exact target, rebuild affected parent graphs and activate them
atomically. S3 supplies the registered artifact bytes; an unregistered or newer S3 object cannot advance serving.
The parent model parameter does not change and is not retrained.

This requires the EMS 15.2.0 revision catalogue and the earlier cutoff migration. Registration carries
`artifact_type` (`snapshot` / `patch`) and
`base_training_cutoff_time` (patch only, strictly earlier than the target). It means publication succeeded, not that
all predecessors have finished. A completed patch awaiting EMS registration remains pending in tick recovery.

Java serving clients can read a complete parameter archive from pre-catalogue EMS by ID or latest selection.
An exact patch target and its predecessors use the revision catalogue.
[Connect the online runtime to EMS](../../guides/connect-online-runtime-to-ems/index.md).

Online serving can still load retained algorithms whose definitions carry `generator_factory_classname`:
it ignores that unused generation metadata and loads the existing parameter bytes. V12 generation requires
`snapshot_generator_factory_classname`; the old field is not a generation alias.

Offline batch runtimes use an exported EMS inventory or a conventional artifact directory. With EMS they load the
selected revision and its predecessors from its bootstrap snapshot, never a later revision. A training job localizes
retained history from the earliest retained snapshot through the last artifact before its latest input window end; a
logged exact selection can be arbitrarily stale, so storage retention bounds the start. The runtime loads that history
once and keeps immutable state versions in memory. Consumers call `ReplayableFeatureState<V>.forRequest(request)` once per row and keep the returned read-only value through
feature computation. Selection tries the exact logged `parameter_id`, then its exact training cutoff, then simulates
availability from request time using `parameter_updates.assumed_delay` (default: five minutes).
Only the timestamp estimate requires `Request.occurredAt()` and checks time coverage. The estimate is not a claim
of exact online replay; row lookup performs no S3 access or reconstruction.

For example, with fifteen-minute patches and a five-minute `assumed_delay`, a request at 10:18 UTC has an
estimated availability time of 10:13. With complete history, the runtime uses the 10:00 view. A request at
10:20 can use the 10:15 view. When the request records an available parameter ID for this child, that actual
selection takes precedence over the estimate. A gap of a full patch interval or more at the estimated time
causes replay to fail, which identifies the interval to recover before rerunning the job.

Offline batch (`BATCH`/`OFFLINE`) constructs history for request-time selection. Other contexts, including online
serving and `REALTIME`/`OFFLINE` performance tests, reconstruct one exact selected revision.

Shared scope is the identity contract: the same concrete child algorithm/version is used online and offline. Slots are
not used merely to signal that parameters changed, and parent parameter ZIPs do not bundle independently refreshed
shared children.

The runtime factory implements `ReplayableFeatureStateFactory<V>` with `create(...)` and `createPatched(...)`.
Both receive artifact metadata and return a plain read-only view; Hotvect supplies the pinned or historical
`ReplayableFeatureState<V>` wrapper. Patch construction also receives the previous view and its metadata,
and leaves that view unchanged. Hotvect attaches the target metadata and owns publication.
See the [factory contract](../../guides/state-generation/index.md#load-snapshot-and-patch-versions)
and its Javadoc for stream lifetime, immutable sharing and resource ownership.

## Why add it?

Fast-changing availability and popularity should not force a ranking model to retrain or force offline data to log
every feature value.

The runtime now provides the required safety properties:

- Algorithm name/version is the compatibility contract. Readers use the artifact kind, logical target and patch base
  to reconstruct a continuous chain. Recorded definitions, source locations and partition labels are provenance;
  readers trust the producer and the configured data environment.
- A missing predecessor fails preparation of the pinned target without replacing the healthy graph. The next refresh
  retries that same target ID; a predecessor registered later can repair it. Malformed artifacts or patch-application errors also fail
  preparation without replacing the healthy graph. Offline rejects a requested interval with missing coverage;
  a later complete snapshot can restore coverage for later intervals.
- In-flight requests retain their old graph while new requests acquire the updated generation. Once an owner
  retires a graph or prepared extractor, it rejects new acquisitions. The underlying resources close once the
  last existing lease is released.
- Downloaded snapshot and patch ZIPs are temporary construction inputs, reused within one preparation pass and
  removed when it finishes or fails. Retained graphs own the constructed states; caller-owned local archives remain intact.
- One shared child instance is reused by every affected parent graph in a generation.
- `ems.algorithm_parameter.age` tracks independently selected shared revisions as well as root parameters; retained
  old revisions keep their own gauge until their last in-flight graph lease closes.
- Exact duplicate production IDs remain selectable while logically equivalent transitions reconstruct only one state.
- A bounded offline runtime freezes its artifact inventory. Later publications do not change rows midway through a
  run, and the source ZIPs are not needed after preparation.

For example, `snapshot_interval: P1D` with `patch_interval: PT15M` produces daily snapshots and fifteen-minute
patches. Producers must retain a usable snapshot and the required chain for serving and replay. A warm pod can apply missing
transitions to its current immutable state; a cold pod needs a retained bootstrap. A newer full snapshot can heal a
gap, and a late older snapshot can shorten subsequent cold starts without changing the latest target. Retention must
cover the training/backfill window, bootstrap and `assumed_delay`; the scheduler journal's retention is independent.

For the generator fields, UTC grids and source selection rules, see
[Scheduled snapshots and patches](../../reference/algorithm-definition/index.md#scheduled-snapshots-and-patches).
File-based and Spark generators produce the same artifact kinds. The
[Spark guide](../../guides/spark-state-generation/index.md) shows how a scheduled state reads a committed table
interval and becomes available to its consumer.
