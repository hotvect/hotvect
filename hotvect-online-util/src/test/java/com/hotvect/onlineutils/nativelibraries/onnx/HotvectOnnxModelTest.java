package com.hotvect.onlineutils.nativelibraries.onnx;

import ai.onnxruntime.OnnxTensor;
import ai.onnxruntime.OnnxTensorLike;
import ai.onnxruntime.OrtEnvironment;
import ai.onnxruntime.OrtException;
import ai.onnxruntime.OrtSession;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.api.data.Namespace;
import com.hotvect.api.data.common.NamespacedRecord;
import com.hotvect.api.data.ranking.TransformedAction;
import org.junit.jupiter.api.AfterEach;
import org.junit.jupiter.api.BeforeEach;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.CsvSource;
import org.junit.jupiter.params.provider.ValueSource;
import org.mockito.MockedStatic;

import java.io.ByteArrayInputStream;
import java.io.InputStream;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.Base64;
import java.util.List;
import java.util.Map;
import java.util.Optional;
import java.util.Set;
import java.util.concurrent.CountDownLatch;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.CopyOnWriteArrayList;
import java.util.concurrent.Executors;
import java.util.stream.IntStream;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.atomic.AtomicInteger;
import java.util.concurrent.atomic.AtomicReference;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;
import static org.mockito.ArgumentMatchers.any;
import static org.mockito.ArgumentMatchers.anyMap;
import static org.mockito.ArgumentMatchers.anyString;
import static org.mockito.ArgumentMatchers.eq;
import static org.mockito.Mockito.CALLS_REAL_METHODS;
import static org.mockito.Mockito.doAnswer;
import static org.mockito.Mockito.doReturn;
import static org.mockito.Mockito.doThrow;
import static org.mockito.Mockito.mock;
import static org.mockito.Mockito.mockStatic;
import static org.mockito.Mockito.mockConstruction;
import static org.mockito.Mockito.never;
import static org.mockito.Mockito.spy;
import static org.mockito.Mockito.verify;
import static org.mockito.Mockito.when;
import static com.hotvect.onlineutils.nativelibraries.onnx.OnnxInferenceSettings.InputTensorStorage.DIRECT;

class HotvectOnnxModelTest {
    // ONNX IR8/opset13: Identity(feature: FLOAT[batch]) -> score: FLOAT[batch].
    private static final String IDENTITY_MODEL =
            "CAgSEG9ubngtYnVmZmVyLXRlc3Q6XAoaCgdmZWF0dXJlEgVzY29yZSIISWRlbnRpdHkSCGlkZW50aXR5"
                    + "WhoKB2ZlYXR1cmUSDwoNCAESCQoHEgViYXRjaGIYCgVzY29yZRIPCg0IARIJCgcSBWJhdGNoQgIQDQ==";
    private Path modelPath;
    private OnnxModelFixture fixture;

    @BeforeEach
    void createFixture() throws Exception {
        Path directory = Files.createDirectories(Path.of("target", "onnx-model-tests"));
        modelPath = Files.createTempFile(directory, "identity-", ".onnx");
        Files.write(modelPath, Base64.getDecoder().decode(IDENTITY_MODEL));
        fixture = new OnnxModelFixture(modelPath);
    }

    @AfterEach
    void deleteFixture() throws Exception {
        Files.deleteIfExists(modelPath);
    }

    @Test
    void loadsModelFromParameterStreams() throws Exception {
        try (var model = HotvectOnnxModel.fromParameters(
                fixture.parameters(), OrtEnvironment.getEnvironment(), configured(fixture.spec, 2, 1))) {
            assertThat(model.getOrtSession()).isNotNull();
        }
    }

