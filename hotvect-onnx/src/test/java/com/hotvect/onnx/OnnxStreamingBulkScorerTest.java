package com.hotvect.onnx;

import com.hotvect.api.data.AvailableAction;
import com.hotvect.api.data.FeatureStoreResponseContainer;
import com.hotvect.api.data.common.NamespacedRecordImpl;
import com.hotvect.api.data.featurestore.FeatureStoreResponse;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.ranking.TransformedAction;
import com.hotvect.api.data.scoring.ScoringDecision;
import com.hotvect.core.transform.ranking.PreparedBatchStream;
import com.hotvect.core.transform.ranking.StreamingRankingTransformer;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.Timeout;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.CsvSource;
import org.junit.jupiter.params.provider.MethodSource;
import org.junit.jupiter.params.provider.ValueSource;

import java.util.*;
import java.util.concurrent.*;
import java.util.concurrent.atomic.*;
import java.util.stream.*;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.*;
import static org.mockito.Mockito.*;

@SuppressWarnings("unchecked")
@Timeout(15)
class OnnxStreamingBulkScorerTest {
    private final StreamingRankingTransformer<String, String> transformer = mock(StreamingRankingTransformer.class);
    private final OnnxTransformedActionScorer<String> scorer = mock(OnnxTransformedActionScorer.class);

    @ParameterizedTest
    @MethodSource("candidateBoundaries")
    void lazyBatchesPreserveOrderPropertiesResponsesAndUnequalTails(int size, boolean parallel) throws Exception {
        var request = request(size);
        AtomicBoolean streamClosed = new AtomicBoolean();
        var responses = Map.of("view", mock(FeatureStoreResponse.class));
        var original = batches(request, 17).toList();
        var transformationThreads = new ConcurrentHashMap<List<TransformedAction<String>>, Thread>();
        Set<List<TransformedAction<String>>> seen = ConcurrentHashMap.newKeySet();
        when(transformer.prepareBatchStream(request)).thenReturn(new PreparedBatchStream<>(
                original.stream().peek(batch -> transformationThreads.put(batch, Thread.currentThread()))
                        .onClose(() -> streamClosed.set(true)), responses));
        when(scorer.scoreTransformed(anyList())).thenAnswer(invocation -> {
            List<TransformedAction<String>> batch = invocation.getArgument(0);
            assertSame(transformationThreads.get(batch), Thread.currentThread());
            assertTrue(original.stream().anyMatch(item -> item == batch));
            assertTrue(seen.add(batch));
            return decisions(batch);
        });
        try (var bulk = bulk(parallel, FeatureStoreResponseContainer::new)) {
            var response = bulk.score(request);
            assertEquals(request.actions().stream().map(AvailableAction::actionId).toList(),
                    response.decisions().stream().map(ScoringDecision::actionId).toList());
            verify(scorer, times(original.size())).scoreTransformed(anyList());
            verify(scorer, never()).scoreTransformedBatches(anyList());
            if (size == 0) {
                verifyNoInteractions(transformer);
            } else {
                verify(transformer).prepareBatchStream(request);
                assertTrue(streamClosed.get());
                assertEquals(responses, response.featureStoreResponseContainer().featureStoreResponses());
                assertEquals(Map.of("request", "0", "transformed", true, "query_relevance_score", 0.75),
                        response.decisions().getFirst().additionalProperties());
            }
        }
    }

    static Stream<Arguments> candidateBoundaries() {
        return IntStream.of(0, 1, 59, 60, 61, 1500, 2000, 2001).boxed()
                .flatMap(size -> Stream.of(Arguments.of(size, false), Arguments.of(size, true)));
    }

