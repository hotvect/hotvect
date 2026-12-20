package com.hotvect.api.algodefinition.input;

import java.nio.file.Path;
import java.util.Objects;

/** One static source, read as a whole. */
public record Unpartitioned(SourceLocation location) implements SourceData {
    public Unpartitioned {
        Objects.requireNonNull(location, "location");
    }

    public Unpartitioned(Path root) {
        this(new SourceLocation.File(root));
    }
}