    @Test
    void callerInferencePreservesBatchOrderAndClosesNativeResources() throws Exception {
        OrtEnvironment environment = spy(OrtEnvironment.getEnvironment());
        doAnswer(invocation -> spy((OrtSession) invocation.callRealMethod()))
                .when(environment).createSession(anyString(), any(OrtSession.SessionOptions.class));
        Set<Thread> workers = ConcurrentHashMap.newKeySet();
        List<OnnxTensor> tensors = new CopyOnWriteArrayList<>();
        OrtSession session;
        try (var model = HotvectOnnxModel.fromParameters(fixture.parameters(), environment, configured(fixture.spec, 6, 2))) {
            session = model.getOrtSession();
            AtomicInteger calls = new AtomicInteger();
            doAnswer(invocation -> {
                Map<String, OnnxTensorLike> inputs = invocation.getArgument(0);
                OnnxTensor tensor = (OnnxTensor) inputs.get("feature");
                tensors.add(tensor);
                workers.add(Thread.currentThread());
                calls.incrementAndGet();
                OrtSession.Result result = (OrtSession.Result) invocation.callRealMethod();
                tensors.add((OnnxTensor) result.get("score").orElseThrow());
                return result;
            }).when(session).run(anyMap());

            var scores = model.predictBatches(
                    List.of(rows(1, 2, 3), rows(4, 5, 6), rows(7), rows(8, 9), rows(10)), Set.of(Feature.feature));
            assertThat(scores).hasSize(5);
            assertThat(scores.getFirst().get("score").toDoubleArray()).containsExactly(1, 2, 3);
            assertThat(scores.get(1).get("score").toDoubleArray()).containsExactly(4, 5, 6);
            assertThat(scores.get(2).get("score").toDoubleArray()).containsExactly(7);
            assertThat(scores.get(3).get("score").toDoubleArray()).containsExactly(8, 9);
            assertThat(scores.getLast().get("score").toDoubleArray()).containsExactly(10);
            assertThat(workers).containsExactly(Thread.currentThread());
            assertThat(tensors).allMatch(OnnxTensor::isClosed);
            int previousCalls = calls.get();
            assertThat(model.predict(rows(1, 2, 3, 4, 5, 6), Set.of(Feature.feature)).get("score").toDoubleArray())
                    .containsExactly(1, 2, 3, 4, 5, 6);
            assertThat(calls.get()).isEqualTo(previousCalls + 1);
            assertThat(model.predict(rows(-9), Set.of(Feature.feature)).get("score").toDoubleArray())
                    .containsExactly(-9);
            assertThat(model.predict(List.of(), Set.of()).get("score").toDoubleArray()).isEmpty();
            assertThat(model.predictBatches(List.of(), Set.of())).isEmpty();
            assertThatThrownBy(() -> model.predict(rows(1), Set.of()))
                    .isInstanceOf(IllegalArgumentException.class).hasMessageContaining("Missing feature namespace");
            assertThat(model.predict(rows(7, 8), Set.of(Feature.feature)).get("score").toDoubleArray())
                    .containsExactly(7, 8);
            assertThat(scores.getFirst().get("score").toDoubleArray()).containsExactly(1, 2, 3);
            assertThat(scores.getLast().get("score").toDoubleArray()).containsExactly(10);
            assertThatThrownBy(() -> model.predict(rows(1, 2, 3, 4, 5, 6, 7), Set.of(Feature.feature)))
                    .hasMessageContaining("maxBatchSize 6");
            assertThatThrownBy(() -> model.predictBatches(List.of(rows(1, 2, 3, 4, 5, 6, 7)), Set.of(Feature.feature)))
                    .hasMessageContaining("maxBatchSize 6");
        }
        verify(session).close();
        verify(environment, never()).close();
    }

    @ParameterizedTest
    @ValueSource(ints = {0, 60, 61, 1500, 2000})
    void nativeInferencePreservesAllCandidatesAcrossBatchBoundaries(int size) throws Exception {
        var actions = IntStream.range(0, size).mapToObj(i -> row((float) i)).toList();
        var batches = IntStream.iterate(0, i -> i < size, i -> i + 60)
                .mapToObj(i -> actions.subList(i, Math.min(i + 60, size))).toList();
        try (var model = HotvectOnnxModel.fromParameters(fixture.parameters(), OrtEnvironment.getEnvironment(), configured(fixture.spec, 60, 2))) {
            var predictions = model.predictBatches(batches, Set.of(Feature.feature));
            assertThat(predictions).hasSize(Math.ceilDiv(size, 60));
            assertThat(predictions.stream().flatMapToDouble(batch -> batch.get("score").doubleStream()).toArray())
                    .containsExactly(IntStream.range(0, size).asDoubleStream().toArray());
        }
    }

    @Test
    void ownsNoExecutorReusableThreadLocalOrLifecycleCounter() throws Exception {
        assertThat(HotvectOnnxModel.class.getDeclaredFields()).noneMatch(field ->
                java.util.concurrent.Executor.class.isAssignableFrom(field.getType())
                        || ThreadLocal.class.isAssignableFrom(field.getType())
                        || field.getType().getName().startsWith("java.util.concurrent.atomic.")
                        || java.util.concurrent.locks.Lock.class.isAssignableFrom(field.getType())
                        || java.util.concurrent.locks.ReadWriteLock.class.isAssignableFrom(field.getType()));
        assertThat(HotvectOnnxModel.class.getDeclaredMethods())
                .noneMatch(method -> java.lang.reflect.Modifier.isSynchronized(method.getModifiers()));
        try (var model = fixture.model(1)) {
            assertThat(model.predict(rows(3), Set.of(Feature.feature)).get("score").toDoubleArray()).containsExactly(3);
        }
    }

    @Test
    void sequentialListFailureClosesEnteredBatchesAndDoesNotStartLaterBatches() throws Exception {
        List<OnnxTensor> inputs = new CopyOnWriteArrayList<>();
        AtomicInteger calls = new AtomicInteger();
        try (var model = spy(fixture.model(2))) {
            doAnswer(invocation -> {
                Map<String, OnnxTensorLike> tensors = invocation.getArgument(0);
                OnnxTensor input = (OnnxTensor) tensors.get("feature");
                inputs.add(input);
                if (calls.incrementAndGet() == 2) {
                    throw new IllegalStateException("injected list failure");
                }
                return invocation.callRealMethod();
            }).when(model).run(anyMap());
            assertThatThrownBy(() -> model.predictBatches(List.of(rows(1), rows(2), rows(3)), Set.of(Feature.feature)))
                    .hasMessageContaining("injected list failure");
            assertThat(inputs).hasSize(2).allMatch(OnnxTensor::isClosed);
            assertThat(model.predict(rows(4), Set.of(Feature.feature)).get("score").toDoubleArray()).containsExactly(4);
        }
    }

