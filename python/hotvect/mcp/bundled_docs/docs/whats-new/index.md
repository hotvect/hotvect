---
title: What's New
description: Release notes and upgrade highlights for Hotvect
tags: [release-notes, whats-new]
---

# What's New

## Hotvect 12

[Upgrade from 12.2 to 12.9](v12-9/index.md) covers the input-field migration, Spark state
generation, historical slot evaluation, discovery responses, the comparison UI and project-scoped EMS serving.

[Train a dependency once, reuse it across runs](training-reuse/index.md): parameter reuse, committed-input
scheduling and independently trained shared dependencies, with the 12.2.0 cutoff contract.

[Refresh shared parameter state without retraining its parents](incremental-parameter-state/index.md): complete
snapshots, ordered patches, atomic online refresh and deterministic offline reconstruction, since 12.3.0.

[Evaluate serving slots](../guides/slot-evaluation/index.md) explains how to replay recorded compositions
in one job per slot and evaluation cutoff, and how to read coverage when the worker estimates a selection.

For rollout, use the [v11 to v12 migration guide](../migrations/v11-to-v12/index.md).

## Releases

<div class="grid cards" markdown>

-   **Hotvect v10**

    Java 21 baseline, more consistent logs/artifacts, and Python runtime support for inference (direct workers).

    [Read the v10 overview →](v10/index.md){ .hv-btn }

</div>
