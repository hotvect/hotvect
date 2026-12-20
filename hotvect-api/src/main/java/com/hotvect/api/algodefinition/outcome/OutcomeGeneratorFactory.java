package com.hotvect.api.algodefinition.outcome;

import com.hotvect.api.data.OfflineRequest;
import java.util.Map;
import java.util.Optional;

/**
 * Factory named by {@code outcome_generator_factory_classname}.
 *
 * <p>Implementations must provide a public no-argument constructor. {@link #schema()} is called
 * without constructing a full {@link OutcomeGenerator} when applying rewards to saved outcomes.
 */
public interface OutcomeGeneratorFactory<REQ extends OfflineRequest, OUTCOME> {
    /** Returns the single field mapping used across TFRecord, Parquet, and Delta storage and read paths. */
    OutcomeSchema<OUTCOME> schema();

    /** Creates one {@link OutcomeGenerator} instance for the run. */
    OutcomeGenerator<REQ, OUTCOME> create(OutcomeGeneratorContext context);

    /**
     * Optionally supplies a Jackson-free request decoder. When empty, Hotvect falls back to
     * {@code decoder_factory_classname} and extracts {@code example.request()}.
     */
    default Optional<RequestDecoder<REQ>> requestDecoder(Map<String, Object> decoderParameters) {
        return Optional.empty();
    }
}
