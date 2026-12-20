---
title: Upgrade from Hotvect 12.2 to 12.9
description: Migrate input declarations and adopt incremental state, slot replay, project-scoped serving, discovery responses and Spark generation.
tags: [release-notes, migration, serving, evaluation, spark]
---

# Upgrade from Hotvect 12.2 to 12.9

If you already run 12.2, start with your input declarations. The serving, replay and state-generation features
below can be adopted independently. Teams moving from v11 should also follow the
[cutoff and partition migration](../../migrations/v11-to-v12/index.md).

## Update input declarations

Rename `s3_uri` to `uri` in `source_data`, `train_data_spec`, `test_data_spec`, `prediction_spec`,
`performance_data_spec` and the slot evaluator's `request_data_spec`. Check definitions inside algorithm JARs
and nested dependency overrides. Keeping both keys also fails validation. An existing S3 prefix or map of
environment names to prefixes can keep its value. `prediction_spec.output_uri` and SageMaker transport fields
such as `hotvect_offline_source_manifest_s3_uri` have separate contracts and keep their names.
[Choose between S3, file and table URIs](../../guides/patterns/data-dependencies/index.md#migrate-input-locations-to-129)

A static training input, such as a pretrained checkpoint, belongs under a named `source_data` entry.
Use `{{ source_data_paths.<name> }}` in `training.command` to read its mounted directory. Put windowed
training or test records in `train_data_spec` or `test_data_spec`. A window on a trainable's `source_data`
now raises an error. See the [definition reference](../../reference/algorithm-definition/index.md).

## Generate and refresh shared state

- **Incremental updates.** A shared component can publish complete snapshots and patches between them.
  Readers need a retained snapshot and the intervening patches through the selected cutoff. Enable the
  EMS revision catalogue and use catalogue-aware readers before enabling patch writers. A serving refresh that cannot reconstruct its target
  keeps the current generation available. [Incremental state and retention](../incremental-parameter-state/index.md)
- **Partition readiness.** The training tick normally checks committed file partitions. Sources whose producer
  tracks publication in an external catalogue can declare `readiness` and use a configured `input_readiness`
  provider. Install the provider in the scheduler environment to integrate a publication catalogue.
  [Configure scheduled training](../../guides/training-preparation/index.md)
- **Spark generators.** Set `"generator_runtime": "spark"` for a Spark snapshot or patch factory. A configured
  Databricks JAR job runs it for both the generation CLI and the training tick. A `table:` source identifies
  the table, and the factory applies the selected partition bounds. Model training and scheduled slot evaluation
  continue to use their existing backends. [Run a Spark state generator](../../guides/spark-state-generation/index.md)

## Replay what a slot served

Export EMS history for the request window with `hv exp history export`. Commit the request-log partitions
and supply the history file for the same period, then run `hv schedule evaluation explain --slot NAME` to
check readiness. Each job produces a report for one slot and evaluation cutoff. Inspect the estimated,
skipped and decoder-filtered counts before interpreting the per-selection metrics. You can also use the
history file locally to score a candidate against the dependencies in effect at the time.
[Evaluate a slot or backtest a candidate](../../guides/slot-evaluation/index.md)

## Return and compare discovery results

Use `Search` for one result list with an eligible count and ordered filters, `InteractiveSearch` to add
asynchronous next-search suggestions, and `MultiThemedTopK` for an ordered collection of themed lists.
Preserve action-list IDs when consuming grouped results. [Choose a retrieval contract](../../guides/topk-algorithms/index.md)

Declare editable inputs under `demo.request_controls`. In the browser, each pane can use a different
example, runtime and set of controls. Use `hv demo metadata` to inspect the running server and `hv demo run`
to reproduce an edited comparison. [Run and share a comparison](../../guides/local-algorithm-debugging/index.md)

## Select an EMS project in a serving application

A Java host can bind a root `ServingSlot` to an EMS project. Its dependency slots resolve in that same project.
Algorithm and parameter registrations are shared by algorithm name and version. For existing global slots,
leave `ServingSlot.project` unset. The Java reader accepts legacy EMS parameter records that describe
a complete archive, include `training_cutoff_time` and omit `artifact_type`. Project routes, historical exports and patch catalogues
each require the corresponding EMS server capability. [Connect an online runtime to EMS](../../guides/connect-online-runtime-to-ems/index.md)

The training scheduler also checks a parameter ID before registering it. A retry reuses a matching immutable
record. A conflicting algorithm, archive location, cutoff or artifact kind fails registration.
[How parameter registration works](../../components/experiment-management-operations/index.md#understand-latest-parameter)
