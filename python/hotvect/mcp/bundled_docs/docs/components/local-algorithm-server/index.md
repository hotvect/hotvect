---
title: Local algorithm server and debugger
description: How hotvect-algorithm-demo loads local runtimes and executes recorded offline examples
tags: [components, local, server, debugging, hv-algorithm-serve]
related_docs:
  - ../../guides/local-algorithm-debugging/index.md
  - ../../architecture/online-runtime/index.md
  - ../ems-runtime-client/index.md
  - ../../reference/cli/index.md
---

# Local algorithm server and debugger

The Python `hv algorithm serve` command launches `hotvect-algorithm-demo`. The demo owns its local HTTP lifecycle, algorithm
loading, runtime identity, recorded offline-example decoding, algorithm execution, comparison projections, action
display metadata, and optional browser UI.

This is a development component. It is not Hotvect's production request contract.

## Runtime modes

| Mode | Inputs | Selection behavior |
| --- | --- | --- |
| Single local runtime | Algorithm JAR, algorithm name, parameter directory or ZIP, optional definition override | Every request uses that runtime |
| Multiple local runtimes | `--local-runtime-config` listing artifact paths relative to the config file | Each entry produces a runtime with its own identity |
| Fixed compositions | One or more `--composition` documents pinning root and child artifacts and slot bindings | Each composition becomes a comparison view |

The local runtime supplies lazy runtime-local state beneath the system temporary directory's `algorithm-state`
directory.

All modes run with `BATCH/OFFLINE` execution semantics. Load shared domain classes once above the algorithm
artifacts with repeatable `--domain-model-jar`. This also lets two compositions share classes that load a native
library. For a fixed graph, the runtime details include the composition path, slot bindings and recursive dependency
identities. The [debugger walkthrough](../../guides/local-algorithm-debugging/index.md#compare-fixed-compositions)
shows how to compare two bindings.

## HTTP endpoints

| Request | Result |
| --- | --- |
| `GET /health`, `GET /api/metadata` | Server health and available runtimes. In UI mode metadata also describes each runtime's workflow and request controls. |
| `POST /predict` | Run one raw decoder-compatible JSON example. Select a runtime with the optional `algorithm_runtime_id` query parameter. |
| `GET /api/demo/examples`, `GET /api/demo/examples/{example_index}` | List indexed examples or inspect one example, its available views and the default comparison. |
| `GET /api/demo/runtime-metadata` | Inspect the effective algorithm definition and parameter metadata for an optional `algorithm_runtime_id`. |
| `POST /api/demo/controls` | Parse control edits for a draft `example_json`. Returns the edited object, typed `values` and merge patch `edits`. |
| `POST /api/demo/run`, `POST /api/demo/predict` | Execute an example with edits. `run` returns raw algorithm results and identity, while `predict` returns the demo's display projection. |
| `POST /api/demo/compare` | Return the completed comparison as one JSON object. |
| `POST /api/demo/compare-stream` | Return NDJSON, with the first line containing available results. Later lines identify the view and supply pending suggestions, filter updates, rank changes from editing an indexed example, or an error. |

The `/api/demo/` routes require `--ui` and a source directory. Each source record must decode to one example in
the selected runtime. The demo executes each algorithm view and can also show recorded views derived from the
decoded outcomes' online metadata. When available, the default comparison pairs the algorithm with a recorded view.
The demo can compare two runtimes or compare different examples with one runtime.

## Request controls

Declare controls on the root definition under `demo.request_controls`. Each `json_pointer` is an RFC 6901
pointer into the **raw example accepted by its decoder**. This example binds two inputs on the packaged product
Search algorithm.

```json
{
  "demo": {
    "request_controls": [
      {"id": "query", "label": "Query", "type": "text", "json_pointer": "/shared/query", "placement": "primary"},
      {"id": "k", "label": "Results", "type": "integer", "json_pointer": "/k", "placement": "primary"}
    ]
  }
}
```

Place frequent inputs under `primary` and less common ones under `advanced`. Search responses expose their
`filter` and `refinement` controls by `control_id`. A refinement presents each offered value as a one-click
toggle and requires a flat `string_list` or `integer_list`. All runtimes in one demo must expose the same
algorithm shape and primary/advanced controls. Search and Interactive Search may vary their filters and
refinements across runtimes. For other shapes the entire control declaration must agree.

| Control type | Value supplied to `hv demo run --control` |
| --- | --- |
| `text`, `single_select` | Text, or the `value` of a declared `{value, label}` option |
| `integer`, `number` | Number in display units. A positive integer `scale` converts it to stored units. An empty value clears an optional number. |
| `string_list`, `integer_list` | JSON array, for example `'categories=[7,42]'`. Use `[]` to clear it. |
| `keyed_string_list` | JSON array of grouped selections, for example `'sizes=[{"key":"width","value":["wide"]}]'`. |

For a numeric range, declare two numeric `filter` controls with the same type and scale. On the lower control,
set `"range": {"upper_control_id": "max_price", "currency": "EUR"}`, where `max_price` is the upper control's ID.
Currency is optional. The algorithm exposes one `SearchFilter` under the lower control's ID with a
`range.buckets` distribution in stored units. The browser can then present a histogram and apply both endpoints
as one edit. For example, a price of 12.50 with `scale: 100` is 1250 in the request and response buckets.
See [Search responses](../../guides/topk-algorithms/index.md#answer-queries-with-search) for the Java contract.

## What it is useful for

Use `hv algorithm serve` to:

- prove that a selected JAR and parameter ZIP load together;
- exercise recorded example decoding and algorithm execution;
- inspect runtime identity and output metadata;
- compare more than one local runtime.

## What it does not prove

A successful `hv algorithm serve` run does not prove that a production request codec, host-provided dependencies,
concurrency, authentication, traffic policy, or failure behavior are correct.

The debugger defaults to loopback and does not provide a production access-control or operational contract. Binding it
to another interface exposes an unauthenticated development surface.

Continue with [Debug an algorithm in the browser](../../guides/local-algorithm-debugging/index.md) for the walkthrough.
