package com.hotvect.onlineutils.hotdeploy;

/** Representation of a parameter production; independent of encode/predict use. */
public enum ParameterArtifactType {
    SNAPSHOT("-snapshot.zip"),
    PATCH("-patch.zip");

    private final String suffix;

    ParameterArtifactType(String suffix) {
        this.suffix = suffix;
    }

    public String suffix() { return suffix; }

    public static ParameterArtifactType parse(String value) {
        return switch (value) {
            case "snapshot" -> SNAPSHOT;
            case "patch" -> PATCH;
            default -> throw new IllegalArgumentException("Unknown parameter artifact_type: " + value);
        };
    }
}
