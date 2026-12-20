# Hotvect Algorithm Demo

Local algorithm loading, HTTP execution, offline-example decoding, and optional browser UI.

## Usage

Build:

```bash
mvn -q -DskipTests package
```

Run the demo UI:

```bash
java -jar target/hotvect-algorithm-demo-*-jar-with-dependencies.jar \
  --algorithm-jar /path/to/algorithm.jar \
  --algorithm-name <algorithm_name> \
  --parameter-path /path/to/parameters \
  --ui \
  --source-path /path/to/examples_dir \
  --action-metadata-path /path/to/action_metadata_dir \
  --default-select-json-path .shared.query \
  --max-request-mib 256
```

Or load multiple local runtimes from JSON and switch between them in the UI:

```bash
java -jar target/hotvect-algorithm-demo-*-jar-with-dependencies.jar \
  --local-runtime-config /path/to/local-runtimes.json \
  --ui \
  --source-path /path/to/examples_dir
```

Or load one complete, fixed composition. This is the local mode for a root algorithm that has
`shared` dependencies: the JSON names the exact root and child JAR/parameter artifacts to use.

```bash
java -jar target/hotvect-algorithm-demo-*-jar-with-dependencies.jar \
  --composition /path/to/fixed-composition.json \
  --ui \
  --source-path /path/to/examples_dir
```

`--composition` is mutually exclusive with `--algorithm-jar`, `--algorithm-name`,
`--algorithm-override`, `--parameter-path`, and `--local-runtime-config`. It executes using the
same `BATCH/OFFLINE` context as the recorded-example endpoints, so it is suitable for local
inspection and offline-parity checks rather than a substitute for a production online runtime.

Repeat `--composition` to compare compositions, for example two `slot_bindings` choices for the same
slot, or algorithm configurations distinguished by `hyperparameter_version` in `root_definition`. Each composition
becomes its own runtime and result view, titled by its hyperparameter ID and parameter ID; views whose titles collide
are prefixed with the composition file name so the distinguishing part stays visible in narrow selectors.
Each composition loads its own artifact classloaders. If several compositions contain a JAR that loads a native
library (for example DJL tokenizers), supply that library's classes once with `--domain-model-jar`.
`/api/metadata` reports each runtime's `composition_path`,
`slot_bindings`, and recursive `dependencies` (with `slot: true` for slot-scoped dependencies), and the
column **Details** panel shows the same information.

When artifact JARs rely on application/domain-model types or service-level libraries that are not
packaged in the individual artifact, pass the same parent JARs used by offline execution. The
option may be repeated; all supplied JARs are loaded above every algorithm artifact:

```bash
  --domain-model-jar /path/to/domain-model.jar
```

Headless API-only mode uses the same demo executable without `--ui`:

```bash
java -jar target/hotvect-algorithm-demo-*-jar-with-dependencies.jar \
  --algorithm-jar /path/to/algorithm.jar \
  --algorithm-name <algorithm_name> \
  --parameter-path /path/to/parameters \
  --max-request-mib 256
```

`hotvect-algorithm-demo` owns local runtime loading, selection, identity, HTTP lifecycle, the recorded
`ExampleDecoder` path, and the `POST /predict` debugging endpoint.

`--parameter-path` accepts either a local parameter source directory or a ZIP package. Use the directory for local
debugging; ZIP packages remain the portable distribution format.

When `--local-runtime-config` contains multiple runtimes, the UI exposes one algorithm comparison view per
`algorithm_runtime_id`. One available view renders one result column; two selected views render a side-by-side
comparison. The UI routes are:

- `GET /api/demo/examples`
- `GET /api/demo/examples/{example_index}`
- `POST /api/demo/run`
- `POST /api/demo/compare`
- `POST /api/demo/compare-stream`
- `POST /api/demo/controls`
- `POST /api/demo/predict`