    @ParameterizedTest
    @ValueSource(booleans = {false, true})
    void inferenceStartsBeforeAllTransformationAndUsesCallerOrCommonPool(boolean parallel) throws Exception {
        var request = request(100);
        AtomicInteger transformed = new AtomicInteger();
        AtomicInteger atFirstInference = new AtomicInteger(Integer.MAX_VALUE);
        var threads = ConcurrentHashMap.<Thread>newKeySet();
        Thread caller = Thread.currentThread();
        CountDownLatch inference = new CountDownLatch(1);
        when(transformer.prepareBatchStream(request)).thenReturn(new PreparedBatchStream<>(
                batches(request, 1).toList().stream().peek(batch -> {
                    if (transformed.incrementAndGet() == 100) {
                        await(inference);
                    }
                }), Map.of()));
        when(scorer.scoreTransformed(anyList())).thenAnswer(invocation -> {
            atFirstInference.accumulateAndGet(transformed.get(), Math::min);
            threads.add(Thread.currentThread());
            inference.countDown();
            return decisions(invocation.getArgument(0));
        });
        try (var bulk = bulk(parallel, ignored -> FeatureStoreResponseContainer.empty())) {
            assertEquals(100, bulk.score(request).decisions().size());
            assertTrue(atFirstInference.get() < 100);
            assertTrue(threads.stream().allMatch(thread -> thread == caller
                    || thread instanceof ForkJoinWorkerThread worker && worker.getPool() == ForkJoinPool.commonPool()));
            if (!parallel) {
                assertEquals(Set.of(caller), threads);
            }
        } finally {
            inference.countDown();
        }
    }

    @ParameterizedTest
    @ValueSource(ints = {0, 1, 3, 4})
    void rejectsIncorrectDecisionCountsAndClosesStream(int count) throws Exception {
        AtomicBoolean closed = new AtomicBoolean();
        when(transformer.prepareBatchStream(any())).thenReturn(new PreparedBatchStream<>(
                batches(request(count), 2).onClose(() -> closed.set(true)), Map.of()));
        when(scorer.scoreTransformed(anyList())).thenAnswer(invocation -> decisions(invocation.getArgument(0)));
        try (var bulk = bulk(true, ignored -> FeatureStoreResponseContainer.empty())) {
            assertTrue(assertThrows(IllegalArgumentException.class, () -> bulk.score(request(2)))
                    .getMessage().contains(count + " decisions for 2 actions"));
            assertTrue(closed.get());
        }
    }

    @Test
    void rejectsReorderedDecisions() throws Exception {
        when(transformer.prepareBatchStream(any())).thenAnswer(ignored ->
                new PreparedBatchStream<>(batches(request(2), 2), Map.of()));
        when(scorer.scoreTransformed(anyList())).thenAnswer(invocation -> decisions(invocation.getArgument(0)).reversed());
        try (var bulk = bulk(true, ignored -> FeatureStoreResponseContainer.empty())) {
            assertTrue(assertThrows(IllegalArgumentException.class, () -> bulk.score(request(2)))
                    .getMessage().contains("action id 1 at position 0, expected 0"));
        }
    }

    @Test
    void failuresCloseStreamAndAllowNextRequest() throws Exception {
        AtomicInteger attempts = new AtomicInteger();
        AtomicInteger closed = new AtomicInteger();
        when(transformer.prepareBatchStream(any())).thenAnswer(ignored -> new PreparedBatchStream<>(
                batches(request(1), 1).peek(batch -> {
                    if (attempts.getAndIncrement() == 0) {
                        throw new IllegalStateException("transform failed");
                    }
                }).onClose(closed::incrementAndGet), Map.of()));
        when(scorer.scoreTransformed(anyList())).thenThrow(new IllegalStateException("inference failed"))
                .thenAnswer(invocation -> decisions(invocation.getArgument(0)));
        try (var bulk = bulk(false, ignored -> FeatureStoreResponseContainer.empty())) {
            assertEquals("transform failed", assertThrows(IllegalStateException.class, () -> bulk.score(request(1))).getMessage());
            assertEquals("inference failed", assertThrows(IllegalStateException.class, () -> bulk.score(request(1))).getMessage());
            assertEquals(1, bulk.score(request(1)).decisions().size());
            assertEquals(3, closed.get());
        }
    }

