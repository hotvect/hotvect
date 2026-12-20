package com.hotvect.onlineutils.experimentmanagement.httpclient;

import com.hotvect.onlineutils.experimentmanagement.ExperimentManagementStateSource;
import com.hotvect.onlineutils.experimentmanagement.SlotNotFoundException;
import com.hotvect.onlineutils.experimentmanagement.models.Slot;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmMetadata;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmWithRevisions;
import com.hotvect.api.algodefinition.AlgorithmId;
import java.io.IOException;
import java.nio.file.Path;
import java.util.Collections;
import java.util.Map;
import java.util.List;
import java.time.Instant;
import java.util.Comparator;
import com.hotvect.onlineutils.experimentmanagement.models.ParameterRevision;
import java.util.Objects;
import java.util.Optional;
import java.util.Set;
import java.util.TreeMap;

/** Immutable active EMS state read from a local JSON document. */
public final class FileExperimentManagementStateSource implements ExperimentManagementStateSource {
    private final Map<String, Slot> slots;
    private final Map<String, AlgorithmMetadata> algorithms;
    private final EmsStateSnapshotDocument.CaptureProvenance provenance;
    private final Map<String, List<ParameterRevision>> revisions;
    private final Set<String> parameterOverrides;

    public FileExperimentManagementStateSource(Path path) throws IOException {
        this(EmsStateSnapshotDocument.read(path));
    }

    public FileExperimentManagementStateSource(EmsStateSnapshotDocument document) {
        TreeMap<String, Slot> resolved = new TreeMap<>();
        document.slots().forEach((slotName, state) -> {
            if (slotName == null || slotName.isBlank()) {
                throw new IllegalArgumentException("EMS state slot names must not be blank");
            }
            resolved.put(slotName, EmsSlotStateMapper.toSlot(state));
        });
        if (resolved.isEmpty()) {
            throw new IllegalArgumentException("EMS state must contain at least one slot");
        }
        this.slots = Collections.unmodifiableMap(resolved);
        this.algorithms = document.algorithms();
        this.revisions = document.parameterRevisions();
        this.parameterOverrides = document.parameterOverrides();
        this.provenance = document.provenance();
    }

    /** Explicit candidate dependencies use their supplied history rather than recorded parameter IDs. */
    public boolean overridesParameters(AlgorithmId id) {
        return parameterOverrides.contains(id.value());
    }

    /** Returns every slot captured in this immutable state document. */
    public Set<String> slotNames() {
        return slots.keySet();
    }

    /** Returns capture provenance when the state document was exported from live EMS. */
    public Optional<EmsStateSnapshotDocument.CaptureProvenance> provenance() {
        return Optional.ofNullable(provenance);
    }

    @Override
    public Slot getDefaultVariantAndActiveExperiments(String slotName) {
        Slot slot = slots.get(slotName);
        if (slot == null) {
            throw new SlotNotFoundException(slotName, "EMS state does not contain it");
        }
        return slot;
    }

    @Override
    public AlgorithmWithRevisions getAlgorithm(AlgorithmId id) {
        AlgorithmMetadata metadata = algorithms.get(id.value());
        if (metadata == null) {
            throw new IllegalArgumentException("EMS snapshot does not bind shared algorithm " + id);
        }
        return new AlgorithmWithRevisions(metadata, revisions.getOrDefault(id.value(), List.of()));
    }

    @Override
    public ParameterRevision getParameterRevision(String parameterId) {
        return revisions.values().stream().flatMap(List::stream)
                .filter(revision -> revision.parameterId().equals(parameterId)).findFirst()
                .orElseThrow(() -> new IllegalArgumentException("Retained EMS catalogue has no revision " + parameterId));
    }

    @Override
    public ParameterRevision getLatestSnapshot(AlgorithmId id, Instant through) {
        return revisions.getOrDefault(id.value(), List.of()).stream()
                .filter(revision -> revision.artifactType().equals("snapshot") && !revision.trainingCutoffTime().isAfter(through))
                .max(Comparator.comparing(ParameterRevision::trainingCutoffTime).thenComparing(ParameterRevision::parameterId))
                .orElse(null);
    }

    @Override
    public List<ParameterRevision> getParameterRevisions(AlgorithmId id, Instant from, Instant through) {
        return revisions.getOrDefault(id.value(), List.of()).stream()
                .filter(revision -> revision.trainingCutoffTime().isAfter(from) && !revision.trainingCutoffTime().isAfter(through))
                .toList();
    }

    @Override
    public void close() {
    }
}
