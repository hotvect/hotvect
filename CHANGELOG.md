# Hotvect Changelog

This changelog focuses on user-visible changes. For a complete history, see `git log`.

## 12.11.0

- Managed Databricks Spark state generation supports static Unity Catalog table inputs, Databricks Workspace ZIP
  transport for driver bundles, and exact-predecessor admission for patches that require published history.
- Training ticks read algorithm definitions from EMS, verify replay coverage from parameter listings, and drop
  unneeded artifact/parameter hashes. EMS records an algorithm's own definition and those of the private dependencies
  it reaches, not every algorithm in its JAR; `hv exp algorithm backfill-definitions` records missing or differing
  definitions.
- `hv exp algorithm train` trains only the root and its private children. Every shared dependency must already be
  `ACTIVE` with suitable published parameters, including one registered with the root's JAR URI.
- Maven module POMs inherit `${revision}${changelist}` via `flatten-maven-plugin`, keeping child POMs out of version
  bumps.
- Merged `v11` fixes through `11.7.2`:
  - Log fatal `Error` failures during scheduled live serving snapshot refreshes before rethrowing.
  - All roots in one serving snapshot now agree on whether a shared optional EMS slot exists until the next refresh.
  - Stacked ranking features now call each bulk scorer once per nonempty request and use each candidate's own score and
    decision metadata, rather than the last candidate's.

## 12.6.0

- Trainable definitions can declare static `source_data` entries (`uri` and optional `data_prefix`), such as a
  pretrained checkpoint. Hotvect mounts them like static state inputs and renders their local directories into
  `training.command` as `{{ source_data_paths.<name> }}`. Windowed trainable `source_data`, which was previously
  ignored, now fails; declare windowed training inputs in `train_data_spec` or `test_data_spec`.
- Demo controls use one server operator for parsing, validation and JSON pointer edits in both the browser and CLI,
  preserving arrays and JSON-in-string fields. Editing declarations live under `demo.request_controls`;
  core Search facets expose `control_id` to map filters to declared request controls.
- Search comparison columns now render each algorithm's own filters, refinements and collapsible category navigation.
  Filter selections stay with their pane and algorithm.
  Search runtimes may declare different filter controls. URLs and `hv demo run --view-controls` reproduce both sides.
  Category trees sit on the left of each column; example browsing and advanced tools use compact per-pane menus.
- Each comparison pane is now independently controlled with its own example selector, algorithm selector, primary
  controls (for example the Search query box), **Run**, **Reset** and **More** tools. Any pane can
  switch examples or algorithms independently, allowing side-by-side comparison of different algorithms on the same
  example, the same algorithm across two customers' examples, or different queries and filters. Share URLs hold the
  baseline pane in `example`, `edits` and `view_controls` and the comparison pane in `compare_example`, `compare_edits`
  and `compare_view_controls`; nothing is inherited between panes, a link naming more than two `view`s fails, and
  `hv demo run` prints a `share_url` for runs of up to two views.

- Add `Search`, a `TopK` that answers a query and returns `SearchResponse` with the typed `eligibleCount`. Local
  serving, offline prediction (`eligible_count`), `HotvectServingRuntime.invokeSearch`, root validation and the demo
  support it.
- `SearchResponse` carries an ordered `filters` list. Each entry names a semantic filter ID and may provide
  request-specific labels and selectable values with counts, optionally sectioned by ordered groups. The demo and
  offline prediction outputs include it.
- `SearchResponse` carries `metadata`, an ordered `Map<String, Object>` for the consuming application (like ThemedTopK
  action-list metadata), separate from diagnostic `additionalProperties`. Offline prediction and the demo emit it; the
  demo shows it in the pane summary and projects it as the response's `extra_data`.
- All TopK decisions support consumer `metadata` (`Map<String, Object>`) for per-result fields such as labels, badges
  and display text. Offline prediction and the demo preserve it separately from diagnostics; the demo projects
  it as each candidate's `extra_data`. Existing decisions without metadata keep their output shape.
