---
title: Build a TopK algorithm
description: Select actions when the algorithm, rather than the caller, owns the candidate set
tags: [algorithm, java, topk, themed-topk, search]
difficulty: beginner
prerequisites:
  - Completed Build your first algorithm
  - Familiarity with Hotvect requests, factories, decoders, and definitions
related_docs:
  - ../first-algorithm/index.md
  - ../../concepts/data-model/index.md
  - ../first-composite-algorithm/index.md
---

# Build a TopK algorithm

A ranker answers “in what order should I return these candidates?” A TopK algorithm answers “which actions should I
return?” The distinction is who owns the candidate set.

| Shape | Candidate source | Request | Response |
| --- | --- | --- | --- |
| `Ranker` | The caller | Shared context plus candidate actions | Ordered decisions for those candidates |
| `TopK` | The algorithm or one of its dependencies | Example ID, occurrence time, shared context, and `k` | Selected decisions in output order |
| `ThemedTopK` | The algorithm or one of its dependencies | The same `TopKRequest` | TopK decisions plus an action-list ID and metadata |
| `MultiThemedTopK` | The algorithm or its dependencies | The same `TopKRequest`, with `k` limiting themes | Ordered themes, each with an ordered list of decisions |
| `Search` | The algorithm or one of its dependencies | The same `TopKRequest`, with the query in `shared` | TopK decisions plus the eligible-candidate count and filters |
| `InteractiveSearch` | The algorithm or its dependencies | The same Search request | Search results plus asynchronously computed suggestions for the next request |

Use TopK when retrieval, generation, filtering, or final selection belongs behind the algorithm boundary. If a caller
already has the candidates and only needs them ordered, use a ranker.

This guide adapts the Maven project from [Build your first algorithm](../first-algorithm/index.md). Keep its POM and
runtime-provided Jackson and Guava dependencies, change the artifact ID to `example-suggestion-topk`, then replace the
ranker classes with the files below.

## 1. Define the application data

Create `src/main/java/org/example/topk/SelectionContext.java`:

```java
package org.example.topk;

public record SelectionContext(String prefix) {}
```

Create `src/main/java/org/example/topk/Suggestion.java`:

```java
package org.example.topk;

public record Suggestion(String id, String label) {}
```

The shared context describes the request. `Suggestion` is the action returned by the algorithm; it is not supplied in
the request.

## 2. Implement selection

Create `src/main/java/org/example/topk/SuggestionTopKFactory.java`:

```java
package org.example.topk;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.api.algodefinition.topk.SimpleTopKFactory;
import com.hotvect.api.algorithms.TopK;
import com.hotvect.api.data.topk.TopKDecision;
import com.hotvect.api.data.topk.TopKResponse;
import java.util.Comparator;
import java.util.List;
import java.util.Optional;

public final class SuggestionTopKFactory
        implements SimpleTopKFactory<SelectionContext, Suggestion> {
    private static final List<Suggestion> CANDIDATES = List.of(
            new Suggestion("item-a", "Alpha"),
            new Suggestion("item-b", "Beta"),
            new Suggestion("item-c", "Gamma"));

    @Override
    @SuppressWarnings("removal")
    public TopK<SelectionContext, Suggestion> apply(Optional<JsonNode> configuration) {
        return request -> {
            int limit = request.k() > 0 ? request.k() : CANDIDATES.size();
            List<TopKDecision<Suggestion>> decisions = CANDIDATES.stream()
                    .filter(item -> item.label().startsWith(request.shared().prefix()))
                    .sorted(Comparator.comparing(Suggestion::label))
                    .limit(limit)
                    .map(item -> TopKDecision.builder(item.id(), item).build())
                    .toList();
            return TopKResponse.newResponse(decisions);
        };
    }
}
```

The in-memory list keeps the example self-contained. A production TopK normally obtains candidates through its own
retrieval code or a declared child algorithm. The public contract remains the same in either case.

The order of `TopKDecision` values is the result order. Each decision needs a stable, non-empty action ID for local
serving and offline outcome matching. Score and probability are optional. A positive `k` requests at most that many
decisions. When `k <= 0`, the algorithm chooses its result count; this example returns all matching candidates, while
another algorithm can use its own default. Hotvect passes `k` through without truncating the response, so the
implementation owns this policy and must respect a positive limit.