    @Test
    void legacyThreadCountDoesNotChangePredictionsAcrossRequests() throws Exception {
        try (var pooled = HotvectOnnxModel.fromParameters(fixture.parameters(), OrtEnvironment.getEnvironment(), configured(fixture.spec, 4, 3));
             var singleWorker = fixture.model(4)) {
            List<List<TransformedAction<String>>> batches = List.of(
                    rows(1, 2, 3, 4), rows(-5, 6, 7, 8), rows(9, 10));
            var expected = singleWorker.predictBatches(batches, Set.of(Feature.feature));
            var actual = pooled.predictBatches(batches, Set.of(Feature.feature));
            for (int i = 0; i < batches.size(); i++) {
                assertThat(actual.get(i).get("score").toDoubleArray())
                        .containsExactly(expected.get(i).get("score").toDoubleArray());
            }
            assertThat(pooled.predictBatches(List.of(rows(-1)), Set.of(Feature.feature))
                    .getFirst().get("score").toDoubleArray()).containsExactly(-1);
            assertThat(actual.getFirst().get("score").toDoubleArray()).containsExactly(1, 2, 3, 4);
        }
    }

    @ParameterizedTest
    @CsvSource({"true,8,1,SEQUENTIAL", "false,1,1,SEQUENTIAL", "false,8,8,PARALLEL"})
    void factoryAppliesNativeSettingsBeforeSessionCreationAndClosesOwnedOptions(
            boolean defaults, int intraThreads, int interThreads, OrtSession.SessionOptions.ExecutionMode mode) throws Exception {
        OrtEnvironment environment = mock(OrtEnvironment.class);
        OrtSession session = mock(OrtSession.class);
        when(environment.createSession(anyString(), any(OrtSession.SessionOptions.class))).thenAnswer(invocation -> {
            OrtSession.SessionOptions configured = invocation.getArgument(1);
            verify(configured).setOptimizationLevel(OrtSession.SessionOptions.OptLevel.ALL_OPT);
            verify(configured).setIntraOpNumThreads(intraThreads);
            verify(configured).setInterOpNumThreads(interThreads);
            verify(configured).setExecutionMode(mode);
            verify(configured, never()).close();
            return session;
        });
        assertThatThrownBy(() -> configured(fixture.spec, 2, 0))
                .hasMessageContaining("thread_count");
        try (var options = mockConstruction(OrtSession.SessionOptions.class);
             var model = defaults
                     ? HotvectOnnxModel.fromParameters(fixture.parameters(), environment, fixture.spec)
                     : HotvectOnnxModel.fromParameters(fixture.parameters(), environment,
                             configured(fixture.spec, 60, 36, intraThreads, interThreads, mode))) {
            assertThat(options.constructed()).hasSize(1);
            var configured = options.constructed().getFirst();
            verify(configured).close();
        }
    }

    @Test
    void factoryRetainsCallerOwnedOptionsAndInitializationOverloads() throws Exception {
        OrtEnvironment environment = mock(OrtEnvironment.class);
        OrtSession session = mock(OrtSession.class);
        OrtSession.SessionOptions options = mock(OrtSession.SessionOptions.class);
        when(environment.createSession(anyString(), eq(options))).thenReturn(session);
        try (var model = HotvectOnnxModel.fromParameters(fixture.parameters(), environment, options, fixture.spec)) {
            verify(options).setIntraOpNumThreads(8);
            verify(options).setInterOpNumThreads(1);
            verify(options).setExecutionMode(OrtSession.SessionOptions.ExecutionMode.SEQUENTIAL);
        }
        verify(options, never()).close();
        verify(environment, never()).close();
    }

    @ParameterizedTest
    @CsvSource({"true,8,1,SEQUENTIAL", "false,1,1,SEQUENTIAL", "false,8,8,PARALLEL"})
    void callerOwnedNativeOptionsAreConfiguredBeforeRealSessionCreationAndRemainOpen(
            boolean defaults, int intraThreads, int interThreads, OrtSession.SessionOptions.ExecutionMode mode) throws Exception {
        OrtEnvironment environment = spy(OrtEnvironment.getEnvironment());
        try (var options = spy(new OrtSession.SessionOptions())) {
            doAnswer(invocation -> {
                verify(options).setIntraOpNumThreads(intraThreads);
                verify(options).setInterOpNumThreads(interThreads);
                verify(options).setExecutionMode(mode);
                verify(options, never()).close();
                return invocation.callRealMethod();
            }).when(environment).createSession(anyString(), eq(options));
            try (var model = defaults
                    ? HotvectOnnxModel.fromParameters(fixture.parameters(), environment, options, configured(fixture.spec, 60, 36))
                    : HotvectOnnxModel.fromParameters(fixture.parameters(), environment, options,
                            configured(fixture.spec, 60, 36, intraThreads, interThreads, mode))) {
                var predictions = model.predictBatches(
                        List.of(rows(1, 2, 3), rows(4), rows(-1, 8)), Set.of(Feature.feature));
                assertThat(predictions.stream().flatMapToDouble(batch -> batch.get("score").doubleStream()).toArray())
                        .containsExactly(1, 2, 3, 4, -1, 8);
            }
            verify(environment).createSession(anyString(), eq(options));
            verify(options, never()).close();
            options.setIntraOpNumThreads(2);
        }
        verify(environment, never()).close();
    }

