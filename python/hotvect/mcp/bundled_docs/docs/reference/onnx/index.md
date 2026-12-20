---
title: ONNX scoring
description: ONNX model loading, feature types, inference settings, and module ownership
tags: [reference, java, onnx, ranking, inference]
related_docs:
  - ../generated-transformer-backends/index.md
  - ../java-api/index.md
  - ../../concepts/jar-loading/index.md
---

# ONNX scoring

Hotvect provides ONNX scoring through two modules. `hotvect-online-util` owns the runtime-facing
`com.hotvect.onlineutils.nativelibraries.onnx` classes: `HotvectOnnxModel`, its model spec, tensor input storage,
and `OnnxInferenceSettings`. The algorithm-owned `hotvect-onnx` module provides
`com.hotvect.onnx.OnnxBackend`, `OnnxFeatureType`, `OnnxBulkScorer`, `OnnxStreamingBulkScorer`, and
`OnnxTransformedActionScorer`. Use matching Hotvect versions in the runtime and algorithm JAR.

`HotvectOnnxModel.fromParameters(...)` takes parameter streams and a model spec. The parameter map must contain
exactly one `.onnx` model and one matching `.onnx.data` weights file, including the same basename and directory.
The model materializes them for ONNX Runtime and deletes the temporary files when closed. Close the model only
after all inference calls and result consumption have stopped. Unsupported input ranks and tensor capacities
are rejected before parameter files are materialized.

## Model spec and settings

Pass `algorithm_parameters` to `HotvectOnnxModelSpec.fromAlgorithmParameters(...)`. It reads the `scorer` object,
or the root object if `scorer` is absent. Both `inputs` and `outputs` are required maps keyed by tensor name.
Each tensor declares a `dtype` and a `shape` array with positive integer dimensions (`[]` for a scalar). Inputs support `float32`,
`int32`, `int64`, and `bool`; output extraction currently supports `float32` only. The first configured output
is the primary output. Input names must match the feature namespaces used by the transformed actions.

```json
{
  "scorer": {
    "inputs": {"features": {"dtype": "float32", "shape": [8]}},
    "outputs": {"score": {"dtype": "float32", "shape": [1]}},
    "inference_batch_size": 60,
    "parallel_feature_transform": true,
    "input_tensor_storage": "heap"
  }
}
```

`OnnxInferenceSettings.fromAlgorithmParameters(...)` validates the inference fields. Defaults are batch size 60,
native intra-op threads 8, native inter-op threads 1, sequential ONNX Runtime
execution, heap tensor storage, and direct input buffer count equal to available processors. `thread_count` is a
validated legacy field; inference executes on the caller thread. `parallel_feature_transform` controls whether the
streaming scorer processes the lazy transform-and-predict stream in parallel. Set
`input_tensor_storage` to `direct` to use a bounded direct-buffer pool; batches fall back to heap input if the pool
is exhausted. The `HOTVECT_ONNX_DIRECT_INPUT_BUFFER_COUNT` environment variable overrides
`direct_input_buffer_count` when set.

## Generated feature types

Use `backend = com.hotvect.onnx.OnnxBackend.class` on `@GenerateSimpleRankingTransformer` and put
`hotvect-onnx` on both the compile classpath and annotation processor path. The backend infers scalar types from
Java `int`, `long`, `float`, `double`, `boolean`, and their boxed equivalents. Declare tensor types explicitly with
`transformer_parameters.features[].type`, for example `float32[768]`, `int64[77]`, or `float32[4,8]`.
The declared shape must match the Java array rank and element type. See
[Generated transformer backends](../generated-transformer-backends/index.md) for build wiring.

`OnnxBulkScorer` accepts a computing transformer; `OnnxStreamingBulkScorer` accepts a streaming transformer and
scores its batches in input order. A transformed action scorer supplies the model-specific mapping from transformed
features to `ScoringDecision`s.

## Constructing a streaming scorer

The algorithm factory must give the generated transformer a batch size no larger than the model's maximum.
Read the settings from the model spec and pass the same batch size to the generated transformer's constructor:

```java
var modelSpec = HotvectOnnxModelSpec.fromAlgorithmParameters(algorithmParameters);
var settings = modelSpec.inferenceSettings();
var transformer = new GeneratedRankingTransformer(featureStoreRetriever, settings.batchSize());
var model = HotvectOnnxModel.fromParameters(parameters, ortEnvironment, modelSpec);
var transformedScorer = new MyOnnxScorer(model, transformer.getUsedFeatures());
return new OnnxStreamingBulkScorer<>(transformer, transformedScorer,
        settings.parallelFeatureTransform(), FeatureStoreResponseContainer::new);
```

Here `GeneratedRankingTransformer` is the algorithm's generated class, and `MyOnnxScorer` is its implementation
of `OnnxTransformedActionScorer`, including ownership and closing of `model`. Pass any injected algorithm
dependencies before the final batch-size argument of the generated constructor.

The generated transformer's default adaptive batching can emit 256 candidates, exceeding the default model
maximum of 60. Use the explicit batch-size constructor above. The streaming scorer consumes transformer
batches unchanged; its constructor takes the parallel-execution flag and response-container provider.

## Invocation lifetime

ONNX and CatBoost scorers share the same
[invocation lifetime and parallel batch contract](../java-api/index.md#invocation-lifetime-and-parallel-batches).
Both ONNX bulk scorers use `JoinedTasks` to finish all batch work before returning or propagating a failure,
including work already running in sibling tasks. Results preserve input order. If both branches fail, the first
branch's exception is propagated with the sibling failure suppressed. An exceptional invocation may therefore
wait for a slow sibling; native inference is not cancelled.

The containing application remains responsible for request admission and for finishing all score invocations
before closing the scorer and model. Hotvect's serving-generation lease covers the full invocation, including
this failure cleanup. Cancelling a caller's `Future` does not by itself mean the underlying invocation has exited.