`SimpleTopKFactory` is appropriate here because the example has no model or child. Use `TopKFactory` when construction
also receives a transformer or vectorizer dependency, and `CompositeTopKFactory` when the selection policy coordinates
declared child algorithms.

## 3. Decode offline and local-server input

Create `src/main/java/org/example/topk/SuggestionExampleDecoderFactory.java`:

```java
package org.example.topk;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.api.algodefinition.topk.TopKExampleDecoderFactory;
import com.hotvect.api.codec.topk.TopKExampleDecoder;
import com.hotvect.api.data.topk.OfflineTopKRequest;
import com.hotvect.api.data.topk.TopKExample;
import com.hotvect.api.data.topk.TopKOutcome;
import java.time.Instant;
import java.util.List;
import java.util.Optional;

public final class SuggestionExampleDecoderFactory
        implements TopKExampleDecoderFactory<SelectionContext, Suggestion, JsonNode> {
    private static final ObjectMapper OBJECT_MAPPER = new ObjectMapper();

    @Override
    @SuppressWarnings("removal")
    public TopKExampleDecoder<SelectionContext, Suggestion, JsonNode> apply(
            Optional<JsonNode> configuration) {
        return raw -> {
            try {
                JsonNode root = OBJECT_MAPPER.readTree(raw);
                String exampleId = root.required("example_id").asText();
                var shared = new SelectionContext(
                        root.required("shared").required("prefix").asText());
                var request = OfflineTopKRequest.newOfflineTopKRequest(
                        exampleId,
                        Instant.parse(root.required("occurred_at").asText()),
                        shared,
                        root.required("k").asInt());
                return List.of(new TopKExample<>(
                        exampleId,
                        request,
                        List.<TopKOutcome<JsonNode, Suggestion>>of()));
            } catch (Exception error) {
                throw new IllegalArgumentException("Invalid example JSON", error);
            }
        };
    }
}
```

This decoder creates an unlabelled inference example. Evaluation data can add `TopKOutcome` values; each outcome joins
back to a selected action by the action ID in its `TopKDecision`. A JVM application can skip this serialized boundary
and call the algorithm with a `TopKRequest` directly.

## 4. Add the definition and test the contract

Create `src/main/resources/example-suggestion-topk-algorithm-definition.json`:

```json
{
  "algorithm_name": "example-suggestion-topk",
  "algorithm_version": "1.0.0",
  "decoder_factory_classname": "org.example.topk.SuggestionExampleDecoderFactory",
  "algorithm_factory_classname": "org.example.topk.SuggestionTopKFactory"
}
```

Create `src/test/java/org/example/topk/SuggestionTopKFactoryTest.java` to test the public request without going through
JSON:

```java
package org.example.topk;

import static org.junit.jupiter.api.Assertions.assertEquals;

import com.hotvect.api.data.topk.TopKDecision;
import com.hotvect.api.data.topk.TopKRequest;
import java.time.Instant;
import java.util.List;
import java.util.Optional;
import org.junit.jupiter.api.Test;

final class SuggestionTopKFactoryTest {
    @Test
    @SuppressWarnings("removal")
    void limitsAndOrdersTheSelection() {
        var request = new TopKRequest<>(
                "example-001",
                Instant.parse("2000-01-01T00:00:00Z"),
                new SelectionContext(""),
                2);

        var response = new SuggestionTopKFactory()
                .apply(Optional.empty())
                .apply(request);

        assertEquals(
                List.of("item-a", "item-b"),
                response.decisions().stream().map(TopKDecision::actionId).toList());
    }
}
```

Build and inspect the JAR as in the first-algorithm tutorial. The decoder accepts input such as:

```json
{
  "example_id": "example-001",
  "occurred_at": "2000-01-01T00:00:00Z",
  "shared": {"prefix": ""},
  "k": 2
}
```

Create a new metadata-only ZIP with the TopK algorithm identity—the ZIP from the ranker tutorial has a different
`algorithm_name` and must not be reused:

```bash
mkdir -p runtime/parameters/example-suggestion-topk
cat > runtime/parameters/example-suggestion-topk/algorithm-parameters.json <<'JSON'
{
  "algorithm_name": "example-suggestion-topk",
  "algorithm_version": "1.0.0",
  "parameter_id": "tutorial",
  "ran_at": "2000-01-01T00:00:00Z"
}
JSON

(cd runtime/parameters && zip -qr ../example-suggestion-topk.parameters.zip example-suggestion-topk)
```