    @Test
    void rejectsInvalidNativeSettingsBeforeChangingOptionsOrOpeningSession() throws Exception {
        OrtEnvironment environment = mock(OrtEnvironment.class);
        OrtSession.SessionOptions options = mock(OrtSession.SessionOptions.class);
        var parallel = OrtSession.SessionOptions.ExecutionMode.PARALLEL;
        for (int value : new int[]{0, -1}) {
            assertThatThrownBy(() -> configured(fixture.spec, 60, 36, value, 8, parallel))
                    .isInstanceOf(IllegalArgumentException.class).hasMessageContaining("intra_op_num_threads");
            assertThatThrownBy(() -> configured(fixture.spec, 60, 36, 8, value, parallel))
                    .isInstanceOf(IllegalArgumentException.class).hasMessageContaining("inter_op_num_threads");
            assertThatThrownBy(() -> configured(fixture.spec, 60, 36, value, 8, parallel))
                    .isInstanceOf(IllegalArgumentException.class).hasMessageContaining("intra_op_num_threads");
            assertThatThrownBy(() -> configured(fixture.spec, 60, 36, 8, value, parallel))
                    .isInstanceOf(IllegalArgumentException.class).hasMessageContaining("inter_op_num_threads");
        }
        assertThatThrownBy(() -> configured(fixture.spec, 60, 36, 8, 8, null))
                .isInstanceOf(IllegalArgumentException.class).hasMessageContaining("execution_mode");
        assertThatThrownBy(() -> configured(fixture.spec, 60, 36, 8, 8, null))
                .isInstanceOf(IllegalArgumentException.class).hasMessageContaining("execution_mode");
        org.mockito.Mockito.verifyNoInteractions(environment, options);
    }

    @Test
    void failedSessionCreationDoesNotCloseCallerOwnedOptions() throws Exception {
        OrtEnvironment environment = mock(OrtEnvironment.class);
        OrtSession.SessionOptions options = mock(OrtSession.SessionOptions.class);
        when(environment.createSession(anyString(), eq(options))).thenThrow(new OrtException("injected load failure"));
        assertThatThrownBy(() -> HotvectOnnxModel.fromParameters(fixture.parameters(), environment, options,
                configured(fixture.spec, 60, 36, 8, 8, OrtSession.SessionOptions.ExecutionMode.PARALLEL)))
                .hasRootCauseMessage("injected load failure");
        verify(options, never()).close();
        verify(environment, never()).close();
    }

    @ParameterizedTest
    @CsvSource(value = {
            "HEAP;[1,1,1,1];ranks 0-3",
            "DIRECT;[1,1,1,1];ranks 0-3",
            "HEAP;[100000000];capacity",
            "DIRECT;[100000000];capacity"
    }, delimiter = ';')
    void invalidInputsDoNotMaterializeParameters(
            OnnxInferenceSettings.InputTensorStorage storage, String shape, String message,
            @TempDir Path temporaryModels) throws Exception {
        var invalid = configured(spec("\"feature\":{\"dtype\":\"float32\",\"shape\":" + shape + "}", "float32"),
                60, 1, 8, 1, OrtSession.SessionOptions.ExecutionMode.SEQUENTIAL, storage, 1);
        var parameters = fixture.parameters();
        OrtEnvironment environment = mock(OrtEnvironment.class);
        try (var files = mockStatic(Files.class, CALLS_REAL_METHODS)) {
            files.when(() -> Files.createTempDirectory("hotvect-onnx-model-"))
                    .thenAnswer(ignored -> Files.createTempDirectory(temporaryModels, "model-"));
            assertThatThrownBy(() -> HotvectOnnxModel.fromParameters(parameters, environment, invalid))
                    .isInstanceOf(IllegalArgumentException.class).hasMessageContaining(message);
            try (var entries = Files.list(temporaryModels)) {
                assertThat(entries).isEmpty();
            }
            verify(environment, never()).createSession(anyString(), any(OrtSession.SessionOptions.class));
        } finally {
            for (InputStream stream : parameters.values()) {
                stream.close();
            }
        }
    }

