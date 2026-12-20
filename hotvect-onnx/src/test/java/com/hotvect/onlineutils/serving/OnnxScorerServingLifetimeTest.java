package com.hotvect.onlineutils.serving;

import com.hotvect.api.algorithms.BulkScorer;
import com.hotvect.api.data.AvailableAction;
import com.hotvect.api.data.Namespace;
import com.hotvect.api.data.common.NamespacedRecord;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.ranking.TransformedAction;
import com.hotvect.api.data.scoring.ScoringDecision;
import com.hotvect.core.transform.Computing;
import com.hotvect.core.transform.ranking.ComputingCandidate;
import com.hotvect.core.transform.ranking.ComputingRankingRequest;
import com.hotvect.core.transform.ranking.ComputingRankingTransformer;
import com.hotvect.core.transform.ranking.PreparedBatchStream;
import com.hotvect.core.transform.ranking.StreamingRankingTransformer;
import com.hotvect.onnx.OnnxBulkScorer;
import com.hotvect.onnx.OnnxStreamingBulkScorer;
import com.hotvect.onnx.OnnxTransformedActionScorer;
import org.junit.jupiter.api.Timeout;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;

import java.util.List;
import java.util.Map;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Executors;
import java.util.concurrent.ForkJoinPool;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.function.Consumer;
import java.util.stream.Stream;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyList;
import static org.mockito.Mockito.*;

/** Uses the serving runtime's actual generation lease and cleanup, including exceptional invocations. */
@SuppressWarnings("unchecked")
@Timeout(15)
class OnnxScorerServingLifetimeTest {
    @ParameterizedTest
    @MethodSource("failures")
    void retiredGenerationWaitsForEveryWorker(
            boolean streaming, boolean failInTransform, boolean throwError, String blockedId) throws Exception {
        var entered = new CountDownLatch(1);
        var failed = new CountDownLatch(1);
        var release = new CountDownLatch(1);
        var finished = new CountDownLatch(1);
        Consumer<String> work = id -> {
            if (id.equals(blockedId)) {
                entered.countDown();
                await(release);
            } else {
                await(entered);
                failed.countDown();
                if (throwError) throw new AssertionError("injected failure");
                throw new IllegalStateException("injected failure");
            }
        };
        OnnxTransformedActionScorer<String> delegate = mock(OnnxTransformedActionScorer.class);
        when(delegate.scoreTransformed(anyList())).thenAnswer(invocation -> {
            List<TransformedAction<String>> batch = invocation.getArgument(0);
            var action = batch.getFirst();
            try {
                if (!failInTransform) work.accept(action.actionId());
                return List.of(ScoringDecision.of(action.actionId(), action.action(), 1, Map.of()));
            } finally {
                if (action.actionId().equals(blockedId)) finished.countDown();
            }
        });
        doAnswer(ignored -> {
            assertEquals(0, finished.getCount(), "generation cleanup must wait for the blocked worker");
            return null;
        }).when(delegate).close();
        var request = RankingRequest.ofAvailableActions("request", "shared", List.of(
                AvailableAction.of("0", "0", Map.<String, Object>of()),
                AvailableAction.of("1", "1", Map.<String, Object>of())));
        Consumer<String> transform = id -> { if (failInTransform) work.accept(id); };
        BulkScorer<String, String> bulk;
        if (streaming) {
            StreamingRankingTransformer<String, String> transformer = mock(StreamingRankingTransformer.class);
            when(transformer.prepareBatchStream(request)).thenAnswer(ignored -> new PreparedBatchStream<>(
                    request.actions().stream().map(action -> {
                        transform.accept(action.actionId());
                        return List.of(row(action.actionId()));
                    }), Map.of()));
            bulk = new OnnxStreamingBulkScorer<>(transformer, delegate);
        } else {
            ComputingRankingTransformer<String, String> transformer = mock(ComputingRankingTransformer.class);
            var shared = Computing.builder(request).build();
            var candidates = request.actions().stream().map(action -> new ComputingCandidate<>(action.actionId(),
                    shared, Computing.builder(action.action()).build(), null, null, null)).toList();
            when(transformer.prepare(request)).thenReturn(new ComputingRankingRequest<>(request, shared, candidates));
            when(transformer.transform(any(ComputingRankingRequest.class))).thenAnswer(invocation -> {
                ComputingRankingRequest<String, String> batch = invocation.getArgument(0);
                return batch.candidates().stream().map(candidate -> {
                    transform.accept(candidate.actionId());
                    return row(candidate.actionId());
                }).toList();
            });
            bulk = new OnnxBulkScorer<>(transformer, delegate, 1);
        }

        var generation = new RetainedResource<>(bulk, "ONNX test generation", "onnx-test-cleanup",
                failure -> { throw new AssertionError(failure); });
        var lease = generation.tryAcquire();
        generation.release(); // Retire the generation while this invocation still owns its lease.
        try (var executor = Executors.newSingleThreadExecutor()) {
            var prediction = executor.submit(() -> {
                try (lease) {
                    return bulk.score(request);
                }
            });
            try {
                assertTrue(failed.await(5, TimeUnit.SECONDS));
                assertThrows(TimeoutException.class, () -> prediction.get(100, TimeUnit.MILLISECONDS));
                assertFalse(generation.whenClosed().isDone());
                verify(delegate, never()).close();
                release.countDown();
                var failure = assertThrows(ExecutionException.class, () -> prediction.get(5, TimeUnit.SECONDS)).getCause();
                Class<? extends Throwable> expectedType = throwError ? AssertionError.class : IllegalStateException.class;
                assertInstanceOf(expectedType, failure);
                generation.whenClosed().get(5, TimeUnit.SECONDS);
                assertEquals(0, finished.getCount());
                verify(delegate).close();
            } finally {
                release.countDown();
            }
        }
    }

    static Stream<Arguments> failures() {
        return Stream.of(false, true).flatMap(streaming -> Stream.of(false, true).flatMap(transform ->
                Stream.of(false, true).flatMap(error -> Stream.of("0", "1").map(blocked ->
                        Arguments.of(streaming, transform, error, blocked)))));
    }

    private static TransformedAction<String> row(String id) {
        return TransformedAction.of(id, id, NamespacedRecord.<Namespace, Object>empty());
    }

    private static void await(CountDownLatch latch) {
        try {
            // Let even a one-worker fork/join pool run the sibling needed by this test's rendezvous.
            ForkJoinPool.managedBlock(new ForkJoinPool.ManagedBlocker() {
                public boolean isReleasable() { return latch.getCount() == 0; }
                public boolean block() throws InterruptedException {
                    assertTrue(latch.await(5, TimeUnit.SECONDS));
                    return true;
                }
            });
        } catch (InterruptedException e) {
            Thread.currentThread().interrupt();
            throw new AssertionError(e);
        }
    }
}
