---
title: Artifacts and identity
description: How Hotvect identifies algorithm code, configuration, parameters, runtime instances, and workflow outputs
tags: [concepts, artifacts, identity, versions, parameters]
---

# Artifacts and identity

Hotvect separates algorithm code, effective configuration, and trained parameters so each can change under an explicit
identity. Comparisons and integrations should name the exact combination they exercised.

## Runtime artifacts

| Artifact | Contains | Primary identity |
| --- | --- | --- |
| Algorithm package (JAR today) | Algorithm classes, factories, backend modules, embedded definition, packaged assets | Algorithm name and version |
| Algorithm definition | Factories, dependency declarations, configuration, workflow settings, optional offline hyperparameter version | Algorithm and hyperparameter identity |
| Parameter package (ZIP today) | Model files, generated state, parameter metadata, child artifacts where packaged | Parameter ID |
| Constructed node (`AlgorithmInstance`) | Declarative definition, optional parameter metadata, instantiated algorithm, declared type contract | Its own parameterized identity inputs |
| Runtime graph (`AlgorithmGraph`) | Root node, resolved topology, recursive identity, classloaders, and lifecycle ownership | Full algorithm runtime ID |

The definition is normally embedded in the algorithm package and may be patched with an explicit override. An override
changes the effective configuration used by a run; it does not rewrite the source package.

A parameter package does not activate the definition override that produced it. An offline runtime reads its effective
definition from the algorithm package plus any explicitly supplied override; from `algorithm-parameters.json` it reads
parameter identity and run metadata. To promote an accepted configuration online, commit the effective definition,
publish it under a new algorithm version without `hyperparameter_version`, and produce parameters for that version if
the algorithm is parameterized. Live EMS serving rejects overrides and hyperparameter versions rather than silently
changing their identity.

Runtime-local filesystem state is not another artifact. A factory may materialize files below a private directory
supplied by the containing runtime, but those files belong to that loaded instance and are removed when construction
fails or the algorithm closes. Reproducible model/state bytes still belong in the parameter package; use local-state
storage only for the runtime materialization a library needs.

## Identity hierarchy

Every v12 parameter ZIP uses `training_cutoff_time_<YYYYMMDDTHHMMSSZ>-<run suffix>` as its parameter ID,
including learned models, encoder parameters, generated snapshots, patches and packaged private children.
For example, `training_cutoff_time_20001026T003000Z-demo1` identifies a production for
`2000-10-26T00:30:00Z`. The suffix is nonempty and uses ASCII letters, digits, dots, underscores or hyphens;
it identifies the run, while the timestamp records the logical data cutoff. Cutoffs have whole-second precision.

Hotvect allocates these IDs during generation. A supplied ID must already follow the same convention.
Packaging, publication and loading check that the ID's cutoff equals `training_cutoff_time` in
`algorithm-parameters.json`, comparing instants so equivalent timezone offsets agree. The check applies to each
algorithm namespace, including private children; a child can have a different cutoff from its parent.
Artifact kind and patch base remain in metadata, and reconstruction uses that metadata to find the required history.
Logging the effective parameter ID retains both its cutoff and production identity without a second log field.

Historical parameter archives retain their original IDs and `last_test_time` metadata. Online loading accepts these
archives without applying the v12 ID convention: it exposes an explicit legacy timestamp as the cutoff, and a date-only
anchor as midnight UTC on that date. The deprecated Java `lastTestTime()` accessor remains available for v11-compiled
algorithms. Reading historical results does not make an old archive eligible for v12 generation reuse.

Hotvect distinguishes five values:

| Value | Example form | Meaning |
| --- | --- | --- |
| Algorithm name | `example-ranker` | Stable logical name used by commands and dependency keys |
| Algorithm ID | `example-ranker@1.2.0` | Name plus algorithm version |
| Hyperparameterized algorithm ID | `example-ranker@1.2.0-candidate-a` | Algorithm ID plus optional hyperparameter version |
| Parameterized algorithm ID | `example-ranker@1.2.0-candidate-a@param-001` | Hyperparameterized algorithm ID plus parameter ID, excluding dependencies |
| Algorithm runtime ID | `example-ranker@1.2.0-candidate-a@param-001[...]` | Parameterized algorithm ID plus recursively resolved child identities |

Without parameter metadata, `ParameterizedAlgorithmId` uses `NA` for its parameter component. If a parameter source
contains metadata, the runtime uses its `parameter_id` even when the algorithm needs no weights.

Direct `AlgorithmInstanceFactory` use and the EMS serving runtime can both load a parameterless algorithm without a
parameter source. EMS expresses that selection by omitting both the parameter ID and parameter path. Single-runtime
`hv algorithm serve` requires a parameter path, and reads the metadata from that source. The Python lifecycle assembles a local parameter source
for each pipeline and materializes a ZIP only for the `parameters` target, cache persistence, or publication.

Do not confuse the Hotvect framework version with the algorithm version. The framework version identifies the APIs,
runner, and Python tooling; the algorithm version identifies one algorithm-package line.

## Identity is an immutability contract

Treat published algorithm IDs and any parameter IDs as immutable. The EMS serving runtime reuses graphs by their
artifact, optional parameter, and effective dependency identities. Reusing an existing ID for different bytes makes
logs and comparisons ambiguous even when its source URI changes.

Publish new bytes under a new version or parameter ID. Do not use an identity as a mutable pointer.

## Composite ownership

Each child in a composite graph retains its own definition and parameter identity. The parent parameter package can
package child artifacts, but the child's identity does not disappear. The `AlgorithmGraph`, rather than any one
`AlgorithmInstance`, owns the resolved topology and lifetime. Inspect workflow `result.json` and runtime metadata rather
than assuming every file belongs to the outer algorithm.

## Lifecycle outputs

Offline workflows also produce operational artifacts such as encoded data, predictions, evaluation results, logs, and
submission manifests. Those outputs describe an operation over an algorithm runtime identity; they are not themselves
the deployable algorithm.

See [Pipeline stages](../../guides/pipeline-stages/index.md) for the concrete artifact chain and
[Version compatibility](../../reference/version-compatibility/index.md) before mixing framework, algorithm-package, or parameter-package
versions.

## Verification checklist

Before making a parity or regression claim, record:

- the selected algorithm package and effective definition;
- the parameter package or the fact that the algorithm is parameterless;
- outer and child runtime identities;
- the input/source representation;
- the execution context;
- the operation outputs and logs.