- Add `InteractiveSearch`, a `Search` that returns `InteractiveSearchResponse` with ordered `suggestions`: complete
  proposed next searches beyond the exposed filters. Each assigns every primary and filter control and may keep or
  change the query and any filters (for example widening a category or matching boots for a coat search). Each has a
  label, optional detail and count; values use stored request units. Plain `SearchResponse` carries no suggestions. Local serving,
  `HotvectServingRuntime.invokeInteractiveSearch`, root validation (which rejects mixing Search and InteractiveSearch
  variants) and offline prediction (which always writes `suggestions`) support it. The demo runs it as an
  `interactive_search` workflow, validates suggestions against the declared controls and renders
  them inline in the pane's filter bar as subtle pills alongside filters and refinements; clicking a suggestion updates
  that pane and shows **← Back** in the pane to restore its previous search. Plain Search panes have no suggestions.
  Suggestions are delivered as a `CompletableFuture<SearchSuggestions>` (suggestions plus their own
  `additional_properties`) so results can be shown before slow suggestions complete; serving keeps the algorithm
  generation leased until the future completes, and offline prediction waits for it. The demo's
  `/api/demo/compare-stream` returns NDJSON: results first, then one suggestions (or error) line per pending view.
- Name demo panes Left/Right independently of their selected algorithms; distinguish numeric example indices from
  decoded string example IDs. Shared comparison requests apply late results and suggestions independently per pane.
- Add optional `demo.request_controls` to algorithm definitions so interactive tools can edit declared request inputs:
  labelled `single_select` options, string/integer lists, keyed string lists (`[{key, value[]}]`), and
  `number`/`integer` values with a display `scale`, placed
  as `primary`, `filter`, `refinement` or `advanced`. Search responses choose which `filter` and `refinement` controls
  are shown and their order per request; the demo renders each offered `refinement` value as a one-click toggle chip.
- The algorithm demo derives its Ranker, TopK, Themed TopK, Search or Interactive Search workflow from the loaded runtimes, renders their
  request controls (`primary` controls in each pane's toolbar, Search `filter` controls as response-ordered chips above the
  results with response-provided values and counts). Edited examples run exactly as edited.
  Result views are titled by hyperparameter ID, so compositions that differ only in `hyperparameter_version` are
  distinguishable.
- Add `hv demo examples`, `hv demo run` (`--set PATH=JSON_VALUE`, `--control ID=VALUE`, `--view`) and
  `hv demo metadata` for scripting a running demo.

## 12.4.0

- Slot replay declares its own evaluator policy, including disabled defaults and external metric projects. It shares
  metric execution and definition fingerprints with training, while frozen policies and project snapshots survive
  uncertain submissions and retries. Submission recovery and retry eligibility use the shared job helpers.

- Slot replay uses its own aware UTC `evaluation_cutoff_time = E` and request-log window
  `[E - lag - window, E - lag)`. Targets, recovery rows, state directories, and reports use this field;
  model training and held-out tests retain `training_cutoff_time`.
- Slot evaluation: `hv schedule evaluation tick|status|explain` replays logged serving selections against exported EMS
  history in one SageMaker job per slot and `evaluation_interval`, and publishes one report with coverage and
  per-composition metrics. It uses its own append-only recovery snapshots and never runs training or calls EMS.
  `hv schedule evaluation backfill --from ... [--through ...]` submits missing periods once, independently of ticks. See the
  [guide](python/hotvect/mcp/bundled_docs/docs/guides/slot-evaluation/index.md).
- Offline prediction: `--ems-history` (from `hv exp history export`) with `--request-time-json-pointer` predicts each
  record with the composition recorded in its `__serving_selection`, instead of assigning it again; `--ems-state`
  still assigns records against one pinned snapshot. `--debug-data-json-pointer`, or `debug_data_json_pointer` in
  slot request specifications, locates the complete debug object or JSON-encoded object. With a nested payload,
  the application decoder receives the original record unchanged. Missing or unprepared selections remain visible
  as coverage gaps; malformed payloads fail.
- Standard evaluation omits ROC AUC and PR AUC when all rewards belong to one class. Previously ROC AUC raised an error
  and PR AUC reported 0.0, in training and backtest evaluation as well.

## 12.3.0

- Add independently generated patches, ordered state histories, and per-record historical shared-state selection.
- Snapshot and patch generators both receive `sources` (`SourceData`) and `destinationDir` (`Path`); patches add
  `baseTrainingCutoffTime`. Serialized requests use `sources` and `destination_dir` for both commands.