    @Test
    void predictsFullRemainderAndEmptyBatchesWithoutStaleValues() throws Exception {
        try (HotvectOnnxModel model = spy(fixture.model(3))) {
            List<OnnxTensor> borrowedInputs = new ArrayList<>();
            AtomicInteger calls = new AtomicInteger();
            doAnswer(invocation -> {
                Map<String, OnnxTensor> inputs = invocation.getArgument(0);
                assertThat(borrowedInputs).allMatch(OnnxTensor::isClosed);
                borrowedInputs.addAll(inputs.values());
                calls.incrementAndGet();
                return invocation.callRealMethod();
            }).when(model).run(anyMap());
            assertThat(model.predict(rows(1, 2, 3), Set.of(Feature.feature)).get("score").toDoubleArray())
                    .containsExactly(1, 2, 3);
            assertThat(model.predict(rows(-9), Set.of(Feature.feature)).get("score").toDoubleArray())
                    .containsExactly(-9);
            assertThat(model.predict(rows(4, 5), Set.of(Feature.feature)).get("score").toDoubleArray())
                    .containsExactly(4, 5);
            assertThat(model.predict(List.of(), Set.of()).get("score").toDoubleArray()).isEmpty();
            assertThat(calls.get()).isEqualTo(3);
            assertThat(borrowedInputs).allMatch(OnnxTensor::isClosed);
            assertThatThrownBy(() -> model.predict(rows(1, 2, 3, 4), Set.of(Feature.feature)))
                    .hasMessageContaining("batch size 4").hasMessageContaining("maxBatchSize 3");
        }
    }

    @Test
    void reportsMissingFeaturesAndWrongValuesThenRecovers() throws Exception {
        try (HotvectOnnxModel model = fixture.model(2)) {
            assertThatThrownBy(() -> model.predict(rows(1), Set.of()))
                    .hasMessageContaining("feature").hasMessageContaining("namespace");
            assertThatThrownBy(() -> model.predict(List.of(row(null)), Set.of(Feature.feature)))
                    .hasMessageContaining("feature").hasMessageContaining("row 0").hasMessageContaining("missing");
            assertThatThrownBy(() -> model.predict(List.of(row(new long[]{1})), Set.of(Feature.feature)))
                    .hasMessageContaining("FLOAT32").hasMessageContaining("Number").hasMessageContaining("long[]");
            assertThat(model.predict(rows(7), Set.of(Feature.feature)).get("score").toDoubleArray()).containsExactly(7);
        }
    }

    @Test
    void closesPreviouslyCreatedTensorsWhenLaterTensorCreationFails() throws Exception {
        HotvectOnnxModelSpec spec = spec("""
                "feature":{"dtype":"float32","shape":[]},
                "second":{"dtype":"float32","shape":[]}
                """, "float32");
        OrtEnvironment environment = OrtEnvironment.getEnvironment();
        try (var model = spy(HotvectOnnxModel.fromParameters(fixture.parameters(), environment, configured(spec, 2, 1)))) {
            AtomicInteger creates = new AtomicInteger();
            AtomicReference<OnnxTensor> first = new AtomicReference<>();
            doAnswer(batch -> {
                // Tensor creation and native execution stay on this caller.
                try (MockedStatic<OnnxTensor> tensors = mockStatic(OnnxTensor.class, CALLS_REAL_METHODS)) {
                    tensors.when(() -> OnnxTensor.createTensor(eq(environment), any(Object.class)))
                            .thenAnswer(invocation -> {
                                if (creates.incrementAndGet() == 2) {
                                    throw new OrtException("injected tensor failure");
                                }
                                OnnxTensor tensor = (OnnxTensor) invocation.callRealMethod();
                                first.set(tensor);
                                return tensor;
                            });
                    return batch.callRealMethod();
                }
            }).when(model).predictBatch(any(), any());
            assertThatThrownBy(() -> model.predict(rows(2), Set.of(Feature.feature, Feature.second)))
                    .hasMessageContaining("second").hasRootCauseInstanceOf(OrtException.class);
            assertThat(first.get().isClosed()).isTrue();
        }
    }

    @Test
    void closesInputsAndResultAfterExtractionFailure() throws Exception {
        HotvectOnnxModelSpec spec = spec("\"feature\":{\"dtype\":\"float32\",\"shape\":[]}", "float32");
        try (HotvectOnnxModel model = spy(HotvectOnnxModel.fromParameters(fixture.parameters(), OrtEnvironment.getEnvironment(), configured(spec, 2, 1)))) {
            AtomicReference<OnnxTensor> input = new AtomicReference<>();
            AtomicReference<OnnxTensor> output = new AtomicReference<>();
            doAnswer(invocation -> {
                Map<String, OnnxTensor> inputs = invocation.getArgument(0);
                input.set(inputs.get("feature"));
                OrtSession.Result result = (OrtSession.Result) invocation.callRealMethod();
                output.set((OnnxTensor) result.get("score").orElseThrow());
                OnnxTensor failingOutput = spy(output.get());
                doThrow(new OrtException("injected extraction failure")).when(failingOutput).getValue();
                OrtSession.Result failingResult = spy(result);
                doReturn(Optional.of(failingOutput)).when(failingResult).get("score");
                return failingResult;
            }).when(model).run(anyMap());
            assertThatThrownBy(() -> model.predict(rows(1), Set.of(Feature.feature)))
                    .hasMessageContaining("Failed to extract ONNX output tensor");
            assertThat(input.get().isClosed()).isTrue();
            assertThat(output.get().isClosed()).isTrue();
        }
    }