    @ParameterizedTest
    @ValueSource(strings = {"prepare", "transform", "infer", "assemble"})
    void closeDelegatesWithoutScorerLifecycleAccountingDuringAnyPhase(String phase) throws Exception {
        CountDownLatch entered = new CountDownLatch(1);
        CountDownLatch release = new CountDownLatch(1);
        Runnable block = () -> { entered.countDown(); await(release); };
        when(transformer.prepareBatchStream(any())).thenAnswer(ignored -> {
            if (phase.equals("prepare")) block.run();
            return new PreparedBatchStream<>(batches(request(1), 1).peek(batch -> {
                if (phase.equals("transform")) block.run();
            }), Map.of());
        });
        when(scorer.scoreTransformed(anyList())).thenAnswer(invocation -> {
            if (phase.equals("infer")) block.run();
            return decisions(invocation.getArgument(0));
        });
        try (var bulk = bulk(true, ignored -> {
            if (phase.equals("assemble")) block.run();
            return FeatureStoreResponseContainer.empty();
        }); var executor = Executors.newFixedThreadPool(2)) {
            var prediction = executor.submit(() -> bulk.score(request(1)));
            try {
                assertTrue(entered.await(5, TimeUnit.SECONDS));
                CountDownLatch closing = new CountDownLatch(1);
                var close = executor.submit(() -> { closing.countDown(); bulk.close(); return null; });
                assertTrue(closing.await(5, TimeUnit.SECONDS));
                close.get(5, TimeUnit.SECONDS);
                verify(scorer).close();
                release.countDown();
                assertEquals(1, prediction.get(5, TimeUnit.SECONDS).decisions().size());
                bulk.close();
                bulk.close();
                verify(scorer, times(3)).close();
                assertTrue(bulk.score(request(0)).decisions().isEmpty());
            } finally {
                release.countDown();
            }
        }
    }

    @Test
    void concurrentRequestsOverlapEvenWhileAnotherRequestIsPreparing() throws Exception {
        AtomicInteger preparations = new AtomicInteger();
        CountDownLatch preparing = new CountDownLatch(1);
        CountDownLatch release = new CountDownLatch(1);
        when(transformer.prepareBatchStream(any())).thenAnswer(ignored -> {
            if (preparations.incrementAndGet() == 1) {
                preparing.countDown();
                await(release);
            }
            return new PreparedBatchStream<>(batches(request(1), 1), Map.of());
        });
        when(scorer.scoreTransformed(anyList())).thenAnswer(invocation -> decisions(invocation.getArgument(0)));
        try (var bulk = bulk(true, ignored -> FeatureStoreResponseContainer.empty());
             var executor = Executors.newFixedThreadPool(2)) {
            var first = executor.submit(() -> bulk.score(request(1)));
            try {
                assertTrue(preparing.await(5, TimeUnit.SECONDS));
                var second = executor.submit(() -> bulk.score(request(1)));
                assertEquals(1, second.get(5, TimeUnit.SECONDS).decisions().size());
                assertEquals(2, preparations.get());
                release.countDown();
                assertEquals(1, first.get(5, TimeUnit.SECONDS).decisions().size());
            } finally {
                release.countDown();
            }
        }
    }

