package com.hotvect.onlineutils.experimentmanagement.algodownload;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertFalse;
import static org.junit.jupiter.api.Assertions.assertTrue;
import static org.junit.jupiter.api.Assertions.assertThrows;

import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.List;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;

class ParameterArtifactMirrorTest {
    @TempDir Path temp;

    @Test
    void usesTheExactLocalArchive() throws Exception {
        Path archive = temp.resolve("state.zip");
        Files.writeString(archive, "state");
        try (var mirror = new ParameterArtifactMirror(temp.resolve("mirror"))) {
            assertEquals(archive, mirror.materialize(archive.toUri().toString()));
            mirror.clearDownloads();
            assertEquals("state", Files.readString(archive));
        }
        assertEquals("state", Files.readString(archive));
    }

    @Test
    void downloadsOnlyRequestedRevisionsAndReusesTheirBytes() throws Exception {
        String snapshot = "s3://bucket/published/snapshot.zip";
        String patch = "s3://bucket/published/patch.zip";
        FakeS3 client = new FakeS3();
        try (var mirror = new ParameterArtifactMirror(temp.resolve("mirror"), client)) {
            Path cached = mirror.materialize(snapshot);
            assertEquals(cached, mirror.materialize(snapshot));
            assertEquals(List.of(snapshot), client.downloads);
            mirror.materialize(patch);
            assertEquals(List.of(snapshot, patch), client.downloads);
        }
        assertEmpty(temp.resolve("mirror"));
    }

    @Test
    void reconstructionPassesDoNotAccumulateDownloads() throws Exception {
        Path root = temp.resolve("mirror");
        try (var mirror = new ParameterArtifactMirror(root, new FakeS3())) {
            for (int revision = 0; revision < 100; revision++) {
                mirror.materialize("s3://bucket/revision-" + revision + ".zip");
                mirror.clearDownloads();
                assertEmpty(root);
            }
        }
    }

    @Test
    void cleanupDoesNotDeleteAnotherMirrorsDownloads() throws Exception {
        Path root = temp.resolve("mirror");
        String source = "s3://bucket/snapshot.zip";
        try (var first = new ParameterArtifactMirror(root, new FakeS3());
             var second = new ParameterArtifactMirror(root, new FakeS3())) {
            Path firstDownload = first.materialize(source);
            Path secondDownload = second.materialize(source);
            first.clearDownloads();
            assertFalse(Files.exists(firstDownload));
            assertEquals(source, Files.readString(secondDownload));
        }
        assertEmpty(root);
    }

    @Test
    void retriesAnInterruptedDownloadWithoutExposingAPartialArchive() throws Exception {
        String source = "s3://bucket/snapshot.zip";
        FakeS3 client = new FakeS3();
        client.failNextDownload = true;
        try (var mirror = new ParameterArtifactMirror(temp.resolve("mirror"), client)) {
            assertThrows(RuntimeException.class, () -> mirror.materialize(source));
            assertEmpty(temp.resolve("mirror"));
            Path downloaded = mirror.materialize(source);
            assertTrue(Files.isRegularFile(downloaded));
            assertEquals(source, Files.readString(downloaded));
            assertEquals(List.of(source, source), client.downloads);
        }
        assertEmpty(temp.resolve("mirror"));
    }

    private static void assertEmpty(Path directory) throws Exception {
        try (var files = Files.list(directory)) {
            assertEquals(List.of(), files.toList());
        }
    }

    private static final class FakeS3 extends S3AlgorithmDownloadClient {
        private final List<String> downloads = new ArrayList<>();
        private boolean failNextDownload;

        private FakeS3() {
            super((software.amazon.awssdk.services.s3.S3AsyncClient) java.lang.reflect.Proxy.newProxyInstance(
                    S3AlgorithmDownloadClient.class.getClassLoader(),
                    new Class<?>[] {software.amazon.awssdk.services.s3.S3AsyncClient.class},
                    (proxy, method, arguments) -> switch (method.getName()) {
                        case "close" -> null;
                        case "serviceName" -> "s3";
                        case "toString" -> "fake-s3";
                        case "hashCode" -> System.identityHashCode(proxy);
                        case "equals" -> proxy == arguments[0];
                        default -> throw new UnsupportedOperationException(method.getName());
                    }));
        }

        @Override
        List<String> listFiles(String prefix) {
            throw new AssertionError("Online loading must not list S3");
        }

        @Override
        protected void downloadFile(Path destination, String source) {
            downloads.add(source);
            try {
                Files.writeString(destination, source, java.nio.file.StandardOpenOption.CREATE_NEW);
                if (failNextDownload) {
                    failNextDownload = false;
                    throw new RuntimeException("Interrupted download");
                }
            } catch (java.io.IOException error) {
                throw new RuntimeException(error);
            }
        }
    }
}
