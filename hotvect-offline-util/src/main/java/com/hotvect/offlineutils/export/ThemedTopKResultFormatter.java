package com.hotvect.offlineutils.export;

import com.fasterxml.jackson.databind.node.ObjectNode;
import com.hotvect.api.data.topk.ThemedTopKResponse;
import com.hotvect.api.data.topk.TopKExample;
import com.hotvect.api.data.topk.TopKResponse;

public class ThemedTopKResultFormatter<SHARED, ACTION, OUTCOME> extends TopKResultFormatter<SHARED, ACTION, OUTCOME> {

    @Override
    protected void addCustomFields(
            ObjectNode root,
            TopKExample<SHARED, ACTION, OUTCOME> ex,
            TopKResponse<ACTION> topKResult) {
        if (!(topKResult instanceof ThemedTopKResponse<ACTION> themedResponse)) {
            throw new IllegalArgumentException("TopK must return a ThemedTopKResponse");
        }
        root.put("action_list_id", themedResponse.getActionListId());
        root.set("action_list_metadata", objectMapper.valueToTree(themedResponse.getActionListMetadata()));
    }

}
