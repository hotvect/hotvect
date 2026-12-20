---
title: Train when data is ready and reuse finished dependencies
description: Complete-parameter reuse and committed-input training scheduling with the Hotvect 12.2.0 cutoff contract
tags: [release-notes, training, parameters]
---

# Train when data is ready and reuse finished dependencies

Hotvect 12.2.0 can train or generate a child algorithm once, publish its parameters independently, and reuse
compatible parameters in later parent runs. A scheduler can start training as soon as an algorithm's committed inputs
are ready, instead of an Airflow worker waiting for data or a SageMaker job.

## What is new

- **Reuse in ordinary runs.** Local and one-shot SageMaker `train` and `backtest` find and validate compatible
  parameters in the shared `parameter_store` (or `--parameter-store`); no ZIP ID or definition change is needed.
  New outputs stay local unless `--publish` is given. `--retrain` rebuilds the requested root and keeps child reuse.
- **Scheduled training.** `hv schedule training tick` performs one pass: it recovers recorded jobs, discovers
  `_SUCCESS`-committed inputs, verifies finished outputs and registers them in EMS, submits ready SageMaker jobs, and
  exits. Run it from one serialized timer. `status` shows the recorded targets; `explain` runs the same checks without
  submitting, registering or writing.
- **Initial training.** `hv exp algorithm train` submits one SageMaker job for an already-registered algorithm and
  registers its outputs in EMS. An omitted cutoff selects the latest eligible generation; no scheduler state is written.
- **Recovery.** Training `retry` submits once for the latest eligible target. Training `backfill --from ...
  [--through ...]` selects every configured occurrence in the interval and submits each ready job once. Manual
  commands neither read nor write tick snapshots; blocked work needs another invocation and automatic budgets stay
  unchanged. Source manifests and job outputs still go to S3 for workers.
- **Dependency scope.** Private children reuse a compatible publication or are produced with the parent. Shared
  dependencies publish independently, are never copied into parent parameters, and are trained only by their own EMS
  targets, including in initial training. A producer can start as soon as its own committed inputs are ready, without
  waiting for unrelated parent inputs or parent evaluation. Code-only private children need no input windows and are
  packaged with their consumer, without a separate empty job.

## Compatibility and limits

- Use training images built from this release or a compatible later build; upgrading the submitting CLI alone is not
  enough. See [Version compatibility](../../reference/version-compatibility/index.md).
- EMS 15.1.0 or later selects the latest parameter by its logical `training_cutoff_time`, so an older completion cannot
  overtake a newer one. Follow the [v11 to v12 migration guide](../../migrations/v11-to-v12/index.md) for the backfilled-cutoff
  migration, unchanged legacy writers, source-lag conversion and historical result compatibility.
- 12.2.0 supports complete snapshots only. [Incremental shared state](../incremental-parameter-state/index.md) (12.3.0)
  adds `patch_interval`, `assumed_delay`, `read_by` and `patch_window`.

See [Schedule training from committed inputs](../../guides/training-preparation/index.md) for configuration,
definitions and failure semantics.

Training uses `training_cutoff_time` throughout Python/JSON, `--training-cutoff-time`
in the CLI, and `trainingCutoffTime` in Java generation requests. Training/state
windows end before their cutoff after source lag; `test_data_spec.window` extends
forward from that cutoff. Test lag must be zero. Full UTC timestamps survive worker
serialization and command templates; test readiness never changes the generation cutoff.
