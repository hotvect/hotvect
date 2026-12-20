package com.hotvect.onlineutils.hotdeploy;

import com.hotvect.api.algorithms.ReplayableFeatureState;
import com.hotvect.api.data.OfflineRequest;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.api.algodefinition.AlgorithmRuntimeId;
import com.hotvect.api.data.Request;
import com.hotvect.onlineutils.hotdeploy.util.ParameterIds;
import java.time.Duration;
import java.time.Instant;
import java.util.Map;
import java.util.NavigableMap;

/** Prepared revisions; ownership and the declared value type are retained by the graph loader. */
final class FeatureStateHistory<V> implements ReplayableFeatureState<V> {
    private final AlgorithmId algorithmId;
    private final Map<String, V> byParameterId;
    private final NavigableMap<Instant, V> byCutoff;
    private final Duration updateInterval;
    private final Duration assumedDelay;
    private final boolean useRecordedParameters;

    FeatureStateHistory(AlgorithmId algorithmId, Map<String, V> byParameterId,
            NavigableMap<Instant, V> byCutoff, Duration updateInterval, Duration assumedDelay, boolean useRecordedParameters) {
        this.algorithmId = algorithmId;
        this.byParameterId = byParameterId;
        this.byCutoff = byCutoff;
        this.updateInterval = updateInterval;
        this.assumedDelay = assumedDelay;
        this.useRecordedParameters = useRecordedParameters;
    }

    private String recordedParameterId(AlgorithmRuntimeId runtimeId) {
        if (runtimeId == null) return null;
        if (runtimeId.algorithm().algorithmId().equals(algorithmId)) {
            return runtimeId.algorithm().parameterId();
        }
        for (AlgorithmRuntimeId dependency : runtimeId.dependencies().values()) {
            String parameterId = recordedParameterId(dependency);
            if (parameterId != null) return parameterId;
        }
        return null;
    }

    @Override
    public V forRequest(Request<?> request) {
        String parameterId = useRecordedParameters && request instanceof OfflineRequest<?> offline
                ? recordedParameterId(offline.recordedRuntimeId())
                : null;
        if (parameterId != null) {
            V selected = byParameterId.get(parameterId);
            if (selected == null) selected = byCutoff.get(ParameterIds.cutoff(parameterId));
            if (selected != null) return selected;
        }

        Instant occurredAt = request.occurredAt();
        if (occurredAt == null) {
            throw new IllegalArgumentException("Historical feature state " + algorithmId
                    + " requires occurredAt when its logged parameter ID/cutoff is unavailable");
        }
        Instant effectiveTime = occurredAt.minus(assumedDelay);
        var selected = byCutoff.floorEntry(effectiveTime);
        if (selected == null || Duration.between(selected.getKey(), effectiveTime).compareTo(updateInterval) >= 0) {
            throw new IllegalArgumentException("History has no state available for " + algorithmId
                    + " at request time " + occurredAt);
        }
        return selected.getValue();
    }
}
