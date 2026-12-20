package com.hotvect.onlineutils.experimentmanagement.httpclient;

import com.hotvect.onlineutils.experimentmanagement.ExperimentManagementStateSource;
import com.hotvect.onlineutils.experimentmanagement.algodownload.AlgorithmDownloadClient;
import com.hotvect.onlineutils.experimentmanagement.generated.SlotActiveInfo;
import com.hotvect.onlineutils.experimentmanagement.models.Slot;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmMetadata;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmWithRevisions;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.execution.InputSemantic;
import com.hotvect.onlineutils.serving.EmsPredictionRuntime;
import io.micrometer.core.instrument.MeterRegistry;
import java.nio.file.Path;
import java.time.Clock;
import java.time.Instant;
import java.util.Map;
import java.util.List;
import com.hotvect.onlineutils.experimentmanagement.models.ParameterRevision;
import java.util.Objects;
import java.util.TreeMap;

/** Captures the complete active EMS state reachable from one offline-prediction root slot. */
public final class EmsSnapshotExporter {
    public static final String READ_CONSISTENCY = "independently_fetched_slots_and_algorithms_non_transactional";

    private final ExperimentManagementServiceClient serviceClient;
    private final AlgorithmDownloadClient downloadClient;
    private final ClassLoader algorithmParentClassLoader;
    private final MeterRegistry meterRegistry;
    private final Clock clock;

    public EmsSnapshotExporter(
            ExperimentManagementServiceClient serviceClient,
            AlgorithmDownloadClient downloadClient,
            ClassLoader algorithmParentClassLoader,
            MeterRegistry meterRegistry) {
        this(serviceClient, downloadClient, algorithmParentClassLoader, meterRegistry, Clock.systemUTC());
    }

    EmsSnapshotExporter(
            ExperimentManagementServiceClient serviceClient,
            AlgorithmDownloadClient downloadClient,
            ClassLoader algorithmParentClassLoader,
            MeterRegistry meterRegistry,
            Clock clock) {
        this.serviceClient = Objects.requireNonNull(serviceClient, "serviceClient must not be null");
        this.downloadClient = Objects.requireNonNull(downloadClient, "downloadClient must not be null");
        this.algorithmParentClassLoader = Objects.requireNonNull(
                algorithmParentClassLoader,
                "algorithmParentClassLoader must not be null");
        this.meterRegistry = Objects.requireNonNull(meterRegistry, "meterRegistry must not be null");
        this.clock = Objects.requireNonNull(clock, "clock must not be null");
    }

    /**
     * Validates and prepares every reachable composition before atomically publishing its state document.
     *
     * <p>The runtime owns and closes the EMS client and artifact downloader. A failed fetch, artifact inspection,
     * or graph preparation therefore leaves no completed output document.</p>
     */
    public EmsStateSnapshotDocument export(String rootSlot, Path output) throws Exception {
        Instant captureStartedAt = clock.instant();
        CapturingStateSource stateSource = new CapturingStateSource(serviceClient, clock);
        try (EmsPredictionRuntime ignored = EmsPredictionRuntime.builder()
                .rootSlot(rootSlot)
                .stateSource(stateSource)
                .executionContext(ExecutionContext.realtime(InputSemantic.OFFLINE))
                .downloadClient(downloadClient)
                .algorithmParentClassLoader(algorithmParentClassLoader)
                .meterRegistry(meterRegistry)
                .build()) {
            EmsStateSnapshotDocument document = stateSource.document(
                    rootSlot,
                    captureStartedAt,
                    clock.instant());
            EmsStateSnapshotDocument.writeAtomically(output, document);
            return document;
        }
    }

    private static final class CapturingStateSource implements ExperimentManagementStateSource {
        private final ExperimentManagementServiceClient serviceClient;
        private final Clock clock;
        private final Map<String, Slot> mappedSlots = new TreeMap<>();
        private final Map<String, SlotActiveInfo> capturedSlots = new TreeMap<>();
        private final Map<String, Instant> slotCapturedAt = new TreeMap<>();
        private final Map<String, AlgorithmMetadata> algorithms = new TreeMap<>();
        private final Map<String, List<ParameterRevision>> revisions = new TreeMap<>();

        private CapturingStateSource(ExperimentManagementServiceClient serviceClient, Clock clock) {
            this.serviceClient = serviceClient;
            this.clock = clock;
        }

        @Override
        public Slot getDefaultVariantAndActiveExperiments(String slotName) throws Exception {
            if (slotName == null || slotName.isBlank()) {
                throw new IllegalArgumentException("EMS slot name must not be blank");
            }
            Slot existing = mappedSlots.get(slotName);
            if (existing != null) {
                return existing;
            }
            SlotActiveInfo document = serviceClient.getDefaultVariantAndActiveExperimentsDocument(slotName);
            Slot mapped = EmsSlotStateMapper.toSlot(document);
            capturedSlots.put(slotName, document);
            slotCapturedAt.put(slotName, clock.instant());
            mappedSlots.put(slotName, mapped);
            return mapped;
        }

        private EmsStateSnapshotDocument document(
                String requestedRootSlot,
                Instant captureStartedAt,
                Instant captureCompletedAt) {
            return new EmsStateSnapshotDocument(
                    capturedSlots,
                    algorithms,
                    revisions,
                    new EmsStateSnapshotDocument.CaptureProvenance(
                            serviceClient.baseUri().toString(),
                            requestedRootSlot,
                            captureStartedAt,
                            captureCompletedAt,
                            slotCapturedAt,
                            READ_CONSISTENCY), java.util.Set.of());
        }

        @Override
        public AlgorithmWithRevisions getAlgorithm(AlgorithmId id) throws Exception {
            AlgorithmMetadata metadata = algorithms.get(id.value());
            if (metadata == null) {
                var selection = serviceClient.getAlgorithm(id);
                metadata = selection.metadata();
                algorithms.put(id.value(), metadata);
                remember(id, selection.parameterRevisions());
            }
            return new AlgorithmWithRevisions(metadata, revisions.getOrDefault(id.value(), List.of()));
        }

        @Override
        public ParameterRevision getParameterRevision(String parameterId) throws Exception {
            var revision = serviceClient.getParameterRevision(parameterId);
            algorithms.values().stream().filter(algorithm -> parameterId.equals(algorithm.latestAlgorithmParameter()))
                    .forEach(algorithm -> remember(algorithm.algorithmId(), List.of(revision)));
            return revision;
        }

        @Override
        public ParameterRevision getLatestSnapshot(AlgorithmId id, Instant through) throws Exception {
            var snapshot = serviceClient.getLatestSnapshot(id, through);
            if (snapshot != null) remember(id, List.of(snapshot));
            return snapshot;
        }

        @Override
        public List<ParameterRevision> getParameterRevisions(AlgorithmId id, Instant from, Instant through) throws Exception {
            List<ParameterRevision> selected = serviceClient.getParameterRevisions(id, from, through);
            remember(id, selected);
            return selected;
        }

        private void remember(AlgorithmId id, List<ParameterRevision> selected) {
            var retained = new java.util.LinkedHashMap<String, ParameterRevision>();
            revisions.getOrDefault(id.value(), List.of()).forEach(revision -> retained.put(revision.parameterId(), revision));
            selected.forEach(revision -> retained.put(revision.parameterId(), revision));
            revisions.put(id.value(), List.copyOf(retained.values()));
        }

        @Override
        public void close() {
            serviceClient.close();
        }
    }
}
