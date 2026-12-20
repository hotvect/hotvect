package com.hotvect.api.algodefinition.input;

import java.nio.file.Path;
import java.time.Duration;
import java.time.Instant;
import java.util.List;
import java.util.Objects;

/** Committed partitions of one source, ordered by start, each covering {@code partitionDuration}. */
public record Partitioned(SourceLocation location, Duration partitionDuration, List<Partition> partitions) implements SourceData {
    public Partitioned {
        Objects.requireNonNull(location, "location");
        if (partitionDuration.isNegative() || partitionDuration.isZero()) {
            throw new IllegalArgumentException("partitionDuration must be positive: " + partitionDuration);
        }
        partitions = List.copyOf(partitions);
        if (partitions.isEmpty()) {
            throw new IllegalArgumentException("partitions must not be empty for " + location);
        }
        Instant previous = null;
        for (Partition partition : partitions) {
            if (partition.mountedPath().isPresent() != (location instanceof SourceLocation.File)) {
                throw new IllegalArgumentException("File partitions require a path and table partitions take only a start: " + location);
            }
            if (previous != null && !previous.isBefore(partition.start())) {
                throw new IllegalArgumentException("partitions must have unique starts in ascending order: "
                        + partition.start());
            }
            previous = partition.start();
        }
    }

    public Partitioned(Path root, Duration partitionDuration, List<Partition> partitions) {
        this(new SourceLocation.File(root), partitionDuration, partitions);
    }

    /** The exclusive end of {@code partition}'s interval. */
    public Instant endOf(Partition partition) {
        return partition.start().plus(partitionDuration);
    }
}
