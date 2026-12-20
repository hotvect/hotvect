package com.hotvect.onlineutils.experimentmanagement.algodownload;

import java.io.File;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Objects;

/** A staged archive owned by the downloader, or a borrowed local parameter directory. */
public final class DownloadedAlgorithmParameters implements AutoCloseable {
    private final Path file;
    private final boolean borrowed;

    /** Local execution already owns this immutable parameter-source directory. */
    static DownloadedAlgorithmParameters borrowDirectory(Path directory) {
        return new DownloadedAlgorithmParameters(directory, true);
    }

    DownloadedAlgorithmParameters(Path file) {
        this(file, false);
    }

    private DownloadedAlgorithmParameters(Path file, boolean borrowed) {
        this.file = Objects.requireNonNull(file, "file must not be null").toAbsolutePath();
        this.borrowed = borrowed;
    }

    public File file() {
        return file.toFile();
    }

    @Override
    public void close() throws IOException {
        if (!borrowed) {
            Files.deleteIfExists(file);
        }
    }
}