Then follow the `hv algorithm serve` flow from
[Load and call the algorithm package](../first-algorithm/index.md#7-load-and-call-the-algorithm-package), substituting:

- `target/example-suggestion-topk-1.0.0.jar`;
- algorithm name `example-suggestion-topk`;
- `runtime/example-suggestion-topk.parameters.zip`;
- the TopK request body above.

The abridged response has `type: "topk"` and decisions for `item-a` at rank 0 and `item-b` at rank 1. The local
server reads `parameter_id: "tutorial"` from the metadata-only archive and reports
`example-suggestion-topk@1.0.0@tutorial` as the runtime ID.

## Add list identity with ThemedTopK

Use ThemedTopK when the selected actions belong to a meaningful list whose identity must travel with the decisions.
For example, an application may need to distinguish two lists produced by different selection policies without
encoding that list identity into every action.

The factory interface does not change. Return the narrower `ThemedTopK` type and replace the final response construction
inside the same selection lambda:

```java
@Override
@SuppressWarnings("removal")
public ThemedTopK<SelectionContext, Suggestion> apply(
        Optional<JsonNode> configuration) {
    return request -> {
        // Build and limit decisions exactly as in the TopK implementation above.
        List<TopKDecision<Suggestion>> decisions = select(request);
        return ThemedTopKResponse.newResponse(
                "alphabetical",
                decisions,
                Map.of("strategy", "label-order"));
    };
}
```

Here `select` denotes the selection block extracted into a private method; it is ordinary application code, not a
Hotvect API. The action-list ID is required, and its metadata is `Map<String, Object>` for the consuming application.
Response-level `additionalProperties` are a separate `Map<String, Object>` for diagnostics, not consumer data.

All TopK variants also support per-decision consumer metadata:
`TopKDecision.builder(id, action).withMetadata(Map.of("display_score", 87, "badge", Map.of("text", "New"))).build()`.
This `Map<String, Object>` is separate from the typed `ACTION` and diagnostic `additionalProperties`; it supports
numeric and structured values without extending a domain action class. Keys, value types and units are the
application's contract. The map defaults to empty; a supplied map must be non-null and is copied.
Offline prediction and demo decisions emit nonempty maps as `metadata`. A reranking wrapper must preserve the
retrieved decision's metadata by action ID when constructing its final TopK decisions.

The demo displays an optional per-decision `metadata.action_label` as plain text on the action card:
`TopKDecision.builder(id, action).withMetadata(Map.of("action_label", "Premium")).build()`.
When present, it must be a nonblank string. The algorithm owns the wording and when to return it;
the demo does not interpret labels such as "Premium", "Unseen" or "New". Omit the key for no label.
Rank numbers and movement indicators remain in the action details, not on the result cards.

The local server recognizes a `ThemedTopKResponse` and emits the themed response shape. Offline prediction also uses a
separate themed formatter, so a factory returning `ThemedTopK` must consistently return `ThemedTopKResponse`.

## Return several lists with MultiThemedTopK

On a discovery page, the algorithm can choose both the order of themes and the order of actions inside each theme. `MultiThemedTopK<SHARED, ACTION>` takes the usual `TopKRequest<SHARED>` and returns
`MultiThemedTopKResponse<ACTION>`. A positive `k` limits **themes**. The shared request or the algorithm sets the
number of actions within each theme. A non-positive `k` leaves the theme count to the algorithm.

For example, this factory uses the same `SelectionContext`, `Suggestion` and decoder as the single-list tutorial.
A request with `k = 1` gets the first theme with both its actions.

```java
package org.example.topk;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.api.algodefinition.common.SimpleAlgorithmFactory;
import com.hotvect.api.algorithms.MultiThemedTopK;
import com.hotvect.api.data.topk.MultiThemedTopKResponse;
import com.hotvect.api.data.topk.ThemedTopKResponse;
import com.hotvect.api.data.topk.TopKDecision;
import java.util.List;
import java.util.Map;
import java.util.Optional;

public final class SuggestionThemesFactory
        implements SimpleAlgorithmFactory<MultiThemedTopK<SelectionContext, Suggestion>> {
    @Override
    @SuppressWarnings("removal")
    public MultiThemedTopK<SelectionContext, Suggestion> apply(Optional<JsonNode> configuration) {
        var alpha = TopKDecision.builder("item-a", new Suggestion("item-a", "Alpha")).build();
        var beta = TopKDecision.builder("item-b", new Suggestion("item-b", "Beta")).build();
        var themes = List.of(
                ThemedTopKResponse.newResponse("by-name", List.of(alpha, beta), Map.of("title", "By name")),
                ThemedTopKResponse.newResponse("featured", List.of(beta), Map.of("title", "Featured")));
        return request -> {
            int count = request.k() > 0 ? Math.min(request.k(), themes.size()) : themes.size();
            return MultiThemedTopKResponse.newResponse(themes.subList(0, count));
        };
    }
}
```

Set `algorithm_factory_classname` to `org.example.topk.SuggestionThemesFactory` to run this variant. Each theme
carries its own `action_list_id` and `action_list_metadata`. The browser draws one carousel per theme, using
`title` when supplied, the list ID otherwise, and an optional `description`. A containing application declares a
slot with the concrete `TypeToken<MultiThemedTopK<SelectionContext, Suggestion>>` and calls
`invokeMultiThemedTopK(touchpoint, assignmentKey, request)`. The grouped result exposes `themes()`.
Use `consumeMultiThemedTopK(touchpoint, assignmentKey, request, consumer)` to project it into an application
response while the runtime holds the serving generation. See [the grouped prediction format](../../reference/ranking-and-prediction-contracts/index.md#grouped-topk-prediction-json).

## Answer queries with Search

Use Search when the TopK request carries a query and the response should report how many actions matched it. `Search`
extends `TopK`; implement `search` and the inherited `apply` delegates to it:

```java
public interface Search<SHARED, ACTION> extends TopK<SHARED, ACTION> {
    SearchResponse<ACTION> search(TopKRequest<SHARED> request);
}
```

The query, filters and sorts are application fields of `SHARED`. To compare two configured retrieval policies, give each runtime a distinct `hyperparameter_version` and run both on the same example.
`SearchResponse.newResponse(decisions, eligibleCount, filters, metadata, featureStoreResponses, additionalProperties)`
requires `eligibleCount`: the number of distinct actions satisfying every request constraint before any candidate window or
`k` limit. It cannot be smaller than the number of returned decisions. `filters` is an ordered list of
`SearchFilter(controlId, label, groups, values, tree)` entries; each control ID must be unique. A value is
`SearchFilter.Value(value, label, count, group)` and a group is `SearchFilter.Group(key, label)`. Groups are ordered
headings; when present, every value names one, and values are unique within their group. For `string_list` and
`integer_list` controls groups only section the list, so values must also be unique overall; for `keyed_string_list`
controls the group key is the request entry's `key`, so a selection is the (group, value) pair. The algorithm chooses
the controls, their order and their values for each request. Each offered `Value` has a nonnegative count. In the
browser, include active filter controls and their selected values so the user can clear them.
Use `null` for `tree` unless the algorithm exposes sidebar navigation. A `SearchFilter.Tree(nodes, focusValues)`
contains ordered `SearchFilter.Node(value, label, count, parentValue)` entries: each parent must precede its children,
roots have a null parent, and every focus value must be present. This hierarchy is independent of the menu's adaptive
shortlist in `values`; both use the same request control. Trees require an ungrouped string or integer list control.
Labels, disjunctive counts, visible branches and sibling order belong to the algorithm, not the UI.

The eight-argument `SearchFilter` constructor also accepts `shortlistValues` and `inferredValues`; the existing
five/six-argument constructors remain available. `shortlist_values` is an optional, algorithm-ordered list of distinct
offered `Value` objects. Consumers can display it above the full list without removing options or inferring membership.
`inferred_values` is optional response-owned selection state: display it as active without writing it into the
request. Selecting another value replaces it with a manual selection, so a query change can recompute the inferred
selection independently of saved manual filters. A demo `single_select` may expose one inferred value, which must
name a declared option; the demo displays its label while preserving the selected request option.

For a numeric filter, return a `SearchFilter.Range` in place of categorical values. For example, in stored
cents, `new SearchFilter.Range(List.of(new SearchFilter.Bucket(0, 1000, 6), new SearchFilter.Bucket(1000, 2000, 4)))`
represents six eligible values below 1000 and four from 1000 through 2000. Buckets are contiguous and ordered,
with an inclusive final upper edge. An empty list represents no available values and one zero-width bucket
represents a constant. Optional `inferred_lower` and `inferred_upper` express algorithm-inferred bounds in stored
units. See [the debugger's range control binding](../../components/local-algorithm-server/index.md#request-controls).

The Search demo renders each algorithm's filter bar and collapsible navigation in its own comparison column.
Primary/advanced control declarations are shared by all algorithms and each pane holds its own example and input values;
filter declarations and selections can differ by algorithm.
Expanding is local; selecting a node replaces that algorithm's control selection and reruns the comparison.
Focus expands paths without selecting filters. Clear removes only that algorithm's category selection.
The menu remains available for multi-select. Trees disappear when that response stops exposing them;
recorded views, Ranker and TopK workflows have no Search navigation. Share URLs preserve each algorithm's selections.
Pass `List.of()` when no filters are exposed. A reranking Search should take its retrieval child as a `Search`
dependency and return the child's `eligibleCount`, `filters` and `metadata` unchanged.

`metadata` is an ordered `Map<String, Object>` for the application that displays the results, such as a heading or a
notice that the query was answered semantically; pass `Map.of()` when there is none. Like ThemedTopK action-list
metadata it is part of the response contract, whereas `additionalProperties` (response and decision level) are
diagnostics that consumers must not depend on. Per-action output data such as labels or badges belongs in
`TopKDecision.metadata()`; the typed `ACTION` remains available for domain data and model inputs.

The local server and the algorithm demo (which return `eligible_count`, `filters` and `metadata`), offline
prediction (which returns them in each output record), and `HotvectServingRuntime.invokeSearch` recognize Search. The
demo shows the metadata entries in the pane summary and as the projected response's `extra_data`. Declare candidate
editable inputs in `demo.request_controls`; Search controls with `filter` or `refinement` placement may be exposed in a response; the demo shows each
`refinement` value as a one-click toggle chip. The
demo maps response `control_id` values to those control IDs and renders them in response order.
The core Search contract does not depend on demo editing metadata.

## Suggest next searches with Interactive Search

A Search only narrows its result set: its filters and counts describe what selecting a value would return. Use
`InteractiveSearch` when the algorithm also proposes searches that filters cannot express, such as widening a category
or moving from a coat to matching boots:

```java
public interface InteractiveSearch<SHARED, ACTION> extends Search<SHARED, ACTION> {
    InteractiveSearchResponse<ACTION> search(TopKRequest<SHARED> request);
}
```

`InteractiveSearchResponse.newResponse(decisions, eligibleCount, filters, suggestions, metadata, featureStoreResponses,
additionalProperties)` extends `SearchResponse` with ordered suggestions. A
`SearchSuggestion(label, detail, assignments, count)` assigns each primary, filter and refinement control its complete new
value in stored request units, such as `[]` to clear a list or `null` to clear a nullable number. A suggestion may keep
or change the query and any filters, so no earlier selection carries over. It must not assign `advanced` controls.
`detail` and `count` (eligible results of the suggested search) are optional; labels must be unique. A reranking
Interactive Search should take its retrieval
child as an `InteractiveSearch` dependency and return the child's `eligibleCount`, `filters`, `suggestions` and
`metadata` unchanged.

`SearchSuggestions(suggestions, additionalProperties, filterUpdates)` optionally replaces existing exposed filters
when the future completes. `applyFilterUpdates(initialFilters)` merges these typed updates in the original outer
filter order and rejects unknown control IDs. The demo streams the merged `filters` alongside completed suggestions;
synchronous demo results and offline Interactive Search exports include those completed filters. Diagnostics remain
separate and must not drive UI behavior.

A serving root and its variants must all be Search or all be InteractiveSearch. `HotvectServingRuntime.invokeInteractiveSearch`
returns the typed response, offline prediction writes `suggestions` (possibly empty) after `filters`, and the demo runs
an `interactive_search` workflow. Suggestions use `placement: "filter"` for additive filter recommendations or
`"alternative"` (the default) for the **Try instead** row. Selecting either applies the complete request state.
**← Back** restores that pane's prior search.

To carry a single theme through an interactive search, use
`InteractiveSearchResponse.newResponse(theme, eligibleCount, filters, suggestionsFuture)`.
`themedTopK()` retrieves its list identity, decisions and consumer metadata. A reranker can call
`withDecisions(...)` to retain that identity, the eligible count, filters and pending suggestions.

Next, read [Compose your first algorithm](../first-composite-algorithm/index.md) if retrieval should be a replaceable
child, or [Embed Hotvect in Java](../application-integration/index.md) to call the typed TopK contract from an
application.