    @Test
    void releasesInputsAfterRunFailureAndAllowsNextBatch() throws Exception {
        try (HotvectOnnxModel model = spy(fixture.model(2))) {
            AtomicReference<OnnxTensor> first = new AtomicReference<>();
            AtomicInteger calls = new AtomicInteger();
            doAnswer(invocation -> {
                if (calls.getAndIncrement() == 0) {
                    Map<String, OnnxTensor> inputs = invocation.getArgument(0);
                    first.set(inputs.get("feature"));
                    throw new IllegalStateException("injected run failure");
                }
                assertThat(first.get().isClosed()).isTrue();
                return invocation.callRealMethod();
            }).when(model).run(anyMap());
            assertThatThrownBy(() -> model.predict(rows(1, 2), Set.of(Feature.feature)))
                    .hasMessageContaining("injected run failure");
            assertThat(first.get().isClosed()).isTrue();
            assertThat(model.predict(rows(8), Set.of(Feature.feature)).get("score").toDoubleArray()).containsExactly(8);
        }
    }

    @Test
    void concurrentRequestsOverlapNativeExecutionWithIndependentHeapInputs() throws Exception {
        CountDownLatch running = new CountDownLatch(1);
        CountDownLatch release = new CountDownLatch(1);
        CountDownLatch secondStarted = new CountDownLatch(1);
        try (HotvectOnnxModel model = spy(fixture.model(2));
             var executor = Executors.newFixedThreadPool(2)) {
            AtomicInteger calls = new AtomicInteger();
            AtomicReference<OnnxTensor> previous = new AtomicReference<>();
            doAnswer(invocation -> {
                if (calls.incrementAndGet() == 1) {
                    Map<String, OnnxTensor> inputs = invocation.getArgument(0);
                    previous.set(inputs.get("feature"));
                    running.countDown();
                    assertThat(release.await(5, TimeUnit.SECONDS)).isTrue();
                } else {
                    assertThat(previous.get().isClosed()).isFalse();
                }
                return invocation.callRealMethod();
            }).when(model).run(anyMap());
            var first = executor.submit(() -> model.predict(rows(11, 12), Set.of(Feature.feature)));
            try {
                assertThat(running.await(5, TimeUnit.SECONDS)).isTrue();
                var second = executor.submit(() -> {
                    secondStarted.countDown();
                    return model.predict(rows(99), Set.of(Feature.feature));
                });
                assertThat(secondStarted.await(5, TimeUnit.SECONDS)).isTrue();
                assertThat(second.get(5, TimeUnit.SECONDS).get("score").toDoubleArray()).containsExactly(99);
                release.countDown();
                assertThat(first.get(5, TimeUnit.SECONDS).get("score").toDoubleArray()).containsExactly(11, 12);
                assertThat(second.get(5, TimeUnit.SECONDS).get("score").toDoubleArray()).containsExactly(99);
            } finally {
                release.countDown();
            }
        }
    }

    @Test
    void directInputsUseExclusiveNativeBuffersAndMatchHeapPredictions() throws Exception {
        CountDownLatch firstRunning = new CountDownLatch(1);
        CountDownLatch releaseFirst = new CountDownLatch(1);
        AtomicReference<OnnxTensor> firstInput = new AtomicReference<>();
        AtomicReference<OnnxTensor> secondInput = new AtomicReference<>();
        try (HotvectOnnxModel heap = fixture.model(3);
             HotvectOnnxModel direct = spy(HotvectOnnxModel.fromParameters(fixture.parameters(), OrtEnvironment.getEnvironment(),
                     configured(fixture.spec, 3, 1, 8, 1, OrtSession.SessionOptions.ExecutionMode.SEQUENTIAL, DIRECT, 2)));
             var executor = Executors.newFixedThreadPool(2)) {
            AtomicInteger calls = new AtomicInteger();
            doAnswer(invocation -> {
                OnnxTensor input = ((Map<String, OnnxTensor>) invocation.getArgument(0)).get("feature");
                int call = calls.incrementAndGet();
                if (call == 1) {
                    firstInput.set(input);
                    firstRunning.countDown();
                    assertThat(releaseFirst.await(5, TimeUnit.SECONDS)).isTrue();
                } else if (call == 2) {
                    secondInput.set(input);
                    assertThat(firstInput.get().isClosed()).isFalse();
                }
                return invocation.callRealMethod();
            }).when(direct).run(anyMap());

            var first = executor.submit(() -> direct.predict(rows(1, 2, 3), Set.of(Feature.feature)));
            assertThat(firstRunning.await(5, TimeUnit.SECONDS)).isTrue();
            var second = executor.submit(() -> direct.predict(rows(-4), Set.of(Feature.feature)));
            assertThat(second.get(5, TimeUnit.SECONDS).get("score").toDoubleArray()).containsExactly(-4);
            releaseFirst.countDown();
            assertThat(first.get(5, TimeUnit.SECONDS).get("score").toDoubleArray()).containsExactly(1, 2, 3);

            assertThat(firstInput.get().getBufferRef().orElseThrow().isDirect()).isTrue();
            assertThat(secondInput.get().getBufferRef().orElseThrow().isDirect()).isTrue();
            assertThat(firstInput.get().getBufferRef().orElseThrow())
                    .isNotSameAs(secondInput.get().getBufferRef().orElseThrow());
            assertThat(direct.predict(rows(7, 8), Set.of(Feature.feature)).get("score").toDoubleArray())
                    .containsExactly(7, 8);
            assertThat(heap.predict(rows(7, 8), Set.of(Feature.feature)).get("score").toDoubleArray())
                    .containsExactly(7, 8);
        } finally {
            releaseFirst.countDown();
        }
    }

