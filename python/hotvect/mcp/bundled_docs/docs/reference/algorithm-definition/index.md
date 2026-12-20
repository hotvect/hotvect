---
title: Algorithm definitions
description: Define an algorithm's identity, factories, data, composition, and lifecycle configuration
tags: [reference, algorithm-definition, factories, overrides]
related_docs:
  - ../../concepts/artifacts-and-identity/index.md
  - ../../concepts/dependencies-and-bindings/index.md
  - ../../guides/first-algorithm/index.md
  - ../generated-transformer-backends/index.md
---

# Algorithm definitions

An algorithm definition is the JSON contract that tells Hotvect what is in an algorithm JAR and how to construct and
run it. It names the algorithm, points to Java factory classes, declares child algorithms and data inputs, and configures
the offline lifecycle.

The definition is configuration, not executable code and not a trained model. Keep these four things separate:

| Item | Contains | Typical lifetime |
|---|---|---|
| Algorithm definition | Identity, factory class names, data declarations, workflow settings | Versioned with the algorithm source |
| Algorithm JAR | Java classes plus the embedded definition resource | Built once for an algorithm version |
| Parameter source / ZIP package | Trained or generated files plus parameter metadata | Source directory used locally; ZIP created for cache or distribution |
| Override fragment | A partial JSON patch applied to the embedded definition | Supplied for one environment or experiment |

For the complete artifact model, see [Artifacts and identity](../../concepts/artifacts-and-identity/index.md).

## File name and location

Put the definition in the algorithm project at:

```text
src/main/resources/<algorithm_name>-algorithm-definition.json
```

It must be packaged at the **root of the JAR resource namespace** with that exact file name. For example, an algorithm
named `example-document-ranker` is loaded from:

```text
example-document-ranker-algorithm-definition.json
```

Both the Java and Python loaders select the resource by the requested algorithm name. The `algorithm_name` inside the
JSON must match that requested name. A JAR may contain more than one definition, provided each has its own exact name.

The embedded resource is the normal source of truth. SageMaker execution can instead receive an already resolved
definition through `s3_uri_algorithm_definition`; that payload is still the same contract.

## A minimal definition

This is enough wiring for a parameterless `SimpleRankerFactory` called by the local algorithm server:

```json
{
  "algorithm_name": "example-document-ranker",
  "algorithm_version": "1.0.0",
  "decoder_factory_classname": "org.example.ranker.DocumentExampleDecoderFactory",
  "algorithm_factory_classname": "org.example.ranker.DocumentRankerFactory"
}
```

The local server uses the decoder to turn serialized examples into typed requests. An application can construct
those requests directly. Batch prediction can score unlabelled examples with this definition. To compute rewards
for examples with a non-null outcome, supply `reward_function_factory_classname`.

Every definition needs:

- `algorithm_name`
- `algorithm_version`
- at least one of `algorithm_factory_classname`, `snapshot_generator_factory_classname`, or `outcome_generator_factory_classname`