- Training continues to use the same `algorithm_source`, composition/EMS flags, and source manifest as prediction.

## 12.2.0

- Training and evaluation share evaluator execution and immutable Python project bindings. Local projects are frozen
  in execution manifests for regular and scheduled SageMaker jobs without changing dependency definitions.
- Prediction inputs use the same UTC `window`, `lag`, `partition_duration`, and committed-partition rules as training.
- Python trainers record selected dependency parameter IDs for exact state-metadata lookup. State generation packages
  `generate-state-metadata.json` with the state; cached, reused and bound dependencies retain the report, and missing
  selected state reports fail explicitly.
- Training job recovery uses one status and retry policy. Only retryable failed jobs are retried; stopped jobs
  remain terminal.

- Document the v11-to-v12 cutoff migration, staged EMS schema upgrade and patched v11 registration writers in the
  [bundled migration guide](python/hotvect/mcp/bundled_docs/docs/migrations/v11-to-v12/index.md).
- Scheduled code-only private dependencies inherit their consumer's cutoff and are packaged with it without invented
  input windows or separate empty jobs. Daily QA discovery and inferred stage inputs honor `test_data_spec.partition`;
  non-daily input inference requires explicit source paths.
- Manual training retry/backfill submits each ready job once, independently of automatic tick recovery and retry
  budgets. Worker source manifests and job outputs remain in S3; manual commands do not persist recovery snapshots.

- Training generations use the aware UTC `training_cutoff_time` throughout the CLI, worker plans,
  command templates, parameter metadata and EMS registration. Source windows remain half-open
  before the cutoff after lag; `test_data_spec.window` selects held-out data forward from the cutoff.
  Test lag must be zero. Forward test readiness never moves the generation cutoff.

- State generation: `SnapshotGenerationRequest` now exposes `java.nio.file.Path` for source files and a
  `destinationDir`, always a directory that Hotvect creates before the call, in place of the file-or-directory
  `destination`. It no longer carries `inputProvenance`; Hotvect still records it in the parameter metadata and
  generators read the input windows from the algorithm definition and `trainingCutoffTime`. The `generate-snapshot --request`
  JSON uses `destination_dir` and drops `input_provenance`. The deprecated `StateGenerator` keeps `File`. This
  replaces the request shape released in 12.1.0.
- Committed inputs: a partition directory label is now the START of its half-open interval `[label, label +
  partition_duration)`, so daily `dt=YYYY-MM-DD` with `P1D` covers exactly that day and a 15-minute window needs
  three 5-minute partitions. Producers write `_SUCCESS` when the interval closes. This replaces the end-label
  convention of 12.1.0; `inputs.<source>.partitions[].label` in parameter metadata now records start labels.
- State generation: `SnapshotGenerationRequest` carries `Map<String, SourceData> sources` in place of
  `sourceFiles`. `SourceData` (package `com.hotvect.api.algodefinition.input`) is either `Partitioned(root,
  partitionDuration, partitions)`, whose `Partition(path, start)` entries carry the partition's start time, or
  `Unpartitioned(root)` for static data. The request JSON (`generate-snapshot --request`) uses
  `sources` with `{"root"}` or `{"root", "partition_duration", "partitions": [{"path", "start"}]}` and rejects other
  shapes. A `SnapshotGeneratorFactory` rejects daily `number_of_days`/`lag_days` sources; declare `window`, `lag` and
  `partition_duration`, or only `data_prefix` for static data. The deprecated `StateGenerator` still receives the
  partition directories (or the static root) and keeps daily sources. The example product catalog is now a static
  source.
- Deprecated: `state_output_filename`. Omit it; the destination is the algorithm's parameter-source directory. It is
  still honored with a warning.
- Pipeline templates (`training_command`, output and cache paths) fail on undefined variables instead of rendering
  them empty. Replace the removed `{{ last_test_time }}` with `{{ training_cutoff_time }}`.
- QA performance judgments: `p99_ms` is now milliseconds (it was nanoseconds), and `peak_rss_gib` is renamed
  `peak_heap_gib`, the mean sampled peak JVM heap in GiB. The underlying `system` comparisons keep nanoseconds and
  bytes.