Each comparison pane is self-contained and owns its example selector, algorithm selector, primary controls (such as the
Search query box), **Run**, **Reset**, **More** tools (advanced controls and the JSON-path editor), filter/refinement bar, category navigation and selections.
You can compare different algorithms on the
same example, the same algorithm across two different examples, or different queries and filters side by side.
Interactive Search suggestions with `placement: "filter"` appear as plain recommended-filter chips above the
**Try instead** row. Omitted placement, or `placement: "alternative"`, puts relaxations and pivots in **Try instead**.
The row is absent when there are no such alternatives; additive filters do not use its sparkle styling.
Each suggestion assigns a complete new value for every primary and filter control, so it may keep or change the query
and any filter selection without carrying stale values forward. Clicking one runs that search; **← Back** restores the
previous state in that pane. The demo rejects suggestions that omit a primary or filter control, assign an undeclared
or advanced control, or provide an invalid value.
Plain Search panes show filters and counts, without suggestions.

The panes are named **Left** and **Right**, independently of the algorithms or customers selected.
Rank movement in the right pane is relative to the left pane, not necessarily a baseline algorithm.
`example_index` is the zero-based position in the loaded examples; `example_id` is the string identity decoded
from the example. The existing URL keys `example` (left) and `compare_example` (right) both contain **indices**,
as does the CLI's `--example EXAMPLE_INDEX`; they do not accept string example IDs.

The browser uses `POST /api/demo/compare-stream` with the same JSON request as `/api/demo/compare`.
Its response is `application/x-ndjson`: the first line contains results and filters, with
`suggestions_pending: true` on each pending run and, when an indexed example was edited,
`input_changes_pending: true`. Later lines contain either `{view_id, suggestions, additional_properties}` or
`{view_id, error: {message, details}}` for suggestions, or
`{type: "input_changes", view_id, input_changes}` for rank changes against the original example.
These lines may arrive in any order. Each pane ignores updates for its superseded searches, independently of
the other pane. Suggestion or input-comparison failures are displayed without removing the search results.
`POST /api/demo/compare` remains a blocking JSON response for CLI and other non-streaming clients.

Use `--ui-start-query` to set the starting examples, views, queries and filters using the query portion of a
demo share link (without the leading `?`), for example:

```bash
hv serve ... --ui --source-path /path/to/examples \
  --ui-start-query 'example=0&compare_example=1&control=query%3Dtrainers'
```

The bare `/` URL redirects to that state. An explicit share link overrides it. Repeated `view` parameters select
the two algorithms; `edits`, `compare_edits`, `view_controls` and `compare_view_controls` keep each pane independent.

The collapsible category tree sits on the left of each pane's filters and products. Example browsing and **More**
open as popovers from each pane's header.

`GET /api/demo/examples` accepts an optional integer `limit` from 1 to 100 (default: 100).
Malformed or out-of-range values return HTTP 400.

The raw execution route is `POST /api/demo/run` and selects a runtime via `algorithm_runtime_id`.
All examples must be decoder-runnable by the selected runtime. The compare UI does not support raw serving logs that
omit the feature payload required by the algorithm decoder.

For direct edits, send `edits` as a nested JSON object with the same merge semantics as `override_json`, without
stringifying the object inside the request. For example:

```json
{
  "example_index": 0,
  "edits": {
    "features": {
      "shared_features": {
        "data__json": {
          "request_features": {"query": {"query_string": "example-brand-a"}}
        }
      }
    }
  }
}
```

UI-only options describe where the recorded example keeps request-specific data. Paths use the machine form shown
by the JSON editor, including `__json` segments for JSON-in-string fields:

- `--slot-assignments-json-path` selects the recorded per-slot assignments, for example
  `.example_debug__json.slot_assignments`. `POST /api/demo/compare` then includes
  `recorded_slot_assignments` (`slot`, `variant_id`, `algorithm_id`, `hyperparameter_version`, `parameter_id`), or
  `null` when the example has none. Malformed assignments return HTTP 400. The UI shows them in the online column's
  **Details**.

`POST /api/demo/compare` includes `input_changes` when an indexed example was edited. It compares the edited
ranking with the original example using the same algorithm runtime and reports each action's previous/current rank
and score. This requires one additional execution only for edited examples. The legacy `override_json` string
field remains supported.

The CLI client emits compact JSON by default and avoids printing full example payloads:

```bash
hv demo examples --url http://127.0.0.1:12000 --limit 10
hv demo run --url http://127.0.0.1:12000 --example 0 \
  --set '.features.shared_features.data__json.request_features.query.query_string="example-brand-a"' \
  --top 10
hv demo run --url http://127.0.0.1:12000 --example 0 --control query=example-brand-a --control sort=PRICE_ASC
hv demo metadata --url http://127.0.0.1:12000
hv demo metadata --url http://127.0.0.1:12000 --runtime '<algorithm_runtime_id>'
```

`hv demo run` accepts repeated `--set PATH=JSON_VALUE` options with object paths. Repeated `--control ID=VALUE`
sets a request control declared by the loaded algorithm (see [Workflows and request controls](#workflows-and-request-controls));
`single_select` takes an option value, `string_list`, `integer_list` and `keyed_string_list` take JSON arrays, `number`/`integer`
values are in display units (multiplied by the control's `scale`), and an empty `number`/`integer` value means `null`.
Repeated `--view VIEW_ID`
selects the result views (default: the server's default comparison).
The result lists one entry per view under `runs` (`view_id`, `kind`, `algorithm_runtime_id` for algorithm views,
`eligible_count` for Search and Interactive Search, `action_list_id` for ThemedTopK, and the `top` decisions, or for Multi-themed TopK
`themes` with each theme's `action_list_id` and `top` decisions), followed by `input_changes`,
`recorded_slot_assignments` when configured, and a `share_url` that opens the run in the UI's two panes: the example, the
edits (applied to both panes), the requested views and each pane's `--view-controls`. A run of more than two views has no
`share_url`. Use `--full` to print the complete comparison response.
Array-index edits remain available through the UI's advanced editor or the existing full-example API field.
`hv demo metadata` prints `/api/metadata`; with `--runtime` it prints that runtime's effective definition and
parameter metadata.

The browser stores each pane's state in the URL query: the left pane in `example`, `edits` and `view_controls` (filters
keyed by view ID), the right pane in `compare_example`, `compare_edits` and `compare_view_controls`, and repeated `view`
names the left view and then the right view (at most two). Nothing is inherited between panes: an absent
`compare_example` means the left pane's example, absent `compare_edits` and `compare_view_controls` mean none, and an absent
view means that pane's default. The UI writes `compare_example` only when it differs from `example`, and `view` only when the
examples or views differ from the defaults. A link fails with an error rather than falling back when `compare_example` is
unknown, `view` names an unknown view or more than two views, or a `view_controls` or `compare_view_controls` key is not its
pane's selected algorithm view. Naming the left pane's example index in `compare_example` is accepted.
Edits requiring a full example payload,
such as array-index edits, remain local and are omitted from the share URL. Links do not include execution results.
Each pane's header holds its example picker, algorithm selector and **More** tools, and its toolbar the primary inputs and
Run/Reset actions. Runtime details remain
in each column's **Details**.

## Workflows and request controls

The demo derives its workflow from the loaded runtimes' algorithm contract: **Ranker** (rank the candidates in the
example), **TopK**, **Themed TopK** (retrieve from the algorithm's catalogue), **Multi-themed TopK** (several themes, each
shown as a carousel row titled by its `action_list_metadata.title`, else its `action_list_id`, with an optional
`action_list_metadata.description` line), **Search** (a TopK that answers a query
and reports `eligible_count`, filters and consumer `metadata`; `metadata.title` and optional `metadata.description` are shown as a heading above the results, other keys in the pane summary) or **Interactive Search** (a Search that also suggests next searches, shown as
pills with **← Back**). All runtimes in one demo must share the contract and primary/advanced controls; otherwise
startup fails. Search and Interactive Search runtimes may declare different `filter` and `refinement` controls. Other workflows still require
identical controls. `/api/metadata` exposes each runtime's `workflow: {algorithm_type, request_controls}` under `runtimes`;
the top-level `workflow` describes the default runtime.

Algorithms describe the request inputs worth editing with `demo.request_controls` in their algorithm definition:

```json
{"demo": {"request_controls": [
  {"id": "query", "label": "Query", "type": "text", "json_pointer": "/shared/query/query_string", "placement": "primary"},
  {"id": "k", "label": "Results", "type": "integer", "json_pointer": "/k", "placement": "advanced"},
  {"id": "sort", "label": "Sort", "type": "single_select", "json_pointer": "/shared/sort",
   "options": [{"value": "RELEVANCE", "label": "Relevance"}, {"value": "PRICE_ASC", "label": "Price: low to high"}],
   "placement": "filter"},
  {"id": "brands", "label": "Brand", "type": "string_list", "json_pointer": "/shared/filters/brands",
   "placement": "filter"},
  {"id": "min_price", "label": "Price from", "type": "integer", "json_pointer": "/shared/filters/min_price",
   "scale": 100, "placement": "filter"}
]}}
```

`json_pointer` is an RFC 6901 pointer into the example JSON read by the algorithm's test decoder. Types are `text`,
`single_select` (requires `options`, each `{value, label}`; the first is its default option), `string_list`, `integer_list`, `keyed_string_list`
(`[{"key": string, "value": [string]}]`, for example values keyed by group), `number` and `integer`.
`scale` (default 1, `number`/`integer` only) converts display units to the stored value, for example 100 to store
hundredths. `placement` is `primary` (in each pane's toolbar), `filter` (eligible for per-request exposure in a
Search response), `refinement` (like `filter`, but each offered value is a one-click toggle chip instead of a
menu; `string_list` or `integer_list` only, and the response must not group it or give it a tree) or `advanced` (under **More**). Search responses return ordered `filters` entries
with a stable `control_id` matching the demo control id, display label, optional ordered `groups` (`{key, label}`) and optional selectable
`values`/counts, each naming its `group` when groups are present. The demo renders groups as headings in the value
menu; a `keyed_string_list` filter must provide groups, whose keys become the request entries' `key`. Only declared
controls with `filter` or `refinement`
placement may be exposed; the demo fails if an active filter is omitted or a filter references an undeclared control.
Other workflows keep their definition-ordered filter controls. Demo startup fails on unknown keys, duplicate
ids or pointers, invalid options, or a misplaced `scale`. An absent final object member reads as `null` (edits that set
`null` delete the member), so optional `number`/`integer` fields may be omitted. The UI fails visibly when the selected
example lacks any other part of a declared pointer or holds a value of the wrong type. Controls write ordinary edits,
so share URLs reproduce them. Enter in a primary or advanced control runs the pane's example, as does
choosing a primary option; a filter chip runs it when an option is chosen or **Save** is pressed. Search filters list
the latest response's values and counts and keep selected values visible. The JSON-path editor remains available for
every other field.

A control may declare `reset_controls` as distinct IDs in the same scope. When edited in the UI, those controls are
reset in the same update; API clients supply their own edits. A `single_select` filter may return one `inferred_values`
entry naming a declared option: the chip and menu show it as selected while the request retains its value. An optional
`reset_value` can specify an internal value outside the options; otherwise the first option is used when resetting.
An optional `clear_value` outside the options provides a Clear action and represents no selection.

List controls use JSON arrays, for example `--control 'brands=["BRAND_A","BRAND_B"]'`,
`--control 'categories=[7,42]'`, or `--control 'sizes=[{"key":"shoes","value":["38"]}]'`.
This preserves punctuation in filter values; `[]` clears a list.

The server owns control parsing and pointer edits. `POST /api/demo/controls` accepts
`{"example_json": {...}, "controls": ["query=shoes", "min_price=56.5"]}` and returns the edited `example_json`,
typed `values` keyed by control id, and an object merge patch in `edits`. An empty controls list inspects the draft.
Set `algorithm_runtime_id` to edit or inspect a particular runtime's controls; otherwise the default runtime is used.
Pointers may address existing array elements (for example `/queries/0/text`) and JSON-in-string `__json` views.
Arrays remain arrays in the returned patch. The CLI sends the same raw controls to the compare endpoint;
object `edits` apply first, then controls. Shared URLs accept repeated `control=ID=VALUE`, applied to every pane when the page opens.
The core Search contract carries `control_id`, values, counts and ordering; demo editing metadata is
validated only by the demo tooling.

`POST /api/demo/compare` also accepts `view_controls`, an object mapping selected algorithm view IDs to arrays of
`ID=VALUE` strings. These override only that runtime's Search `filter`/`refinement` controls, after the shared edits
and controls. Shared primary/advanced controls and recorded views cannot receive per-view overrides. For example:

```json
{"example_index": 0, "view_ids": ["runtime-a", "runtime-b"],
 "controls": ["query=shoes"],
 "view_controls": {"runtime-b": ["brands=[\"BRAND_A\"]"]}}
```

The CLI accepts the same object with `--view-controls '{"runtime-b":["brands=[\"BRAND_A\"]"]}'`.
Share URLs preserve both algorithms' selections. Rank badges compare the displayed results;
when the selections differ, they reflect filtering differences as well as ranking.

Default compare selection prefers an algorithm runtime against a recorded comparison view, then two runtimes, then one
runtime in a single column.

## JSON-in-string fields

Some example JSONs contain fields that are themselves JSON objects encoded as strings (for example, a `"data"` field containing a serialized JSON object, or a `debug_data` field containing a JSON object).

The demo UI automatically detects these (string values that resemble JSON objects/arrays) and exposes a *virtual* sibling field named `<field>__json` (example: `data__json`) containing the parsed JSON object/array.

Behavior:

- If you edit values under `<field>__json` and click Run, the server serializes `<field>__json` back into the original `<field>` string before decoding/running the algorithm.
- Partial `override_json` edits preserve the other fields inside the embedded JSON. This applies to `/api/demo/run`, `/api/demo/predict`, and `/api/demo/compare`.
- The server removes the virtual `<field>__json` field before decode/run, so posted UI payloads and raw API payloads follow the same execution path.
- The UI editor hides the raw string and shows the parsed value under the original name (for example
  `.features.shared_features.data.request_features.query.query_string`). Edits are sent as `<field>__json`, the same form
  the API and `hv demo run --set` use.

## SQLite cache (`--demo-sqlite-path`)

The demo UI stores examples and action metadata in a local SQLite DB to avoid keeping large datasets in memory.

- Default cache location: deterministic path under `${java.io.tmpdir}/hv-demo-ui-sqlite-cache/` (derived from `--source-path` and `--action-metadata-path`).
- You can override the path with `--demo-sqlite-path /path/to/demo.db`.
- If the DB does not exist, it is built on startup (the first run may take a while).

`hv algorithm serve --ui` uses the demo JAR copied into the Python package, not the JAR directly under this module's `target/`
directory. After changing the Java UI, run `make quick` from `python/` before testing through `hv algorithm serve` so the bundled
JAR matches the source.

## Online views

Recorded comparison views are debug projections from proper decoder-runnable examples. The demo derives them from
the selected runtime's decoded outcomes (`additional_properties.online.*`) and still executes the backing runtime when
you run an online view, ignoring the algorithm response ranking for rendering.

Raw serving logs that cannot be decoded and executed by an algorithm runtime are out of scope for this UI.

## Action details (action metadata)

Clicking a result card opens an action details view. It shows the action's rank, score, and rank change in each column,
the output decision JSON from each column, and the input entries whose `id` or `action_id` matches the action. Each
input entry has an Edit shortcut that opens it in the input editor.

Names and images come from action metadata. If you start the demo UI with `--action-metadata-path`, result cards use
`action_name` and `action_image_url` when present, and the details view also shows the metadata JSON.

TopK algorithms (including Search) can return per-decision consumer `metadata`, separate from diagnostic
`additional_properties`. Its `action_name` and `action_image_url` take precedence over other display sources.
Diagnostic `additional_properties` are not used to derive card names or images.
Other values are shown in the decision JSON, retaining their original types.
The projected response carries these fields in each `processed_candidates[].extra_data`, independently of the
response-level `extra_data`. Neither extra-data map includes diagnostics.

- Only `action_id` is required. `action_name` and `action_image_url` are optional display metadata, and
  any additional fields are displayed generically as JSON.
- When `action_name` is missing, the UI falls back to `action_id` for display.
- Without action metadata, cards render compactly without image placeholders.