    @ParameterizedTest
    @CsvSource({"false,0", "false,1", "true,0", "true,1"})
    void failureWaitsForSiblingTransformationAndInference(boolean failInInference, String blockedAction) throws Exception {
        CountDownLatch siblingEntered = new CountDownLatch(1);
        CountDownLatch failed = new CountDownLatch(1);
        CountDownLatch release = new CountDownLatch(1);
        CountDownLatch siblingFinished = new CountDownLatch(1);
        AtomicBoolean streamClosed = new AtomicBoolean();
        java.util.function.Consumer<List<TransformedAction<String>>> work = batch -> {
            if (batch.getFirst().actionId().equals(blockedAction)) {
                siblingEntered.countDown();
                await(release);
                assertFalse(streamClosed.get());
            } else {
                await(siblingEntered);
                failed.countDown();
                throw new IllegalStateException("injected failure");
            }
        };
        when(transformer.prepareBatchStream(any())).thenAnswer(ignored -> new PreparedBatchStream<>(
                batches(request(2), 1).toList().stream().peek(batch -> {
                    if (!failInInference) work.accept(batch);
                }).onClose(() -> streamClosed.set(true)), Map.of()));
        when(scorer.scoreTransformed(anyList())).thenAnswer(invocation -> {
            List<TransformedAction<String>> batch = invocation.getArgument(0);
            try {
                if (failInInference) work.accept(batch);
                return decisions(batch);
            } finally {
                if (batch.getFirst().actionId().equals(blockedAction)) siblingFinished.countDown();
            }
        });
        try (var bulk = bulk(true, ignored -> FeatureStoreResponseContainer.empty());
             var executor = Executors.newFixedThreadPool(2)) {
            var prediction = executor.submit(() -> bulk.score(request(2)));
            try {
                assertTrue(failed.await(5, TimeUnit.SECONDS));
                assertThrows(TimeoutException.class, () -> prediction.get(100, TimeUnit.MILLISECONDS));
                assertFalse(streamClosed.get());
                assertEquals(1, siblingFinished.getCount());
                verify(scorer, never()).close();
                release.countDown();
                assertInstanceOf(IllegalStateException.class,
                        assertThrows(ExecutionException.class, () -> prediction.get(5, TimeUnit.SECONDS)).getCause());
                assertEquals(0, siblingFinished.getCount());
                bulk.close();
                assertTrue(streamClosed.get());
                verify(scorer).close();
            } finally {
                release.countDown();
            }
        }
    }

    @Test
    void parallelFailuresPreservePrimaryAndSuppressedExceptions() throws Exception {
        var primary = new IllegalStateException("first batch failed");
        var secondary = new IllegalArgumentException("second batch failed");
        when(transformer.prepareBatchStream(any())).thenReturn(new PreparedBatchStream<>(
                batches(request(2), 1).toList().stream(), Map.of()));
        when(scorer.scoreTransformed(anyList())).thenAnswer(invocation -> {
            List<TransformedAction<String>> batch = invocation.getArgument(0);
            throw batch.getFirst().actionId().equals("0") ? primary : secondary;
        });
        try (var bulk = bulk(true, ignored -> FeatureStoreResponseContainer.empty())) {
            var failure = assertThrows(IllegalStateException.class, () -> bulk.score(request(2)));
            assertSame(primary, failure);
            assertEquals(1, failure.getSuppressed().length);
            assertTrue(failure.getSuppressed()[0].getMessage().contains("second batch failed"));
        }
    }

    @Test
    void outOfOrderBatchCompletionStillReturnsEncounterOrder() throws Exception {
        CountDownLatch laterScored = new CountDownLatch(1);
        var completionOrder = new ConcurrentLinkedQueue<String>();
        when(transformer.prepareBatchStream(any())).thenReturn(new PreparedBatchStream<>(
                batches(request(3), 2).toList().stream(), Map.of()));
        when(scorer.scoreTransformed(anyList())).thenAnswer(invocation -> {
            List<TransformedAction<String>> batch = invocation.getArgument(0);
            String id = batch.getFirst().actionId();
            if (id.equals("0")) {
                await(laterScored);
            }
            completionOrder.add(id);
            if (id.equals("2")) {
                laterScored.countDown();
            }
            return decisions(batch);
        });
        try (var bulk = bulk(true, ignored -> FeatureStoreResponseContainer.empty())) {
            assertEquals(List.of("0", "1", "2"), bulk.score(request(3)).decisions().stream()
                    .map(ScoringDecision::actionId).toList());
            assertEquals(List.of("2", "0"), List.copyOf(completionOrder));
        } finally {
            laterScored.countDown();
        }
    }

    @Test
    void scorerAddsNoCallbackCloseGuardAroundDelegate() throws Exception {
        AtomicReference<OnnxStreamingBulkScorer<String, String>> reference = new AtomicReference<>();
        when(transformer.prepareBatchStream(any())).thenAnswer(ignored -> {
            assertDoesNotThrow(() -> reference.get().close());
            return new PreparedBatchStream<>(batches(request(10), 1).toList().stream().peek(batch ->
                    assertDoesNotThrow(() -> reference.get().close())), Map.of());
        });
        when(scorer.scoreTransformed(anyList())).thenAnswer(invocation -> {
            assertDoesNotThrow(() -> reference.get().close());
            return decisions(invocation.getArgument(0));
        });
        try (var bulk = bulk(true, ignored -> FeatureStoreResponseContainer.empty())) {
            reference.set(bulk);
            assertEquals(10, bulk.score(request(10)).decisions().size());
        }
    }