- Configuration: `HOTVECT_CONFIG` selects the configuration file, between `--config-path` and
  `~/.hotvect/config.json` in precedence. It replaces the user file without merging, must name an existing file, and
  is inherited by child `hv` commands.
- `hv qa candidate start|resume`: `--stage` and `--until` accept only known stage names, and a run resolves only the
  inputs its requested stages need (encode target, test date, S3 discovery, EMS parameters). `resume` resolves newly
  needed inputs and fails if a reference's resolved ref, commit or version changed; a rebuilt JAR is accepted.
- `hv qa`: `exact` accepts a shared `--parameter-source` (or `qa.run.execution.parameter_source`) and rejects
  per-reference parameters. `encode_algorithm_name` no longer defaults to `algorithm_name`.

## 12.1.0

- Parameter reuse: local and SageMaker `train` and `backtest` reuse compatible parameters published to the shared
  `parameter_store`, so an expensive child is trained once and reused by later parent runs. The worker checks
  compatibility and selects the artifact; definitions need no parameter paths. A child's outputs can be published
  once its own required work succeeds, even if a later parent fails.
- Scheduling: `hv schedule training tick|status|explain` reconciles committed inputs, published parameters and
  SageMaker jobs. Private children reuse or train with the parent; shared children are trained only by their own
  EMS targets. `hv exp algorithm train` submits one initial package training job for an already-registered algorithm.
- Shared dependencies keep one exact child name/version offline and online, use the child's own registration and
  parameter publication, and refresh without a slot. Parent bundles supply only private children, with no
  compatibility fallback. A changed child parameter rebuilds the affected runtime parents, not their trained models.
- Requires training images built from this release and EMS 15.0.0 or later. Only complete parameter snapshots are
  supported: `patch_interval`, `assumed_delay`, `read_by` and `patch_window` are rejected. See the
  [release notes](python/hotvect/mcp/bundled_docs/docs/whats-new/training-reuse/index.md).

## 11.7.0

- Optional slot dependencies: declare a slot-backed dependency as `{"scope": "slot", "optional": true}` for an
  algorithm that can run without it. Read it with `AlgorithmDependencies.optional(name, typeToken)`, which is empty
  when unbound. A fixed composition may omit the binding, and an EMS HTTP 404 for the slot leaves it unbound in a live
  snapshot. Other EMS failures, a missing root slot, and any slot that a reachable declaration marks required still
  fail. Runtimes, parsers and training workers older than 11.7.0 reject the new declaration shape.

## 11.6.0

- Offline Python projects: package `src/main/python` as `python/` in the algorithm JAR. Hotvect discovers the project
  automatically and uses its locked uv environment for training and custom evaluation. Existing files under `python/`
  are now treated as a project and must belong to a complete locked uv project for training or custom evaluation.
- Evaluation: algorithms can add or replace metrics with project-relative Python functions, disable individual
  built-ins, or select custom metrics only. Declarations stay local to each algorithm, and full-ranking NDCG is
  reported as `ndcg_at_all`. Custom metrics appear in quality exports, comparisons, and plots.
  `hv algorithm evaluate --algorithm-jar ... --algorithm-name ...` runs the algorithm's evaluation on saved
  predictions locally or on SageMaker and accepts the same evaluation overrides as backtest.
- Project sources use uv-style strings for local directories and ZIP/tar archives, Git URLs with optional
  commit/tag/branch refs, and S3/HTTPS archives. Optional `#subdirectory` and archive `#sha256` fragments are supported.
  Sources resolve once per output cache; SageMaker submissions freeze remote sources and stage local projects.
- Training uses `training.command` with optional `training.project`. Register custom evaluators in
  `evaluation.functions` and select built-ins in `evaluation.metrics`. Each evaluator returns its own metric
  names, including for a single metric. Training and evaluation projects own their locked dependencies.
  Root and dependency projects travel through the SageMaker source manifest with recorded source provenance.
- Deprecate top-level `training_command` in v11 while retaining support. Definitions and override fragments normalize
  it before merging and reject both spellings in the same input. SageMaker sends command-only trainers as
  `training_command` so released workers can run them. Python project stages and one-shot algorithm-declared
  evaluation require a v11 worker from 11.6.0 onward.
