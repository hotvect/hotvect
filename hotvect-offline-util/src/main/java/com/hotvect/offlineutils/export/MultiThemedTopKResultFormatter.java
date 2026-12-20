package com.hotvect.offlineutils.export;

import com.fasterxml.jackson.databind.node.ObjectNode;
import com.hotvect.api.algodefinition.common.RewardFunction;
import com.hotvect.api.algorithms.MultiThemedTopK;
import com.hotvect.api.data.topk.MultiThemedTopKResponse;
import com.hotvect.api.data.topk.ThemedTopKResponse;
import com.hotvect.api.data.topk.TopKExample;
import java.util.function.Function;

import static com.hotvect.utils.AdditionalProperties.getAdditionalProperties;
import static com.hotvect.utils.AdditionalProperties.mergeAdditionalProperties;

/** Formats each ordered theme with the same decision fields as a single themed TopK result. */
public final class MultiThemedTopKResultFormatter<SHARED, ACTION, OUTCOME>
        extends ThemedTopKResultFormatter<SHARED, ACTION, OUTCOME> {

    public Function<TopKExample<SHARED, ACTION, OUTCOME>, PredictionResult> format(
            RewardFunction<OUTCOME> rewardFunction, MultiThemedTopK<SHARED, ACTION> algorithm) {
        var writer = objectMapper.writer();
        return example -> {
            MultiThemedTopKResponse<ACTION> result = algorithm.apply(example.request());
            ObjectNode root = objectMapper.createObjectNode();
            root.put("example_id", example.exampleId());
            var additionalProperties = mergeAdditionalProperties(
                    result.additionalProperties(), getAdditionalProperties(example.request().shared()));
            if (!additionalProperties.isEmpty()) {
                root.putPOJO("additional_properties", additionalProperties);
            }

            var themes = root.putArray("themes");
            for (ThemedTopKResponse<ACTION> theme : result.themes()) {
                ObjectNode formatted = createResultNode(example, theme, rewardFunction);
                formatted.remove("example_id");
                formatted.remove("additional_properties");
                if (!theme.additionalProperties().isEmpty()) {
                    formatted.putPOJO("additional_properties", theme.additionalProperties());
                }
                themes.add(formatted);
            }
            return new PredictionResult(root, writer);
        };
    }
}
