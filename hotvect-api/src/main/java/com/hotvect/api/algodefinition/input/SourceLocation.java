package com.hotvect.api.algodefinition.input;

import java.nio.file.Path;
import java.util.Objects;

/** A location resolved for the generator's runtime. A table identifier retains SQL identifier quoting. */
public sealed interface SourceLocation {
    record File(Path path) implements SourceLocation {
        public File {
            Objects.requireNonNull(path, "path");
        }
    }

    record Table(String identifier) implements SourceLocation {
        public Table {
            Objects.requireNonNull(identifier, "identifier");
        }
    }
}