- Quality comparisons check recorded evaluation-definition fingerprints, covering effective metric selection,
  functions, arguments and project contents. Multi-day checks apply only to records contributing the compared quality
  metrics on paired dates. Project extraction preserves executable bits and includes them in cache identity.

## 11.5.0

- ONNX scoring: add the `hotvect-onnx` algorithm module with generated feature types and bulk/streaming scorers, plus
  ONNX Runtime model loading and heap or direct tensor inputs in `hotvect-online-util`.
- ONNX model construction: reject unsupported input ranks and tensor capacities before copying parameter files;
  streaming scorers consume transformer batches unchanged, so generated transformers must use the configured
  inference batch size.
- Scorer lifetime: CatBoost and ONNX parallel scorers now finish sibling batch work before returning or propagating a
  failure, so serving can safely retire a model after the invocation exits.

## 11.4.0

- Composed offline training: bind the pipeline's effective root definition and freshly trained parameters to the same
  fixed-composition or EMS snapshot source used for prediction and performance testing.
- SageMaker training: consolidate the root JAR, effective definition, and dependency source in the common offline
  source manifest, including additional domain-model JARs for direct sources. Existing S3 URIs pass through unchanged;
  local root artifacts referenced again in a composition are uploaded once. Deprecate `s3_uri_algorithm_jar` and
  `s3_uri_algorithm_definition`, retaining existing-job and older-image compatibility with warnings.
- Offline parameter loading: use local parameter directories in place and preserve their files after execution.
- Algorithm factories: support non-composite factories that implement only `create(...)`.

## 11.3.0

- Python trainers: add shared algorithm-definition DTOs and readers for effective definitions and direct state-dependency metadata.

## Unreleased from the 10.46.2 source line

- SageMaker training: consolidate the root JAR, effective definition, and dependency source in the common offline
  source manifest. Existing S3 URIs pass through unchanged; local root artifacts referenced again in a composition
  are uploaded once. Deprecate `s3_uri_algorithm_jar` and `s3_uri_algorithm_definition`, retaining existing-job and
  older-image compatibility with warnings.

- Performance sampling: continue past filtered input sweeps and consider records from the required additional files
  even after reaching the candidate target, while keeping the retained sample bounded.
- Composed offline execution: apply CLI overrides before checking effective execution settings across roots.
- Offline prediction: permit algorithms without a reward factory when examples have no outcomes; labelled examples
  still require a configured reward function.
- State generation: allow generator-only definitions in the Python pipeline's `parameters` target without a dummy
  runtime algorithm factory.
- Offline prediction: capture active EMS state with `hv exp snapshot export` and replay only its pinned snapshot
  document (or a synthetic document) with per-record assignment. Prediction no longer reads EMS or requires EMS
  credentials, and records the snapshot URI in its metadata.
- Offline prediction: run one fixed composite graph from a strict local composition document, without EMS assignment,
  salts, shards, or variants.
- Experiment management: document the standalone EMS control plane, deployment, domain model, and client boundaries in
  the Hotvect docsite while keeping the server implementation and release lifecycle in the EMS repository.
- EMS clients: remove the deprecated campaign forced-assignment API and response field. User forced assignments remain
  supported.
- Online assignment: avoid Guava APIs unavailable in Spark's runtime so the shared variant assigner remains usable from
  the EMS Spark UDF.
- Java API: provide algorithms that own local state with a private local-storage allocator, while keeping runtime paths and namespacing inside Hotvect.
- Offline pipeline: dependency pipelines now derive their data-dependency target from runtime context instead of always using `parameters`. A dependency is prepared/declared with `evaluate` (so its `test` data is included) when the child enables a downstream stage (`predict`/`evaluate`/`performance-test`) via `hotvect_execution_parameters`, or when the parent runs on a Hotvect 9 training image (which always evaluates child algorithms). This fixes missing child `test` data dependencies on the Hotvect 9 fleet.
- Ranking transformers: remove the transform-time candidate/action count check so existing chunked ranking scorers keep working while the deprecated request path is still supported.
- Docs: add a guide for the offline pipeline stages (`generate-state`, `encode`, `train`, `predict`, `evaluate`, `performance-test`).
- Security: remove `shell=True` usage from dependency inspection tooling and avoid shell execution in build helpers.
- Algorithm definitions: reject self-dependencies (fail fast with a clear error).
- Algorithm definitions: validate JAR-embedded definitions against the committed online contract before applying
  offline overrides; `hyperparameter_version` is accepted only through an explicit offline override.