An outcome generator has its own versioned definition. The evaluation run selects both the generator and the
reward mapping. Set `outcome_generator_parameters` on the generator definition and declare any shared historical
feature state under its `dependencies`. Give a changed rubric, model, or evidence source a new generator version
to start a fresh Delta reuse table. See [Generate and reuse outcomes](../evaluation-metrics/index.md#generate-and-reuse-outcomes).

Patches use a separate entry point: `patch_generator_factory_classname`. A patch generator requires a snapshot
generator and `parameter_updates.patch_interval`; `patch_interval` in turn requires a patch generator.

Snapshot generator-only definitions work with `hv algorithm generate-snapshot` and with the Python pipeline's `parameters` and
`evaluate` targets. Both pipeline targets generate state and report inference stages as skipped; `evaluate` does not
require a runtime factory or evaluation data for a generator. Standalone runs materialize their parameter package by
default, while planned runs follow the plan's publication obligations. Explicit `predict` and `encode-cache` targets
still require `algorithm_factory_classname`. In a state-producing component, the generator creates files offline; when that component
is loaded as a runtime child, the algorithm factory is the construction entry point for its packaged result.

There is no single list of factories required for every algorithm. Hotvect resolves a definition first and validates
stage-specific wiring when that stage runs. For example, `encode` needs decoder, transformer/vectorizer, reward, and
encoder factories; a simple algorithm embedded directly in Java may need only its algorithm factory.
Prediction of unlabelled examples does not require a reward factory. When an example contains a non-null outcome,
prediction requires `reward_function_factory_classname` to produce its reward; missing configuration is an error.

## Factory fields

Factory classes are loaded with a no-argument constructor. Use a factory interface that matches the role and algorithm
shape.

| Field | Factory contract | Used for | Definition/runtime inputs |
|---|---|---|---|
| `algorithm_factory_classname` | An `AlgorithmFactory` family such as `SimpleRankerFactory`, `RankerFactory`, or `CompositeAlgorithmFactory` | Constructs the callable algorithm | `algorithm_parameters`; parameter streams and child instances for factory forms that support them |
| `decoder_factory_classname` | `ExampleDecoderFactory` or a specialized ranking/TopK decoder factory | Decodes offline examples and local-server requests | `train_decoder_parameters` for encode/audit; `test_decoder_parameters` for predict/performance/local serve |
| `transformer_factory_classname` | A transformer factory such as `RankingTransformerFactory` or its composite form | Computes the dependency passed to a non-composite algorithm and to the encoder | `transformer_parameters`, parameter streams, and child instances for a composite factory |
| `vectorizer_factory_classname` | A vectorizer factory such as `RankingVectorizerFactory` or its composite form | Alternative feature-extraction dependency | `vectorizer_parameters`, parameter streams, and child instances for a composite factory |
| `reward_function_factory_classname` | `RewardFunctionFactory` | Converts outcomes for encode and formats batch prediction output | none |
| `outcome_generator_factory_classname` | `OutcomeGeneratorFactory<REQ, OUTCOME>` | Generates typed outcomes for requested action IDs and supplies the mapping to and from stored fields | `outcome_generator_parameters` as a `Map<String, Object>` in the factory context |
| `encoder_factory_classname` | `ExampleEncoderFactory` or a specialized encoder factory | Serializes transformed training examples for the trainer | receives the feature dependency and reward function |
| `snapshot_generator_factory_classname` | `SnapshotGeneratorFactory`, `SparkSnapshotGeneratorFactory`, or deprecated `StateGeneratorFactory` | Produces snapshots via `generate-snapshot` (also used by the pipeline); legacy files via `generate-state`, which requires `StateGeneratorFactory` | receives the complete `AlgorithmDefinition` and algorithm class loader. The Spark interface also receives the driver’s `SparkSession`. |
| `patch_generator_factory_classname` | `PatchGeneratorFactory` or `SparkPatchGeneratorFactory` | Produces a patch via `generate-patch` | receives the complete `AlgorithmDefinition` and algorithm class loader. The Spark interface also receives the driver’s `SparkSession`. |

When both a vectorizer and transformer are declared, the Java loader selects the vectorizer. New definitions should
choose one so that the construction path is unambiguous.

Non-composite algorithm factories can implement `create(...)` without overriding the deprecated `apply(...)` method.
For custom CatBoost feature-store responses, construct `CatBoostBulkScorer` in `create(...)` and pass a response-provider
callback to its constructor. The callback runs after scoring with the same prepared request and computation cache,
so it can return responses already fetched during feature computation.

The fields ending in `_parameters` above are optional JSON values from the definition. Despite the name, they are
construction-time configuration; they are not files from the trained parameter source or ZIP package.

## Lifecycle and data fields

These fields control orchestration rather than Java class construction:

| Field | Meaning |
|---|---|
| `dependencies` | Named child algorithms, optionally with embedded definition overrides |
| `hyperparameter_version` | Offline-override-only experiment label included in artifact paths and runtime identity; JAR-embedded definitions and live EMS serving reject it |
| `hotvect_version` | Framework version provenance used by compatibility-sensitive lifecycle behavior and reports |
| `train_data_spec` | Training input URI and selected window. `data_prefix` can name its local mount. |
| `test_data_spec` | Held-out test input starting at the training cutoff; window specifies its duration |
| `prediction_spec` | Explicit inference input and output used only by the predict target |
| `number_of_training_days` | Legacy daily definitions: number of training partitions before the test anchor |
| `training_lag_days` | Legacy daily definitions: gap between the test anchor and the newest training partition; windowed v12 inputs use `window` and `lag` in their source specification |
| `evaluation` | Metric declarations and named Python projects to add, replace, or disable metrics; see [Python projects](../../guides/algorithm-python-project/index.md) |
| `training.command` | Jinja2 command template executed by the train stage; its presence makes the definition trainable |
| `training.project` | Optional local/Git/HTTPS/S3 project source URL; see [Python projects](../../guides/algorithm-python-project/index.md#external-training-project) |
| `training_command` | Deprecated in 11.6.0; accepted and normalized to `training.command` before overrides merge |
| `training_container` | Default container image for remote execution; native SageMaker `AlgorithmSpecification.TrainingImage` and explicit CLI image settings can override it |
| `preserve_training_data_partitions` | Boolean, default `false`; preserve the windowed training source's partition directories in encoded output for trainers that split fitting and validation by partition |
| `source_data` | Named inputs for a state-producing definition; a trainable definition may declare static entries (`uri` and optional `data_prefix`) that `training.command` reads through `source_data_paths` |
| `generator_runtime` | Set to `"spark"` for Spark snapshot and patch factories. Omit for the file runner. Standalone generation commands and the configured periodic training tick dispatch to the [managed Spark job](../../guides/spark-state-generation/index.md). |
| `parameter_updates` | Snapshot cadence and optional patch/offline-availability policy for definition-driven scheduling |
| `state_output_filename` | Optional relative file or directory to package as generated state |
| `hotvect_execution_parameters` | Hotvect orchestration controls such as stage enablement, caching, JVM flags, and performance-test settings |
| `demo.request_controls` | Optional request inputs that interactive tools may edit: `id`, `label`, `type` (`text`, `single_select` with `{value, label}` `options`, `string_list`, `integer_list`, `keyed_string_list` (`[{"key": string, "value": [string]}]`), `number`, `integer`), `json_pointer` into the test-decoder example JSON, optional `scale` (display unit for `number`/`integer`), and `placement` (`primary`, `filter`, `refinement` or `advanced`; `refinement` requires `string_list` or `integer_list`). A single-select filter may declare an internal `reset_value` and `clear_value`; otherwise its first option is the reset value. `reset_controls` names other controls in the same scope to reset atomically on a UI edit. A numeric filter may declare `range: {"upper_control_id": "...", "currency": "EUR"}` to pair its lower bound with an upper filter of the same type and scale; currency is optional. Search exposes the pair once under the lower id, with `range.buckets` (`lower`, `upper`, `count`) in stored units. These drive a two-handle slider; both bounds are applied atomically, and empty buckets mean no available values. Startup rejects invalid or reused pairs. Unknown keys, duplicates, invalid options, and misplaced scales also fail; these declarations belong to demo tooling, not the runtime API |
| `sagemaker_training_job_definition` | Algorithm-owned partial SageMaker training-job definition used for remote lifecycle execution |

Prefer `train_data_spec` and `test_data_spec` for current definitions. See
[Data dependencies](../../guides/patterns/data-dependencies/index.md) for date and location semantics,
[Artifacts and identity](../../concepts/artifacts-and-identity/index.md) for hyperparameter identity, and
[SageMaker configuration](../../design/sagemaker-configuration/index.md) for the remote job field.

## Definition parameters versus parameter artifacts

Several similarly named concepts cross the definition and runtime boundary:

| Concept | Where it lives | How code receives it |
|---|---|---|
| `algorithm_parameters` | Definition JSON | `Optional<JsonNode>` passed to the algorithm factory |
| `transformer_parameters` / `vectorizer_parameters` | Definition JSON | `Optional<JsonNode>` passed to the selected feature factory |
| `train_decoder_parameters` / `test_decoder_parameters` | Definition JSON | `Optional<JsonNode>` passed to the decoder factory |
| Trained/generated parameters | Parameter source directory or ZIP package under an algorithm-name directory | `Map<String, InputStream>` passed to parameterized factories |
| `algorithm-parameters.json` | Parameter source directory or ZIP package under an algorithm-name directory | Read by Hotvect as artifact identity and provenance metadata |

Within `algorithm-parameters.json`, `parameter_id` identifies the parameter artifact, `training_cutoff_time` is the logical
UTC instant anchoring the data used by the run, and `ran_at` records when that run began. Input-driven parameters additionally
record timestamped windows and immutable input revisions in top-level `inputs`, alongside `artifact_type` and, for patches, `base_training_cutoff_time`. Online shared selection uses the parameter EMS
reports as latest for that exact algorithm (the greatest `training_cutoff_time`, ties broken by parameter ID), not the
metadata of parent archives.

Changing definition JSON does not mutate an existing parameter package. Supplying a parameter source directory or ZIP
package also does not activate the override that produced it; the runtime definition comes from the JAR plus the
override explicitly applied for that load or run.

## Runtime-local state storage

Hotvect always supplies `LocalStateStorage` while it constructs an algorithm. The runtime creates no directory unless
the factory calls `allocateDirectory()`, which returns an existing, empty, private, absolute directory. The runtime owns
the path layout, so algorithm code must treat it as opaque.

Containing runtimes derive the default state root from their scratch directory as `scratch/algorithm-state`; direct
factory construction uses the system temporary directory unless the caller provides an explicit root. The allocated
directory is runtime state, not generated offline state and not part of the parameter package. Ownership transfers to
the factory or constructed algorithm: remove it if construction fails, or remove it from `Algorithm.close()` after
successful construction.

## Dependencies

Use an array when children need no embedded overrides:

```json
{
  "dependencies": [
    "example-scorer",
    "example-rules"
  ]
}
```

Array entries are private dependencies. A private dependency must use an unversioned name because its immediate parent
artifact supplies the child definition.

A private child that only implements code or rules can omit training/test/source specifications. Scheduled planning
inherits its parent's cutoff and packages it with the consumer; it does not submit an input-free job on its own.
A child that trains, generates state or runs its own evaluation still needs its real input specifications. See the
[code-only rule example](../../guides/training-preparation/index.md#example-a-model-with-a-code-only-rule).

Use an object when a child needs a definition patch:

```json
{
  "dependencies": {
    "example-scorer": {
      "algorithm_parameters": {
        "threshold": 0.25
      }
    },
    "example-rules": {}
  }
}
```

Use an exact version for a shared dependency, in both online and offline execution. Its own independent registration
supplies the provider and parameters; a parent's bundled copy cannot provide it:

```json
{
  "dependencies": {
    "example-normalizer@2.0.0": {
      "scope": "shared"
    }
  }
}
```

A shared declaration requires the version and permits no child definition overrides. Its own EMS target trains it; see
[Dependency reuse by scope](../../guides/training-preparation/index.md#dependency-reuse-by-scope). The child's required
cutoff is its parent's logical target aligned down to the child's `snapshot_interval`, when declared. A daily parent
therefore reuses the same weekly snapshot until the next weekly cutoff, then waits for that exact generation.
Ordinary and initial package training use one cutoff for children produced in that package; independently supplied shared
children still follow their own cadence. A slot-backed dependency uses
its dependency key as the EMS slot name, must match the EMS slot-name grammar `[a-z0-9-]+`, and must not declare an
algorithm version:

```json
{
  "dependencies": {
    "candidate-scorers": {
      "scope": "slot"
    }
  }
}
```

A slot-backed dependency must not occur inside a shared algorithm, even through a private child. Shared algorithms
have one `name@version` runtime identity across root compositions, while slot selections belong to a particular root
composition.

A slot-backed dependency is required by default. Declare `"optional": true` when the algorithm can run without it:

```json
{
  "dependencies": {
    "candidate-scorers": {
      "scope": "slot",
      "optional": true
    }
  }
}
```

An unbound optional slot is absent from `AlgorithmDependencies`; read it with
`dependencies.optional("candidate-scorers", typeToken)`. The slot is unbound when a fixed composition omits it or EMS
returns HTTP 404 for it. Other EMS failures and a missing root slot still fail, a bound slot is always loaded and
contract-checked, and one required declaration of the name anywhere in the graph keeps it required. Hotvect does not
check the name against EMS, so a misspelled optional slot is silently treated as unbound.

Here `candidate-scorers` is both the dependency name passed to the factory and the EMS slot read and assigned by the
runtime. Stage 2 requires an EMS variant to select exactly one algorithm. Use
`dependencies.only("candidate-scorers")` to receive it; the return type is inferred from the composite factory code.

To validate the algorithm contract eagerly during composition, pass a fully concrete Guava `TypeToken`, such as
`new TypeToken<BulkScorer<Query, Candidate>>() {}`. It preserves and validates every nested type argument.

The `@version` suffix belongs only to a shared dependency and is not part of the dependency name passed to a factory.
Dependency lookup never includes a version. The examples above are requested as `example-rules`, `example-normalizer`,
and `candidate-scorers` respectively.

Object keys are child algorithm references and every value must be an object. The Python lifecycle recursively prepares
children before the parent. At runtime, Hotvect resolves the same names into `AlgorithmInstance` values passed to a
composite factory. Dependencies must form an acyclic graph; indirect cycles recurse during preparation or loading
rather than representing a valid composition.

## Override semantics

An override file is a fragment, not a second complete definition. Its merge rules are:

- objects merge recursively;
- scalar and array values replace the base value;
- `null` deletes an ordinary field;
- `algorithm_name` and `algorithm_version` must not appear in an override fragment;
- `dependencies` must be an object keyed by an unversioned child name already declared by the base definition;
- an `@version` suffix belongs only to the base shared declaration and is rejected on override keys;
- a dependency override cannot add, remove, or change its `scope` policy; a `shared` or `slot` declaration's override
  object must be empty;
- overriding one child preserves its siblings.

For example:

```json
{
  "training_lag_days": 2,
  "dependencies": {
    "example-scorer": {
      "algorithm_parameters": {
        "threshold": 0.4
      }
    }
  }
}
```

See [Override files](../../guides/patterns/override-files/index.md) for command examples.

## `transformer_parameters.features`

When an algorithm uses `@GenerateSimpleRankingTransformer`, the annotation processor reads
`transformer_parameters.features` from the resource named by the annotation's `algorithmDefinitionResource`. This
array is the compile-time output contract for the generated transformer.

Each entry is either:

- a string, which uses that feature name and infers its type from the Java return type; or
- an object with `name` and optional `type`, where the selected backend interprets the explicit type.

```json
{
  "transformer_parameters": {
    "features": [
      "document_kind",
      "numeric_signal",
      { "name": "dense_vector", "type": "float32[8]" }
    ]
  }
}
```

Important boundaries:

- Select the generated backend on `@GenerateSimpleRankingTransformer`, not in this array.
- `features[].type` is backend-specific.
- `algorithm_parameters.backend` selects a Python worker backend; it does not select the generated Java namespace.
- Feature order is preserved. Duplicate names produce compiler warnings and the first occurrence wins.

See [Generated transformer backends](../generated-transformer-backends/index.md) for the exact backend type matrices.

## `prediction_spec`

Use `prediction_spec` when `hv algorithm train --target predict` should run inference on a dataset other than the historical test
slice.

```json
{
  "prediction_spec": {
    "data_prefix": "example_prediction_input",
    "window": "P1D",
    "lag": "PT0S",
    "partition_duration": "P1D",
    "uri": {
      "production": "s3://example-bucket-input/tables/example_prediction_input/",
      "staging": "s3://example-bucket-staging-input/tables/example_prediction_input/"
    },
    "output_uri": {
      "production": "s3://example-bucket-output/predictions/{{ hyperparameter_slug }}/{{ parameter_version }}/dt={{ training_cutoff_time.strftime('%Y-%m-%d') }}/",
      "staging": "s3://example-bucket-staging-output/predictions/{{ hyperparameter_slug }}/{{ parameter_version }}/dt={{ training_cutoff_time.strftime('%Y-%m-%d') }}/"
    }
  }
}
```

Meaning:

- `window`, `lag`, `partition_duration`, and optional `partition` select committed inputs in
  `[training_cutoff_time - lag - window, training_cutoff_time - lag)`;
- `uri` selects the input. `data_prefix` can name the locally mounted directory.
- every partition requires `_SUCCESS`, including empty partitions; cutoff boundaries must align to the partition grid;
- `output_uri` is the required final destination for the prediction artifact.

The two inference targets remain distinct:

- `target=evaluate` reads `test_data_spec`, writes the normal run-local `prediction/` artifact, and can then evaluate
  and performance-test it;
- `target=predict` requires `prediction_spec`, publishes to `prediction_spec.output_uri`, and skips evaluation and
  performance testing.

Additional constraints:

- `output_uri` can be a string or an environment map.
- Environment maps require an exact key match with `data_environment`; there is no alias or fallback key.
- SageMaker predict execution requires an `s3://` output; local execution may use a filesystem path.
- An S3 output prefix must be empty before publication.
- Prediction rows may omit `reward` for unlabeled inference.
- Logs, metadata, and `result.json` remain under the normal Hotvect metadata root.

### `prediction_spec.output_uri` template variables

- `algorithm_name`
- `algorithm_version`
- `hyperparameter_slug`
- `parameter_version`
- `training_cutoff_time`: the generation's timezone-aware UTC `datetime`; format it explicitly for date partitions.
- `data_environment`
- `ran_at`

## `training.command`

Encoded training shards are flat by default. Set `preserve_training_data_partitions: true` when the trainer
needs the source partition boundaries. This requires a windowed `train_data_spec` and preserves its declared
relative directory layout, for example `encoded/dt=2000-10-27/part-00000.jsonl.gz` or
`encoded/dt=2000-10-27/hour=12/part-00000.jsonl.gz`. All partitions use the same prepared encoder and parameters
in one process. The trainer chooses how to use these partitions for fitting and internal validation; Hotvect's
held-out test encoding remains flat. This option does not enable caching or change input selection.
Empty committed partitions are allowed; encoding fails if the complete input produces no rows.

The top-level `training_command` remains supported but is deprecated in v11 11.6.0.
Definitions and override fragments normalize it before merging. Supplying both command
spellings in the same input is an error. SageMaker uses the top-level spelling for
command-only training so earlier worker images can still execute it.

Hotvect renders `training.command` as a Jinja2 template immediately before the train stage. Available variables are:

- `algorithm_definition_path`: effective definition written to the metadata directory;
- `algorithm_jar_path`: algorithm JAR being executed;
- `encoded_data_file_path`: encoded data directory;
- `encoded_schema_description_file_path`: schema description written by encode;
- `parameter_output_path`: location where the trainer must write its model files;
- `scratch_dir`: scratch directory for the command;
- `python_executable`: selected external or bundled project interpreter; otherwise Hotvect's interpreter;
- `python_project_path`: extracted directory of the selected external or bundled project;
- `encode_parameter_path`: encode-parameter source directory, including prepared child artifacts.
- `training_cutoff_time`: timezone-aware Python `datetime` containing the algorithm generation's full UTC cutoff, including intraday time.
- `source_data_paths`: local directory of each static `source_data` entry, keyed by entry name.

The training template chooses the format passed to its trainer. Use `{{ training_cutoff_time.strftime("%Y-%m-%d") }}`
for a date, such as `2000-02-17`, or `{{ training_cutoff_time.isoformat() }}` for `2000-02-17T00:00:00+00:00`.
The full cutoff is preserved in training requests, worker plans, parameter metadata, and registration. Daily input
helpers derive dates from it; committed-input windows require alignment with their declared partition grid.

```json
{
  "training": {
    "command": "{{ python_executable }} -m example_trainer --input {{ encoded_data_file_path }} --output {{ parameter_output_path }} --cutoff {{ training_cutoff_time.strftime('%Y-%m-%d') }}"
  }
}
```

A trainer can read fixed artifacts, such as a pretrained checkpoint, from static `source_data` entries. Each entry
declares only a `uri` and an optional `data_prefix`; windowed training inputs belong in `train_data_spec` or
`test_data_spec`. Hotvect mounts each entry like a static state input. Local runs read the `file:` URI or
`<data_base_dir>/<data_prefix>`, where `data_prefix` defaults to the entry name. A missing directory fails the train
stage, and a `table:` URI is rejected because a training command cannot read a Spark table.

```json
{
  "source_data": {
    "checkpoint": {"uri": "s3://example-bucket/checkpoints/run-1/"}
  },
  "training": {
    "command": "{{ python_executable }} -m example_trainer --checkpoint {{ source_data_paths.checkpoint }}/model.pt --output {{ parameter_output_path }}"
  }
}
```

### Python helpers for training artifacts

Trainers can import the shared DTOs from `hotvect.dto` and read materialized metadata with `hotvect.utils`:

```python
from hotvect.dto import AlgorithmDefinition, DependencyStateMetadata
from hotvect.utils import hotvect_algorithm_definition, hotvect_state_dependency_metadata

definition: AlgorithmDefinition = hotvect_algorithm_definition(algorithm_definition_path)
dependencies: dict[str, DependencyStateMetadata] = hotvect_state_dependency_metadata(algorithm_definition_path)
encoder_metadata = dependencies["feature-ordinal-encoder"]["generate_state_metadata"]
```

Both readers accept strings or filesystem paths and preserve all JSON fields. The DTOs are ordinary dictionaries
with type annotations, without a Hydra or OmegaConf dependency. They describe the trainer's fields rather than
validate the complete algorithm-definition schema.

The shared contract permits generator-only definitions without an algorithm runtime factory.

The definition DTOs share a parent contract and separate the algorithm roles:

| DTO | Parent | Additional fields |
|---|---|---|
| `InputDataSpec` | `TypedDict` | Required data prefix; optional S3 location |
| `PredictionDataSpec` | `InputDataSpec` | Required partition window and output URI template |
| `StateSourceDataSpec` | `InputDataSpec` | Optional source partition window |
| `AlgorithmDefinition` | `TypedDict` | Required identity; optional runtime factory, hyperparameter version, framework/source provenance, execution settings and direct dependencies |
| `TrainableAlgorithmDefinition` | `AlgorithmDefinition` | Required training command; optional training window, training/evaluation inputs, static source inputs, decoder settings and prediction spec |
| `StateAlgorithmDefinition` | `AlgorithmDefinition` | Required generator factory and source inputs; optional state output path |

`train_data_spec` uses `InputDataSpec`, with a source `uri` and an optional local mount name in `data_prefix`.
Training windows remain on `TrainableAlgorithmDefinition`. Each named `source_data` entry uses
`StateSourceDataSpec`, which describes committed windows, `patch_window`, and `read_by` for snapshot/patch sources. A state
definition can omit `state_output_filename`; the pipeline then writes state into the algorithm's
parameter-source directory.

`hotvect_algorithm_definition` returns the parent type. Code that knows the algorithm's role can use
`typing.cast` to annotate the corresponding subtype. Any algorithm can declare `dependencies`, so they are on the parent type.

`read_algorithm_definition_from_jar` and the effective-definition loaders return `AlgorithmDefinition`.
The pipeline's effective and committed definitions, backtest resolution, and QA artifact caches use this
shared contract. Training and state consumers use the specialized DTOs where they read role-specific fields.
`TrainableAlgorithmDefinition.prediction_spec` uses `PredictionDataSpec` for the committed UTC input window and
output URI. SageMaker execution settings belong to the parent contract because shared job setup consumes them
across pipeline tasks. Override fragments stay partial dictionaries, and `apply_algorithm_definition_override`
takes and returns `AlgorithmDefinition`. These annotations add no runtime validation and preserve additional
JSON fields. Local casts express the caller's role assumptions; they do not validate the complete DTO contract.

Dependency lookup requires the definition path layout
`<metadata-base>/<algorithm>@<version>[-<hyperparameter-version>]/<parameter-version>/algorithm_definition.json`
and the `algorithm_dependencies.json` that the pipeline writes next to it, mapping each direct dependency to its
`artifact_slug`, selected `parameter_id` and `is_state`. It reads only the state dependencies, from
`<metadata-base>/<artifact_slug>/<parameter_id>/generate-state/metadata.json`, and omits the others. The selected
parameter ID may differ from the parent's. The generate-state report travels with the state as
`<algorithm>/generate-state-metadata.json` in the parameter source, so it is in state caches and in cached or
published parameter packages. The pipeline materializes it in the metadata root whether the state was generated,
taken from a state cache, or reused from a cached or bound parameter package. The reader does not search other runs,
fetch reports from the parameter store, or recurse into transitive dependencies. A missing report raises
`FileNotFoundError`: parameters and state caches from before hotvect 12.2.0, and state caches of definitions that set
`state_output_filename`, do not carry it. Each node exposes `generate_state_metadata_path` and the complete
`generate_state_metadata` object. Invalid JSON fails immediately; metadata is expected to be a JSON object, without
runtime type validation.

The callables can also be registered as OmegaConf resolvers by the trainer's application.

## `hotvect_execution_parameters`

This object controls the pipeline around the algorithm. Common fields include:

- `predict.enabled` and `evaluate.enabled`;
- `performance-test.enabled`;
- `performance-test.workload_mode` (`realtime` or `batch`);
- `cache_base_dir`;
- root and per-stage `cache` settings;
- `cache_scope` (`major`, `minor`, `patch`, or `hyperparam`);
- `cache_refresh`;
- `jvm_args`.

See [Caching](../../guides/caching/index.md) for the complete cache modes and reuse boundaries.

The Python pipeline and backtest argument `encode_test_data` is a per-run option, defaulting to `False`.
Set it to `True` to produce an additional encoded test dataset for feature inspection or debugging. Normal prediction
and evaluation do not require that artifact. It is not read from `hotvect_execution_parameters`.

### Evaluation function

Select a registered evaluation function by name:

```json
{
  "hotvect_execution_parameters": {
    "evaluation_function": "standard_evaluation"
  }
}
```

Or pass keyword arguments:

```json
{
  "hotvect_execution_parameters": {
    "evaluation_function": {
      "name": "standard_evaluation",
      "arguments": {
        "missing_reward_policy": "zero"
      }
    }
  }
}
```

`name` must exist in Hotvect's evaluation-function registry, and `arguments` must be an object.

### JVM arguments

Declare flags globally or for a task:

```json
{
  "hotvect_execution_parameters": {
    "jvm_args": ["-Xmx2g", "-XX:+ExitOnOutOfMemoryError"],
    "predict": {
      "jvm_args": ["-Xmx4g"]
    }
  }
}
```

Resolution order is:

1. `hotvect_execution_parameters.<task>.jvm_args`
2. `hotvect_execution_parameters.jvm_args`
3. CLI or pipeline-context JVM arguments

Classpath flags (`-cp` and `-classpath`) are rejected. Configure exactly one heap cap style: `-Xmx...` or
`-XX:MaxRAMPercentage=...`. If neither is present, Hotvect uses `-XX:MaxRAMPercentage=80`.

### State output and packaging

A definition with `snapshot_generator_factory_classname` follows the state-producing lifecycle. Generated files are assembled
in the predict-parameter source directory. Standalone `parameters` and `evaluate` runs materialize that source as a
ZIP by default. Dependency execution can leave it unmaterialized for its containing package; planned execution
materializes independently published outputs according to the plan. Cache persistence can also require a ZIP.

- The state root, and the generator's destination directory, is the algorithm's directory in the parameter source.
- Everything written under it becomes part of the source recursively.
- `state_output_filename` is deprecated. If set, it must be a relative path that remains below that directory; it logs a
  warning, and a generator using the snapshot API receives that path as its destination directory.

### Scheduled snapshots and patches

`hv schedule training tick` takes data roots and cadence from the definition. The
[guide](../../guides/training-preparation/index.md#declare-input-readiness-and-output-cadence) has an example and the
partition readiness rules.

- An algorithm is scheduled only if it declares `parameter_updates`. `snapshot_interval` is required: a positive
  whole-second fixed ISO-8601 duration (no months or years) giving the spacing between complete-state snapshot cutoffs.
- `patch_interval` (optional, same duration rules) is the logical duration of one incremental state patch. Each patch
  artifact covers exactly one epoch-aligned interval and names its base time. `snapshot_interval` must be an exact
  multiple of it, so every snapshot lies on a patch boundary: `P1D` with `PT15M` is valid, `P1D` with `PT5H` is rejected
  before input discovery. Ready intervals can be generated and published in any order; reconstruction applies a
  contiguous chain in logical order. A job that processes several intervals must retain one artifact and logical
  boundary per interval.
- `assumed_delay` (default `PT5M`) controls offline timestamp selection (the timestamp estimate in `ReplayableFeatureState.forRequest(...)`), including the scheduler's coverage check, which reads only the parameter listing. It does not delay
  production, shift targets or restrict which logged parameter IDs can be replayed; exact-ID lookup may select older
  online state.
- Windowed `source_data`, `train_data_spec` and `test_data_spec` entries declare a `uri`, `lag` and
  `partition_duration`. Use a URI string or an environment map such as
  `{"local": "file:///tmp/offers/", "test": "s3://example-test-bucket/offers/", "production": "table:example_catalog.example_schema.offers"}`.
  A map must contain the exact, case-sensitive `data_environment` key for the run. A file source can specify
  a `partition` directory layout and a local `data_prefix`. `partition_duration` is the logical duration of one committed partition, independent of
  the output intervals. `window` must contain whole partitions and is required unless the source is read only by
  patches. Training/state sources read `[C - lag - window, C - lag)`; held-out `test_data_spec` reads
  `[C, C + window)` with zero lag, where C is `training_cutoff_time`. Partition labels start their half-open intervals.
- For scheduled training, a `readiness` object replaces the `_SUCCESS` marker. Hotvect passes it unchanged to the
  configured [`input_readiness` provider](../config/index.md#input_readiness-optional), which reports the ready
  partitions. A scheduled, partitioned `table:` input requires `readiness`; static table inputs supply their
  identifier alone. Use the [data dependencies guide](../../guides/patterns/data-dependencies/index.md#migrate-input-locations-to-129)
  to migrate the former `s3_uri` input field and select a URI scheme for each execution environment.
  Reproducing mutable rows requires a revision the producer can read again or an immutable publication.
- `patch_window` is the input history a patch reads, ending at its cutoff minus `lag`; it defaults to `patch_interval`
  (exactly the base-to-target advance). Set a longer one, for example `window` plus `patch_interval`, when a stateless
  reducer must compare values at the base and target cutoffs.
- `read_by` (`snapshot` or `patch`) restricts a source to one artifact type; it defaults to both. Every artifact still
  records every windowed source in `inputs`; an unread source has no partition labels. A source describes one
  dataset, so a per-source `patch` override is rejected.
- V12 sources reject legacy `number_of_days` and `lag_days`, even alongside v12 fields. Incomplete v12 specs fail
  validation. A static state source can declare just its `uri` alongside windowed sources. Tick needs a windowed source
  to discover scheduled cutoffs. A generator can read a static table or directory in full. For mixed inputs,
  `static_inputs` in the parameter metadata records each selected static URI after environment resolution.

Shared replayable runtime factories implement `ReplayableFeatureStateFactory<V>`, named by
`algorithm_factory_classname`. `create(...)` constructs a state from a snapshot and its metadata;
`createPatched(...)` constructs a new plain domain view from the previous view, previous/target metadata and patch payloads,
leaving the previous state unchanged. Snapshot-only factories implement just `StateFactory`. A generator
receives its artifact's committed input selection, not predecessor state; a patch generator also receives the base time,
and its output must be applicable to that base. Final parameter metadata records the artifact kind, logical target, base
target and input provenance; paths and cache keys are not compatibility evidence.

### Performance-test controls

The performance-test block can pin the request count, decoded sample pool, and workload mode:

```json
{
  "hotvect_execution_parameters": {
    "performance-test": {
      "enabled": true,
      "samples": 1000,
      "sample_pool_size": 64,
      "workload_mode": "realtime"
    }
  }
}
```

- `samples` is the number of requests in each measured repeat.
- `sample_pool_size` is the number of decoded requests retained for reuse.
- `workload_mode` defaults to `realtime` for `hv algorithm performance-test`; `batch` explicitly benchmarks the batch path.
- A CLI `--workload-mode` value takes precedence.

## `algorithm_parameters` for Python workers

Algorithms backed by a Python worker keep backend selection at the top level and runtime transport under the relevant
workload scope:

```json
{
  "algorithm_parameters": {
    "backend": "tensorflow",
    "realtime": {
      "litserve": {
        "python_executable": "/opt/example-venv/bin/python",
        "accelerator": "cuda",
        "devices": "auto",
        "workers_per_device": 1,
        "request_timeout_ms": 30000
      }
    },
    "batch": {
      "direct_workers": {
        "python_executable": "/opt/example-venv/bin/python",
        "accelerator": "cpu",
        "devices": "auto",
        "workers_per_device": 1,
        "startup_timeout_ms": 60000
      }
    }
  }
}
```

When `hv worker serve` launches LitServe, Python interpreter precedence is:

1. `HOTVECT_PYTHON_EXECUTABLE`
2. the selected `litserve.python_executable`
3. `sys.executable`

For JVM-managed direct workers, `DirectWorkersConfig` does not resolve an interpreter. The algorithm integration must
construct `PythonWorkerCommand` with an explicit executable and worker module; a `python_executable` value inside
`direct_workers` affects that path only when the algorithm code reads it.

See [Direct Python workers](../../design/direct-python-workers/index.md) for the runtime contract.
