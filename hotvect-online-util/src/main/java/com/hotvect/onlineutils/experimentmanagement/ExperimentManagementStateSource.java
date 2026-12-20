package com.hotvect.onlineutils.experimentmanagement;

import com.hotvect.onlineutils.experimentmanagement.models.Slot;
import com.hotvect.onlineutils.experimentmanagement.models.ParameterRevision;
import java.time.Instant;
import java.util.List;
import com.hotvect.api.algodefinition.AlgorithmId;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmWithRevisions;

/** Supplies the active state used to assign one EMS slot. */
public interface ExperimentManagementStateSource extends AutoCloseable {
    Slot getDefaultVariantAndActiveExperiments(String slotName) throws Exception;

    /** Supplies the active state for one slot in an optional EMS project; null project uses the legacy unprefixed path. */
    default Slot getDefaultVariantAndActiveExperiments(String project, String slotName) throws Exception {
        return project == null
                ? getDefaultVariantAndActiveExperiments(slotName)
                : getDefaultVariantAndActiveExperiments(project + "/" + slotName);
    }

    /** Resolves one published selection and its available reconstruction revisions, independently of slots. */
    AlgorithmWithRevisions getAlgorithm(AlgorithmId algorithmId) throws Exception;

    /** Exact published revision; incremental state sources must implement the catalogue reads. */
    default ParameterRevision getParameterRevision(String parameterId) throws Exception {
        throw new UnsupportedOperationException("This state source does not provide a parameter catalogue");
    }

    /** Latest complete snapshot at or before through, ordered by cutoff then bytewise parameter ID; null if absent. */
    default ParameterRevision getLatestSnapshot(AlgorithmId id, Instant through) throws Exception {
        throw new UnsupportedOperationException("This state source does not provide a parameter catalogue");
    }

    /** All registered revisions in (from, through], including alternate productions. */
    default List<ParameterRevision> getParameterRevisions(AlgorithmId id, Instant from, Instant through) throws Exception {
        throw new UnsupportedOperationException("This state source does not provide a parameter catalogue");
    }

    @Override
    void close() throws Exception;
}