- Java API: restore `score(ComputingRankingRequest)` on `ComputingBulkScorer`, including CatBoost feature-store response propagation, so downstream algorithms can use the score-first API again without rebuilding `BulkScoreResponse` manually.
- CatBoost: standardize model parameter path resolution (and keep the decompression pipeline consistent).
- Offline CLI: add unordered sharded `audit` output alongside sharded `predict`, and reject meaningless ordered multi-shard combinations.
- Evaluation: speed up Python `evaluate` and allow one-shot SageMaker evaluation from cached prediction outputs.
- CLI: rewire `hv serve` onto the unified algorithm server, add `hv serve --ui` for the browser debugger on the same backend, and add `hv worker serve` for worker-only HTTP debugging.
- CLI: add `hv docs` for JSON-only bundled-doc lookup without MCP setup; default docs search to scan-based and keep SQLite indexing opt-in.
- CLI: add the canonical `hv algorithm`, `hv qa`, `hv exp`, `hv config`, `hv metrics`, `hv results`, and `hv data`
  command tree. Existing direct algorithm commands and the `hv-qa` and migrated `hv-ext` commands remain
  temporarily available and print a warning with the canonical replacement. `hv-ext compare-jsonl` and
  `hv-ext catboost-convert` remain low-level extension commands.
- Python packaging: remove the unused Python-hosted full-algorithm LitServe stack and its dependency footprint. The
  worker-only `hv worker serve` debugger remains available.
- Docs: add a performance benchmarking and optimization guide covering benchmark taxonomy, calibration-first realtime perf testing, optimization ordering, and machine-type guidance.
- CatBoost: align null TEXT encoding between training and scoring by using the standard missing-text sentinel; retrain CatBoost models with TEXT features if you need exact null-text parity from training through serving.

## 10.5.0

- Added Hotvect MCP stdio server (`hv-mcp`) and expanded MCP tool coverage for `hv`/`hv-ext`.
- Demo UI: major usability improvements (JSON tree rendering/search, better metadata headers, caching, and E2E coverage).
- Python: lazy import of optional SageMaker training dependency, removed deprecated `six`, and various correctness fixes.

## 10.4.8

- Python: add `torch` extra for optional PyTorch dependencies.
- Demo UI: additional UX improvements (expanded views and browsing/search refinements).

## 10.4.7

- Java API: restore `Request.getShared` for backwards compatibility.

## 10.4.6

- Build: refresh Python lockfile for the released version.

## 10.4.5

- Docs: reorganize design notes under `docs/design` and fix MkDocs nav/links.
- Build: align parent versions and remove stale/deprecated API surface.

## 10.4.4

- Version bump to 10.4.4 for both the Java JARs and the Python package.
- Dependency bumps: Jackson 2.21.0, Logback 1.5.25, Micrometer 1.16.2, AWS SDK S3 2.41.13, JUnit Jupiter 6.0.2.
- `hv data dependencies list`: sanitize git refs when creating per-ref scratch directories (avoids accidental nested paths and temp-dir failures for refs like `feature/foo`).
- Build/test: run Mockito with a `-javaagent` during Maven tests (avoids brittle self-attach on newer JDKs).
- Tests: make the public-S3 downloader test opt-in via `HOTVECT_RUN_NETWORK_TESTS=true` (unit tests run offline by default).

## 10.x (10.0.0 .. 10.4.3)

- Added TensorFlow support (`hotvect-tensorflow`) including TFRecord encoding utilities.
- Added unified Python "direct worker" IPC and related CLI/debugging utilities (including `hv serve` for local debugging).
- Added/expanded CLI features such as `--log-features` (feature auditing during prediction) and improved `hv performance-test`.
- Added/expanded `hv data dependencies list` tooling (safe defaults, JSON output, sampling/resume, better concurrency).
- Added/expanded AWS SageMaker backtest/training configuration support driven by algorithm definitions.
- Build/tooling updates: JDK 21 baseline and assorted dependency updates across modules.

## 9.30.0

- v9 line snapshot (historical baseline for the `v10` branch before merging in the v10 series).
