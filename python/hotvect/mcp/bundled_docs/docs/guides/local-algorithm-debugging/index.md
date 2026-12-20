---
title: Debug an algorithm in the browser
description: Run a local Hotvect artifact against recorded examples and inspect its decisions interactively
tags: [guide, serving, demo-ui, debugging, offline]
difficulty: intermediate
prerequisites:
  - Completed Build your first algorithm, or have an equivalent algorithm JAR and parameter ZIP
  - Hotvect Python environment activated
related_docs:
  - ../first-algorithm/index.md
  - ../application-integration/index.md
  - ../../reference/cli/index.md
---

# Debug an algorithm in the browser

`hv algorithm serve --ui` loads a complete algorithm artifact, decodes recorded offline examples, and lets you inspect or edit
those examples in a local browser. It is a bounded debugging tool, not a production server.

This walkthrough continues from [Build your first algorithm](../first-algorithm/index.md). It uses that tutorial's JAR,
metadata-only parameter ZIP, and decoder so every input and expected decision is known.

## Before you start

Confirm that these files exist:

```bash
cd /tmp/hv-first-algorithm

test -f target/example-document-ranker-1.0.0.jar
test -f runtime/example-document-ranker.parameters.zip
```

For another algorithm, substitute its JAR, embedded algorithm name, parameter ZIP, and decoder-compatible examples.
The UI uses the definition's `decoder_factory_classname` and `test_decoder_parameters`; it does not infer an input
schema from the public algorithm interface.

## 1. Add one recorded example

The source path is a directory. The indexer recursively reads `.json`, `.jsonl`, `.ndjson` and their gzip variants.

```bash
mkdir -p runtime/examples

cat > runtime/examples/example.jsonl <<'JSONL'
{"example_id":"example-001","shared":{"query":"sample"},"actions":[{"action_id":"doc-b","title":"Beta"},{"action_id":"doc-a","title":"Alpha"}]}
JSONL
```

This is the same shape accepted by the tutorial decoder. A source line must be a JSON object, and the decoder must
return exactly one example for it.

## 2. Start the browser debugger

```bash
hv algorithm serve \
  --ui \
  --algorithm-jar target/example-document-ranker-1.0.0.jar \
  --algorithm-name example-document-ranker \
  --parameter-path runtime/example-document-ranker.parameters.zip \
  --source-path runtime/examples \
  --port 12004
```

Wait for both of these messages:

```text
Demo UI enabled at http://127.0.0.1:12004
Examples loaded: 1
```

Open `http://127.0.0.1:12004/`. The page should show:

- `example-001` in the example list;
- runtime identity `example-document-ranker@1.0.0@tutorial`;
- `doc-a` at rank 0 with score `2.0`;
- `doc-b` at rank 1 with score `1.0`.

The final component, `tutorial`, comes from the ZIP's `algorithm-parameters.json`. The example factory needs no
trained weights.

## 3. Edit and rerun the example

Open **More** in the pane, select a path in the input editor, change a value, and choose **Run**. The server
decodes and executes the edited object. **Reset** restores the source input in that pane. Choose **Run** again
to refresh its results. For a record that embeds JSON in a string, the editor exposes its parsed fields.
The equivalent CLI path uses a virtual `__json` suffix on the string member, such as `.payload__json.query`.

The UI also exposes the raw input and structured output. Use those views to answer a specific question—such as which
action ID moved or which score changed—rather than treating a visually plausible ordering as a correctness test.

Stop the process with Ctrl+C when finished.

The default host is `127.0.0.1`. Bind another interface only when a local container or another machine must reach the
debugger:

```bash
hv algorithm serve ... --host 0.0.0.0 --port 12004
```

That exposes an unauthenticated debugging API, including algorithm metadata and request execution, on every interface.
Use it only on an isolated development network with an external access boundary; do not use this command as a
production server.

## Compare more than one local runtime

Use `--local-runtime-config` instead of the three single-runtime artifact flags when you need side-by-side comparison.
Paths are resolved relative to the configuration file, and unknown fields fail loading.

```json
{
  "runtimes": [
    {
      "algorithm_jar": "../target/example-document-ranker-1.0.0.jar",
      "algorithm_name": "example-document-ranker",
      "parameter_path": "example-document-ranker.parameters.zip"
    },
    {
      "algorithm_jar": "../target/example-document-ranker-1.1.0.jar",
      "algorithm_name": "example-document-ranker",
      "parameter_path": "example-document-ranker-candidate.parameters.zip"
    }
  ]
}
```

