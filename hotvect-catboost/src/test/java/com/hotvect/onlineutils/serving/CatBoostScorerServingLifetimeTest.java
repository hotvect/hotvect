package com.hotvect.onlineutils.serving;

import com.hotvect.api.algorithms.BulkScorer;
import com.hotvect.api.data.AvailableAction;
import com.hotvect.api.data.Namespace;
import com.hotvect.api.data.ValueType;
import com.hotvect.api.data.common.NamespacedRecordImpl;
import com.hotvect.api.data.ranking.RankingRequest;
import com.hotvect.api.data.ranking.TransformedAction;
import com.hotvect.catboost.CatBoostBulkScorer;
import com.hotvect.catboost.CatBoostFeatureType;
import com.hotvect.catboost.CatBoostStreamingBulkScorer;
import com.hotvect.core.transform.Computing;
import com.hotvect.core.transform.ranking.ComputingCandidate;
import com.hotvect.core.transform.ranking.ComputingRankingRequest;
import com.hotvect.core.transform.ranking.ComputingRankingTransformer;
import com.hotvect.core.transform.ranking.PreparedBatchStream;
import com.hotvect.core.transform.ranking.StreamingRankingTransformer;
import com.hotvect.onlineutils.nativelibraries.catboost.HotvectCatBoostModel;
import it.unimi.dsi.fastutil.doubles.DoubleArrayList;
import org.junit.jupiter.api.Timeout;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;

import java.util.List;
import java.util.Map;
import java.util.TreeSet;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.Executors;
import java.util.concurrent.ForkJoinPool;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;
import java.util.concurrent.atomic.AtomicBoolean;
import java.util.function.Consumer;
import java.util.stream.Stream;

import static org.junit.jupiter.api.Assertions.*;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.Mockito.*;

/** Tests actual generation retirement without racing disposal of a real native model. */
@SuppressWarnings("unchecked")
@Timeout(15)
class CatBoostScorerServingLifetimeTest {
    private enum Feature implements Namespace {
        ACTION_ID;

        @Override
        public ValueType getFeatureValueType() {
            return CatBoostFeatureType.NUMERICAL;
        }
    }

    @ParameterizedTest
    @MethodSource("failures")
    void retiredGenerationWaitsForEveryWorker(
            boolean streaming, boolean failInTransform, boolean throwError, String blockedId) throws Exception {
        var entered = new CountDownLatch(1);
        var failed = new CountDownLatch(1);
        var release = new CountDownLatch(1);
        var finished = new CountDownLatch(1);
        var streamClosed = new AtomicBoolean();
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
        var model = mock(HotvectCatBoostModel.class);
        when(model.predict(any(float[][].class), any(String[][].class), any(String[][].class), any(float[][][].class)))
                .thenAnswer(invocation -> {
                    float[][] numeric = invocation.getArgument(0);
                    String id = Integer.toString((int) numeric[0][0]);
                    try {
                        if (!failInTransform) work.accept(id);
                        return new DoubleArrayList(new double[]{1});
                    } finally {
                        if (id.equals(blockedId)) finished.countDown();
                    }
                });
        doAnswer(ignored -> {
            assertEquals(0, finished.getCount(), "generation cleanup must wait for the blocked worker");
            return null;
        }).when(model).close();
        var request = RankingRequest.ofAvailableActions("request", "shared", List.of(
                AvailableAction.of("0", "0", Map.<String, Object>of()),
                AvailableAction.of("1", "1", Map.<String, Object>of())));
        Consumer<String> transform = id -> { if (failInTransform) work.accept(id); };
        BulkScorer<String, String> bulk;
        if (streaming) {
            StreamingRankingTransformer<String, String> transformer = mock(StreamingRankingTransformer.class);
            doReturn(new TreeSet<>(List.of(Feature.ACTION_ID))).when(transformer).getUsedFeatures();
            when(transformer.prepareBatchStream(request)).thenAnswer(ignored -> new PreparedBatchStream<>(
                    request.actions().stream().map(action -> {
                        transform.accept(action.actionId());
                        return List.of(row(action.actionId()));
                    }).onClose(() -> {
                        assertEquals(0, finished.getCount(), "stream cleanup must wait for the blocked worker");
                        streamClosed.set(true);
                    }), Map.of()));
            bulk = new CatBoostStreamingBulkScorer<>(transformer, model, "regression", true);
        } else {
            ComputingRankingTransformer<String, String> transformer = mock(ComputingRankingTransformer.class);
            doReturn(new TreeSet<>(List.of(Feature.ACTION_ID))).when(transformer).getUsedFeatures();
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
            bulk = new CatBoostBulkScorer<>(transformer, model, 1, "regression");
        }

        var generation = new RetainedResource<>(bulk, "CatBoost test generation", "catboost-test-cleanup",
                failure -> { throw new AssertionError(failure); });
        var lease = generation.tryAcquire();
        generation.release(); // Retire while this invocation still holds the generation.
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
                assertFalse(streamClosed.get());
                verify(model, never()).close();
                release.countDown();
                var failure = assertThrows(ExecutionException.class, () -> prediction.get(5, TimeUnit.SECONDS)).getCause();
                Class<? extends Throwable> expectedType = throwError ? AssertionError.class : IllegalStateException.class;
                assertInstanceOf(expectedType, failure);
                generation.whenClosed().get(5, TimeUnit.SECONDS);
                assertEquals(0, finished.getCount());
                assertEquals(streaming, streamClosed.get());
                verify(model).close();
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
        return TransformedAction.of(id, id, new NamespacedRecordImpl<Namespace, Object>(
                Map.of(Feature.ACTION_ID, Float.parseFloat(id))));
    }

    private static void await(CountDownLatch latch) {
        try {
            // Allow the sibling to run even in a pool configured with one worker.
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