    @Test
    void directInputPoolFallsBackWithoutQueueingAndCanReuseReleasedBundle() {
        HotvectOnnxModelSpec directSpec = configured(
                fixture.spec, 2, 1, 8, 1, OrtSession.SessionOptions.ExecutionMode.SEQUENTIAL, DIRECT, 1);
        try (OnnxDirectInputPool pool = new OnnxDirectInputPool(directSpec)) {
            OnnxDirectInputPool.Lease first = pool.tryAcquire();
            assertThat(first).isNotNull();
            assertThat(pool.tryAcquire()).isNull();
            first.close();
            OnnxDirectInputPool.Lease reused = pool.tryAcquire();
            assertThat(reused).isNotNull();
            reused.close();
        }
    }

    @Test
    void directInputLeaseIsReturnedAfterRunFailure() throws Exception {
        try (HotvectOnnxModel model = spy(HotvectOnnxModel.fromParameters(fixture.parameters(), OrtEnvironment.getEnvironment(),
                configured(fixture.spec, 2, 1, 8, 1, OrtSession.SessionOptions.ExecutionMode.SEQUENTIAL, DIRECT, 1)))) {
            AtomicInteger calls = new AtomicInteger();
            AtomicReference<OnnxTensor> recoveredInput = new AtomicReference<>();
            doAnswer(invocation -> {
                if (calls.getAndIncrement() == 0) {
                    throw new IllegalStateException("injected direct run failure");
                }
                recoveredInput.set(((Map<String, OnnxTensor>) invocation.getArgument(0)).get("feature"));
                return invocation.callRealMethod();
            }).when(model).run(anyMap());

            assertThatThrownBy(() -> model.predict(rows(1), Set.of(Feature.feature)))
                    .hasMessageContaining("injected direct run failure");
            assertThat(model.predict(rows(2), Set.of(Feature.feature)).get("score").toDoubleArray()).containsExactly(2);
            assertThat(recoveredInput.get().getBufferRef().orElseThrow().isDirect()).isTrue();
        }
    }

    @Test
    void hostWaitsForInferenceAndTensorCleanupBeforeClosingModel() throws Exception {
        CountDownLatch running = new CountDownLatch(1);
        CountDownLatch release = new CountDownLatch(1);
        try (HotvectOnnxModel model = spy(fixture.model(2));
             var executor = Executors.newFixedThreadPool(2)) {
            AtomicReference<OnnxTensor> input = new AtomicReference<>();
            doAnswer(invocation -> {
                Map<String, OnnxTensor> inputs = invocation.getArgument(0);
                input.set(inputs.get("feature"));
                running.countDown();
                assertThat(release.await(5, TimeUnit.SECONDS)).isTrue();
                return invocation.callRealMethod();
            }).when(model).run(anyMap());
            var prediction = executor.submit(() -> model.predict(rows(1), Set.of(Feature.feature)));
            try {
                assertThat(running.await(5, TimeUnit.SECONDS)).isTrue();
                assertThat(model.isClosed()).isFalse();
                assertThat(input.get().isClosed()).isFalse();
                release.countDown();
                assertThat(prediction.get(5, TimeUnit.SECONDS).get("score").toDoubleArray()).containsExactly(1);
                assertThat(input.get().isClosed()).isTrue();
                model.close();
                assertThat(model.isClosed()).isTrue();
            } finally {
                release.countDown();
            }
        }
    }

    @Test
    void hostConsumesCallerOwnedResultAndTensorsBeforeClosingModel() throws Exception {
        OrtEnvironment environment = mock(OrtEnvironment.class);
        OrtSession session = mock(OrtSession.class);
        OrtSession.Result result = mock(OrtSession.Result.class);
        OnnxTensorLike callerTensor = mock(OnnxTensorLike.class);
        when(environment.createSession(anyString(), any(OrtSession.SessionOptions.class))).thenReturn(session);
        CountDownLatch running = new CountDownLatch(1);
        CountDownLatch release = new CountDownLatch(1);
        when(session.run(anyMap())).thenAnswer(invocation -> {
            running.countDown();
            assertThat(release.await(5, TimeUnit.SECONDS)).isTrue();
            return result;
        });
        try (HotvectOnnxModel model = HotvectOnnxModel.fromParameters(fixture.parameters(), environment, configured(fixture.spec, 2, 1));
             var executor = Executors.newFixedThreadPool(2)) {
            var prediction = executor.submit(() -> model.predict(Map.of("feature", callerTensor)));
            try {
                assertThat(running.await(5, TimeUnit.SECONDS)).isTrue();
                verify(session, never()).close();
                release.countDown();
                assertThat(prediction.get(5, TimeUnit.SECONDS)).isSameAs(result);
                verify(result, never()).close();
                verify(callerTensor, never()).close();
                result.close();
                callerTensor.close();
                model.close();
                verify(session).close();
            } finally {
                release.countDown();
            }
        }
    }

