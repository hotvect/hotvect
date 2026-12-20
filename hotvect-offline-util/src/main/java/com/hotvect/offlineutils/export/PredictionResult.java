package com.hotvect.offlineutils.export;

import com.fasterxml.jackson.core.JsonProcessingException;
import com.fasterxml.jackson.databind.ObjectWriter;
import com.fasterxml.jackson.databind.node.ObjectNode;
import java.nio.ByteBuffer;
import java.util.Arrays;

/** A prediction row that can receive replay metadata before its single JSONL serialization. */
public record PredictionResult(ObjectNode json, ObjectWriter writer) {
    public ByteBuffer toJsonLine() {
        try {
            byte[] bytes = writer.writeValueAsBytes(json);
            byte[] line = Arrays.copyOf(bytes, bytes.length + 1);
            line[bytes.length] = '\n';
            return ByteBuffer.wrap(line);
        } catch (JsonProcessingException error) {
            throw new IllegalStateException("Could not serialize prediction", error);
        }
    }
}
