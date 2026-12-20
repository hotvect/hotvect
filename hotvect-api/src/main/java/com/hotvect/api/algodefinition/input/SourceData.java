package com.hotvect.api.algodefinition.input;

import java.nio.file.Path;

/** One named input resolved by Hotvect, with either committed time partitions or static data. */
public sealed interface SourceData permits Partitioned, Unpartitioned {
    SourceLocation location();

    /** Returns the exact mounted root for file generators. Table generators use {@link #location()}. */
    default Path root() {
        if (location() instanceof SourceLocation.File file) return file.path();
        throw new IllegalStateException("Table source has no mounted root: " + location());
    }
}