    @Test
    void validatesSettingsAndKeepsDefaultFactoryCompatible() throws Exception {
        OrtEnvironment environment = OrtEnvironment.getEnvironment();
        assertThatThrownBy(() -> configured(fixture.spec, 0, 1))
                .hasMessageContaining("inference_batch_size");
        assertThatThrownBy(() -> configured(fixture.spec, 1, 0))
                .hasMessageContaining("thread_count");
        try (HotvectOnnxModel model = HotvectOnnxModel.fromParameters(fixture.parameters(), environment, fixture.spec)) {
            assertThat(model.predict(rows(4), Set.of(Feature.feature)).get("score").toDoubleArray()).containsExactly(4);
            assertThatThrownBy(() -> model.predict(java.util.Collections.nCopies(61, row(1)), Set.of(Feature.feature)))
                    .hasMessageContaining("maxBatchSize 60");
        }
    }

    @Test
    void closesExactlyOnceEvenWhenSessionCloseFails() throws Exception {
        OrtEnvironment environment = mock(OrtEnvironment.class);
        OrtSession session = mock(OrtSession.class);
        when(environment.createSession(anyString(), any(OrtSession.SessionOptions.class))).thenReturn(session);
        doThrow(new OrtException("injected close failure")).when(session).close();
        HotvectOnnxModel model = HotvectOnnxModel.fromParameters(fixture.parameters(), environment, configured(fixture.spec, 1, 1));
        assertThatThrownBy(model::close).hasMessageContaining("Failed to close ONNX model");
        assertThat(model.isClosed()).isTrue();
        model.close();
        verify(session).close();
    }

    private static List<TransformedAction<String>> rows(float... values) {
        List<TransformedAction<String>> rows = new ArrayList<>();
        for (float value : values) {
            rows.add(row(value));
        }
        return rows;
    }

    private static TransformedAction<String> row(Object value) {
        @SuppressWarnings("unchecked")
        NamespacedRecord<Namespace, Object> features = mock(NamespacedRecord.class);
        when(features.get(Feature.feature)).thenReturn(value);
        when(features.get(Feature.second)).thenReturn(value);
        return TransformedAction.of("action", "action", features);
    }

    private static HotvectOnnxModelSpec spec(String inputs, String outputType) throws Exception {
        return HotvectOnnxModelSpec.fromAlgorithmParameters(Optional.of(new ObjectMapper().readTree(
                "{\"inputs\":{" + inputs + "},\"outputs\":{\"score\":{\"dtype\":\"" + outputType + "\",\"shape\":[]}}}")));
    }

    private static HotvectOnnxModelSpec configured(HotvectOnnxModelSpec spec, int batchSize, int threadCount) {
        return spec.withInferenceSettings(new com.hotvect.onlineutils.nativelibraries.onnx.OnnxInferenceSettings(batchSize, threadCount));
    }

    private static HotvectOnnxModelSpec configured(
            HotvectOnnxModelSpec spec, int batchSize, int threadCount, int intraOpThreads, int interOpThreads,
            OrtSession.SessionOptions.ExecutionMode executionMode
    ) {
        return spec.withInferenceSettings(new com.hotvect.onlineutils.nativelibraries.onnx.OnnxInferenceSettings(
                batchSize, threadCount, true, intraOpThreads, interOpThreads, executionMode));
    }

    private static HotvectOnnxModelSpec configured(
            HotvectOnnxModelSpec spec, int batchSize, int threadCount, int intraOpThreads, int interOpThreads,
            OrtSession.SessionOptions.ExecutionMode executionMode,
            com.hotvect.onlineutils.nativelibraries.onnx.OnnxInferenceSettings.InputTensorStorage inputStorage,
            int directInputBufferCount
    ) {
        return spec.withInferenceSettings(new com.hotvect.onlineutils.nativelibraries.onnx.OnnxInferenceSettings(
                batchSize, threadCount, true, intraOpThreads, interOpThreads, executionMode,
                inputStorage, directInputBufferCount));
    }

    private enum Feature implements Namespace {
        feature, second
    }

    private static final class OnnxModelFixture {
        private final byte[] modelBytes;
        private final HotvectOnnxModelSpec spec = spec("\"feature\":{\"dtype\":\"float32\",\"shape\":[]}", "float32");

        private OnnxModelFixture(Path modelPath) throws Exception {
            modelBytes = Files.readAllBytes(modelPath);
        }

        private Map<String, InputStream> parameters() {
            return Map.of(
                    "model.onnx", new ByteArrayInputStream(modelBytes),
                    "model.onnx.data", new ByteArrayInputStream(new byte[0])
            );
        }

        private HotvectOnnxModel model(int maxBatchSize) {
            return HotvectOnnxModel.fromParameters(
                    parameters(), OrtEnvironment.getEnvironment(), configured(spec, maxBatchSize, 1));
        }
    }
}
