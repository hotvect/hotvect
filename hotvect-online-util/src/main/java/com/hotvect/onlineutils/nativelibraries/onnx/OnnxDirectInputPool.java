package com.hotvect.onlineutils.nativelibraries.onnx;

import java.util.LinkedHashMap;
import java.util.Map;
import java.util.Objects;
import java.util.concurrent.ConcurrentLinkedQueue;
import java.util.concurrent.atomic.AtomicInteger;

/**
 * A bounded set of exclusively leased direct input buffers.
 *
 * <p>Pool exhaustion intentionally returns {@code null}: the caller can use the heap implementation
 * rather than turn input-buffer pressure into an inference queue. The host must still establish
 * quiescence before model close.</p>
 */
final class OnnxDirectInputPool implements AutoCloseable {
    private final HotvectOnnxModelSpec modelSpec;
    private final int capacity;
    private final ConcurrentLinkedQueue<Bundle> available = new ConcurrentLinkedQueue<>();
    private final AtomicInteger allocated = new AtomicInteger();
    private volatile boolean closed;

    OnnxDirectInputPool(HotvectOnnxModelSpec modelSpec) {
        this.modelSpec = Objects.requireNonNull(modelSpec, "modelSpec");
        int capacity = modelSpec.inferenceSettings().directInputBufferCount();
        if (capacity <= 0) {
            throw new IllegalArgumentException("ONNX direct input buffer count must be positive: " + capacity);
        }
        this.capacity = capacity;
    }

    Lease tryAcquire() {
        if (closed) {
            return null;
        }
        Bundle reusable = available.poll();
        if (reusable != null) {
            return new Lease(this, reusable);
        }
        while (true) {
            int current = allocated.get();
            if (current >= capacity || closed) {
                return null;
            }
            if (allocated.compareAndSet(current, current + 1)) {
                try {
                    return new Lease(this, new Bundle(modelSpec));
                } catch (RuntimeException | Error failure) {
                    allocated.decrementAndGet();
                    throw failure;
                }
            }
        }
    }

    @Override
    public void close() {
        closed = true;
        available.clear();
    }

    private void release(Bundle bundle) {
        if (!closed) {
            available.offer(bundle);
        }
    }

    static final class Lease implements AutoCloseable {
        private final OnnxDirectInputPool owner;
        private Bundle bundle;

        private Lease(OnnxDirectInputPool owner, Bundle bundle) {
            this.owner = owner;
            this.bundle = bundle;
        }

        Map<String, OnnxInputBuffer> inputs() {
            if (bundle == null) {
                throw new IllegalStateException("ONNX direct input bundle has already been released");
            }
            return bundle.inputs;
        }

        void beginBatch(int batchSize) {
            inputs().values().forEach(input -> input.beginBatch(batchSize));
        }

        @Override
        public void close() {
            if (bundle != null) {
                owner.release(bundle);
                bundle = null;
            }
        }
    }

    private static final class Bundle {
        private final Map<String, OnnxInputBuffer> inputs;

        private Bundle(HotvectOnnxModelSpec modelSpec) {
            inputs = new LinkedHashMap<>(modelSpec.inputs().size());
            modelSpec.inputs().values().forEach(spec -> inputs.put(spec.name(), new OnnxInputBuffer(spec, modelSpec.maxBatchSize())));
        }
    }
}
