package com.hotvect.api.algodefinition.outcome;

import com.hotvect.api.data.OfflineRequest;
import java.util.List;
import java.util.Objects;

/**
 * One request and the distinct returned action IDs requiring generated outcomes in this run.
 *
 * <p>Hotvect supplies {@code actionIds} in a deterministic order independent of prediction rank.
 */
public record OutcomeGenerationItem<REQ extends OfflineRequest>(REQ request, List<String> actionIds) {
    public OutcomeGenerationItem {
        Objects.requireNonNull(request, "request must not be null");
        Objects.requireNonNull(actionIds, "actionIds must not be null");
        if (actionIds.isEmpty()) {
            throw new IllegalArgumentException("actionIds must not be empty");
        }
        actionIds = List.copyOf(actionIds);
    }

    public String exampleId() {
        return request.exampleId();
    }
}
