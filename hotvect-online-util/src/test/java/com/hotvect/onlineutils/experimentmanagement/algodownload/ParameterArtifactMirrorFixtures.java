package com.hotvect.onlineutils.experimentmanagement.algodownload;

import java.io.IOException;
import java.io.UncheckedIOException;
import java.lang.reflect.Proxy;
import java.net.URI;
import java.nio.file.Files;
import java.nio.file.Path;
import software.amazon.awssdk.services.s3.S3AsyncClient;

/** Exercises real staging with local archives standing in for S3 objects. */
public final class ParameterArtifactMirrorFixtures {
    private ParameterArtifactMirrorFixtures() {}

    public static ParameterArtifactMirror localS3(Path root) {
        var unusedClient = (S3AsyncClient) Proxy.newProxyInstance(S3AsyncClient.class.getClassLoader(),
                new Class<?>[] {S3AsyncClient.class}, (proxy, method, args) -> {
                    throw new AssertionError("Unexpected S3 call: " + method.getName());
                });
        return new ParameterArtifactMirror(root, new S3AlgorithmDownloadClient(unusedClient) {
            @Override
            protected void downloadFile(Path destination, String source) {
                try {
                    Files.copy(Path.of(URI.create(source).getPath()), destination);
                } catch (IOException failure) {
                    throw new UncheckedIOException(failure);
                }
            }
        });
    }
}
