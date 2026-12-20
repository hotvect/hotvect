package com.hotvect.api.algodefinition.input;

import java.nio.file.Path;
import java.time.Instant;
import java.util.Objects;
import java.util.Optional;

/** One selected interval, with an exact mounted path only when the source is a file location. */
public record Partition(Instant start, Optional<Path> mountedPath) {
    public Partition {
        Objects.requireNonNull(start, "start");
        Objects.requireNonNull(mountedPath, "mountedPath");
    }

    public Partition(Path path, Instant start) {
        this(start, Optional.of(path));
    }

    public Partition(Instant start) {
        this(start, Optional.empty());
    }

    /** Returns the mounted directory for a file partition. */
    public Path path() {
        return mountedPath.orElseThrow(() -> new IllegalStateException("Table partition has no mounted path: " + start));
    }
}