    @Test
    void cleanupFailurePropagatesDirectlyFromDelegate() {
        doThrow(new IllegalStateException("injected close failure")).when(scorer).close();
        var bulk = bulk(true, ignored -> FeatureStoreResponseContainer.empty());
        assertEquals("injected close failure", assertThrows(IllegalStateException.class, bulk::close).getMessage());
        assertEquals("injected close failure", assertThrows(IllegalStateException.class, bulk::close).getMessage());
        verify(scorer, times(2)).close();
    }

    @Test
    void cancellingCallerFutureDoesNotEstablishHostQuiescence() throws Exception {
        CountDownLatch running = new CountDownLatch(1);
        CountDownLatch release = new CountDownLatch(1);
        CountDownLatch exited = new CountDownLatch(1);
        AtomicBoolean streamClosed = new AtomicBoolean();
        when(transformer.prepareBatchStream(any())).thenReturn(new PreparedBatchStream<>(
                batches(request(1), 1).onClose(() -> streamClosed.set(true)), Map.of()));
        when(scorer.scoreTransformed(anyList())).thenAnswer(invocation -> {
            running.countDown();
            boolean interrupted = false;
            for (;;) {
                try {
                    assertTrue(release.await(5, TimeUnit.SECONDS));
                    break;
                } catch (InterruptedException e) {
                    interrupted = true;
                }
            }
            assertFalse(streamClosed.get());
            if (interrupted) Thread.currentThread().interrupt();
            return decisions(invocation.getArgument(0));
        });
        try (var bulk = bulk(false, ignored -> FeatureStoreResponseContainer.empty());
             var executor = Executors.newSingleThreadExecutor()) {
            var prediction = executor.submit(() -> {
                try {
                    bulk.score(request(1));
                } finally {
                    exited.countDown();
                }
            });
            try {
                assertTrue(running.await(5, TimeUnit.SECONDS));
                assertTrue(prediction.cancel(true));
                assertThrows(CancellationException.class, prediction::get);
                assertFalse(streamClosed.get());
                verify(scorer, never()).close();
                release.countDown();
                assertTrue(exited.await(5, TimeUnit.SECONDS));
                assertTrue(streamClosed.get());
                bulk.close();
                verify(scorer).close();
            } finally {
                release.countDown();
            }
        }
    }

    private OnnxStreamingBulkScorer<String, String> bulk(boolean parallel,
            java.util.function.Function<Map<String, FeatureStoreResponse>, FeatureStoreResponseContainer> provider) {
        return new OnnxStreamingBulkScorer<>(transformer, scorer, parallel, provider);
    }

    private static void await(CountDownLatch latch) {
        try {
            assertTrue(latch.await(5, TimeUnit.SECONDS));
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new IllegalStateException(e);
        }
    }

    private static RankingRequest<String, String> request(int size) {
        return RankingRequest.ofAvailableActions("request", "shared", IntStream.range(0, size)
                .mapToObj(i -> AvailableAction.of(Integer.toString(i), Integer.toString(i),
                        Map.<String, Object>of("request", Integer.toString(i)))).toList());
    }

    private static Stream<List<TransformedAction<String>>> batches(RankingRequest<String, String> request, int size) {
        return IntStream.iterate(0, i -> i < request.actions().size(), i -> i + size)
                .mapToObj(start -> request.actions().subList(start, Math.min(start + size, request.actions().size()))
                        .stream().map(action -> TransformedAction.of(action.actionId(), action.action(),
                                new NamespacedRecordImpl<>(Map.of()), Map.<String, Object>of("transformed", true))).toList());
    }

    private static List<ScoringDecision<String>> decisions(List<TransformedAction<String>> batch) {
        return batch.stream().map(action -> ScoringDecision.of(action.actionId(), action.action(), 1.25,
                Map.<String, Object>of("transformed", true, "query_relevance_score", 0.75))).toList();
    }
}
