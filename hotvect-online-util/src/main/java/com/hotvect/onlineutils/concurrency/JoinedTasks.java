package com.hotvect.onlineutils.concurrency;

import java.util.ArrayList;
import java.util.List;
import java.util.Spliterator;
import java.util.concurrent.ForkJoinPool;
import java.util.concurrent.ForkJoinTask;
import java.util.concurrent.RecursiveTask;
import java.util.function.Function;
import java.util.stream.Stream;

/** Fork/join operations that finish their work before returning or propagating a failure. */
public final class JoinedTasks {
    private JoinedTasks() {}

    /**
     * Joins both tasks, appending the second result to the first task's mutable result list.
     * Each task must also join any children it starts, including when it fails.
     */
    public static <T> List<T> invokeBoth(RecursiveTask<List<T>> first, RecursiveTask<List<T>> second) {
        second.fork();
        List<T> firstResult;
        try {
            firstResult = first.invoke();
        } catch (RuntimeException | Error failure) {
            try {
                second.join();
            } catch (RuntimeException | Error siblingFailure) {
                if (siblingFailure != failure) {
                    failure.addSuppressed(siblingFailure);
                }
            }
            throw failure;
        }
        firstResult.addAll(second.join());
        return firstResult;
    }

    /**
     * Consumes and closes an ordered stream, flattening each callback's results in encounter order.
     * Parallel traversal uses the caller's fork/join pool or the common pool. Both lazy stream
     * evaluation and the callback run within joined tasks, so failures cannot leave siblings active.
     *
     * <p>Parallel streams must use stateless intermediate operations and read-only shared state.
     * Complete stateful operations such as sorting sequentially before constructing the stream:
     * otherwise the JDK can schedule upstream work outside these tasks. Callbacks must be synchronous.</p>
     */
    public static <T, R> List<R> flatMap(
            Stream<T> stream, boolean parallel, Function<? super T, ? extends List<R>> mapper) {
        try (stream) {
            if (!parallel) {
                return stream.sequential().map(mapper).flatMap(List::stream).toList();
            }
            Spliterator<T> source = stream.parallel().spliterator();
            ForkJoinPool pool = ForkJoinTask.getPool();
            int parallelism = pool == null ? ForkJoinPool.getCommonPoolParallelism() : pool.getParallelism();
            long leafSize = Math.max(1, source.estimateSize() / (parallelism * 4L));
            return new FlatMapTask<>(source, leafSize, mapper).invoke();
        }
    }

    private static final class FlatMapTask<T, R> extends RecursiveTask<List<R>> {
        private final Spliterator<T> source;
        private final long leafSize;
        private final Function<? super T, ? extends List<R>> mapper;

        private FlatMapTask(Spliterator<T> source, long leafSize, Function<? super T, ? extends List<R>> mapper) {
            this.source = source;
            this.leafSize = leafSize;
            this.mapper = mapper;
        }

        @Override
        protected List<R> compute() {
            if (source.estimateSize() > leafSize) {
                Spliterator<T> prefix = source.trySplit();
                if (prefix != null) {
                    return invokeBoth(new FlatMapTask<>(prefix, leafSize, mapper), new FlatMapTask<>(source, leafSize, mapper));
                }
            }
            List<R> result = new ArrayList<>();
            source.forEachRemaining(value -> result.addAll(mapper.apply(value)));
            return result;
        }
    }
}
