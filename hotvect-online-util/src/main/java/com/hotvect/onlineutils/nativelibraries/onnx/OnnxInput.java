package com.hotvect.onlineutils.nativelibraries.onnx;

import ai.onnxruntime.OnnxTensor;
import ai.onnxruntime.OrtEnvironment;

/** Mutable storage for one configured ONNX input in one batch. */
interface OnnxInput {
    void putRow(int row, Object value);

    OnnxTensor createTensor(OrtEnvironment environment);
}
