package com.hotvect.onlineutils.hotdeploy;

import java.net.URI;
import java.time.Instant;
import java.util.List;

/** Source location and consumed partition labels recorded by the producer. */
public record InputProvenance(URI sourceUri, List<Instant> partitionLabels) {
    public InputProvenance {
        partitionLabels = List.copyOf(partitionLabels);
    }
}