```bash
hv algorithm serve \
  --ui \
  --local-runtime-config runtime/local-runtimes.json \
  --source-path runtime/examples \
  --port 12004
```

Each entry needs a JAR, an algorithm name and a parameter source (directory or ZIP). An optional `algorithm_override` path applies the same
definition-patch semantics used by the offline lifecycle.

## Compare fixed compositions

To compare a root with different shared artifacts or slot bindings, prepare two fixed-composition documents
in the [prediction CLI format](../../reference/cli/index.md#4-predict). Repeat `--composition` on the same server.

```bash
hv algorithm serve --ui --port 12004 \
  --composition runtime/baseline.json \
  --composition runtime/candidate.json \
  --source-path runtime/examples
```

Choose one composition in each pane and use the same example in both. **Details** shows each composition's
bindings, child identities, algorithm definition and parameter metadata. To check what actually served a
recorded request, supply `--slot-assignments-json-path` with the path used by the log, such as
`.debug__json.slot_assignments`. In a recorded view, **Served by (recorded)** shows those original assignments.
The local composition identifies the algorithm used to execute the replay.

## Reproduce a comparison

Each pane has its own example picker, runtime selector, controls, **Run**, and **Reset**. Keep the example
and inputs identical to isolate a runtime change, or keep the runtime identical and vary the query or example.
Rank movement compares the right pane with the left. Clicking a card shows the ranks, scores and decision
JSON, including metadata supplied by the algorithm.

The product Search example declares `query` and `k` as controls. With the server from
[Run the example product algorithms](../first-run/index.md) on port 12001, these commands list example indices and rerun the first example with two edited controls.

```bash
hv demo examples --url http://127.0.0.1:12001 --limit 3
hv demo metadata --url http://127.0.0.1:12001
hv demo run --url http://127.0.0.1:12001 --example 0 \
  --control 'query=wooden helicopter' --control k=2 --top 2
```

`--example` uses the zero-based **index** from the listing. `example_id` identifies the decoded request.
The compact response includes each selected view's top actions and, for Search, `eligible_count` before
truncation. A grouped TopK run keeps the top actions per theme. Use `--full` for complete results, or repeat
`--view` with the desired view IDs. For Search, `--view-controls` accepts a JSON object mapping algorithm view
IDs to arrays of filter edits, so you can compare different selections on the same request.

Open the returned `share_url` to reproduce an edited run of one or two views. The browser URL also records its two
example indices, views, and shareable edits separately. It refers to examples and runtimes on that server.
Edits that require posting the whole example, such as an array-index edit in the JSON editor, stay local.
To make a comparison the server's opening page, pass the query portion of its URL (without the leading `?`)
to `--ui-start-query`. For the product example a starting query could be
`'example=0&compare_example=1&control=query%3Dwooden%20helicopter'`.

## Add display metadata only when needed

`--action-metadata-path <directory>` can add names, image URLs, and arbitrary JSON fields to result cards. Each record
must have a non-empty `action_id`. In TopK workflows, per-decision `metadata.action_name` and
`metadata.action_image_url` take precedence over the metadata file. An optional nonblank `metadata.action_label` is
shown on the card. Missing display metadata still allows inspection by action ID. These fields affect presentation.

The UI stores indexed examples and optional action metadata in a local SQLite cache. By default the cache has a
deterministic path under the operating system's temporary directory. Use `--demo-sqlite-path <file>` when you need to
control or delete that cache explicitly.

## Know what this proves

This workflow proves that the selected artifacts can load, the offline decoder can decode the chosen record, and the
algorithm can produce a result in the local debug runtime. It does not prove that a containing application's request
adapter, live dependencies, concurrency, or failure behavior are correct.

The browser process also exposes `GET /health`, `GET /api/metadata`, and `POST /predict`. For headless debugging, omit
`--ui` and the UI-specific source and metadata flags. Local artifact mode
uses a batch/offline execution context; production execution remains a Java application integration.

Next, [embed Hotvect in a Java application](../application-integration/index.md) or use
[feature audits](../feature-audits/index.md) when the question is about computed feature values rather than the final
decision.
