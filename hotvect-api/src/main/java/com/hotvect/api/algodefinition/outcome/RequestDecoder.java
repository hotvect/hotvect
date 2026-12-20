package com.hotvect.api.algodefinition.outcome;

import com.hotvect.api.data.OfflineRequest;
import java.util.List;

/** Jackson-free decoder converting one serialized offline record into one or more {@link OfflineRequest}s. */
@FunctionalInterface
public interface RequestDecoder<REQ extends OfflineRequest> {
    List<REQ> decode(String serializedRecord);
}
