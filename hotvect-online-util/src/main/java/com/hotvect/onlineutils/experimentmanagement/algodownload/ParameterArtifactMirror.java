package com.hotvect.onlineutils.experimentmanagement.algodownload;

import com.hotvect.onlineutils.util.Closeables;
import java.io.IOException;
import java.net.URI;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.LinkedHashMap;
import java.util.Map;
import java.util.UUID;

/** Stages exact catalogue URIs for one state reconstruction pass; no S3 discovery. */
public final class ParameterArtifactMirror implements AutoCloseable {
    private final Path localRoot;
    private final Map<String, Path> downloads = new LinkedHashMap<>();
    private S3AlgorithmDownloadClient s3;

    public ParameterArtifactMirror(Path localRoot) {
        this.localRoot = localRoot.toAbsolutePath();
    }

    ParameterArtifactMirror(Path localRoot, S3AlgorithmDownloadClient s3) {
        this(localRoot);
        this.s3 = s3;
    }

    public Path materialize(String source) {
        URI uri = URI.create(source);
        return switch (uri.getScheme()) {
            case "file" -> Path.of(uri).toAbsolutePath();
            case "s3" -> downloads.computeIfAbsent(source, this::download);
            default -> throw new IllegalArgumentException("Unsupported parameter URI: " + source);
        };
    }

    private Path download(String source) {
        Path destination = localRoot.resolve(UUID.randomUUID() + ".zip");
        try {
            Files.createDirectories(localRoot);
            s3().downloadFile(destination, source);
            return destination;
        } catch (IOException failure) {
            throw new java.io.UncheckedIOException("Could not stage parameter artifact " + source, failure);
        } catch (RuntimeException | Error failure) {
            Closeables.closeAfterFailure(failure, () -> Files.deleteIfExists(destination));
            throw failure;
        }
    }

    /** Factories have consumed the archives; retained graphs own their constructed states. */
    public void clearDownloads() {
        Closeables.closeAll("Could not remove staged parameter artifacts", downloads.values().stream()
                .map(path -> (AutoCloseable) () -> Files.deleteIfExists(path))
                .toArray(AutoCloseable[]::new));
        downloads.clear();
    }

    private synchronized S3AlgorithmDownloadClient s3() {
        if (s3 == null) s3 = new S3AlgorithmDownloadClient();
        return s3;
    }

    @Override
    public synchronized void close() {
        Closeables.closeAll("Could not close parameter artifact mirror", this::clearDownloads, s3);
    }
}
