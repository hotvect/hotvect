package com.hotvect.onlineutils.hotdeploy.util;

import com.hotvect.api.algodefinition.AlgorithmId;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;

import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.time.Instant;
import java.util.zip.ZipEntry;
import java.util.zip.ZipOutputStream;

import static org.junit.jupiter.api.Assertions.assertEquals;
import static org.junit.jupiter.api.Assertions.assertThrows;

class AlgorithmUtilsTest {

    @TempDir
    Path tmpDir;

    @Test
    void readAlgorithmParameterMetadata_readsAlgorithmIdFromZipWhenNotStrict() throws Exception {
        AlgorithmId expectedAlgorithmId = new AlgorithmId("my-algo", "82.2.21");
        Path zipPath = tmpDir.resolve("params.zip");

        String paramsJson =
                "{\n" +
                "  \"algorithm_name\": \"my-algo\",\n" +
                "  \"algorithm_version\": \"82.1.0\",\n" +
                "  \"parameter_id\": \"p123\",\n" +
                "  \"ran_at\": \"2000-01-24T00:00:00Z\"\n" +
                "}\n";

        try (ZipOutputStream zos = new ZipOutputStream(Files.newOutputStream(zipPath))) {
            zos.putNextEntry(new ZipEntry("my-algo/algorithm-parameters.json"));
            zos.write(paramsJson.getBytes(StandardCharsets.UTF_8));
            zos.closeEntry();
        }

        var md = AlgorithmUtils.readAlgorithmParameterMetadata(expectedAlgorithmId, zipPath.toFile(), false);
        assertEquals("my-algo", md.algorithmId().algorithmName());
        assertEquals("82.1.0", md.algorithmId().algorithmVersion());
        assertEquals("p123", md.parameterId());
    }

    @Test
    void readAlgorithmParameterMetadata_strictCheckFailsOnVersionMismatch() throws Exception {
        AlgorithmId expectedAlgorithmId = new AlgorithmId("my-algo", "82.2.21");
        Path zipPath = tmpDir.resolve("params.zip");

        String paramsJson =
                "{\n" +
                "  \"algorithm_name\": \"my-algo\",\n" +
                "  \"algorithm_version\": \"82.1.0\",\n" +
                "  \"parameter_id\": \"p123\",\n" +
                "  \"ran_at\": \"2000-01-24T00:00:00Z\"\n" +
                "}\n";

        try (ZipOutputStream zos = new ZipOutputStream(Files.newOutputStream(zipPath))) {
            zos.putNextEntry(new ZipEntry("my-algo/algorithm-parameters.json"));
            zos.write(paramsJson.getBytes(StandardCharsets.UTF_8));
            zos.closeEntry();
        }

        assertThrows(
                IllegalStateException.class,
                () -> AlgorithmUtils.readAlgorithmParameterMetadata(expectedAlgorithmId, zipPath.toFile(), true)
        );
    }

    @Test
    void readAlgorithmParameterMetadata_readsFromSourceDirectory() throws Exception {
        AlgorithmId expectedAlgorithmId = new AlgorithmId("my-algo", "82.2.21");
        Path sourceDirectory = Files.createDirectories(tmpDir.resolve("params").resolve("my-algo"));

        Files.writeString(
                sourceDirectory.resolve("algorithm-parameters.json"),
                """
                        {
                          "algorithm_name": "my-algo",
                          "algorithm_version": "82.1.0",
                          "parameter_id": "p123",
                          "ran_at": "2000-01-24T00:00:00Z"
                        }
                        """,
                StandardCharsets.UTF_8
        );

        var md = AlgorithmUtils.readAlgorithmParameterMetadata(expectedAlgorithmId, sourceDirectory.getParent().toFile(), false);
        assertEquals("my-algo", md.algorithmId().algorithmName());
        assertEquals("82.1.0", md.algorithmId().algorithmVersion());
        assertEquals("p123", md.parameterId());
    }

    @Test
    void readsV12TrainingCutoffWhenLoadingMetadata() throws Exception {
        Path namespace = Files.createDirectories(tmpDir.resolve("v12/my-algo"));
        Path metadata = namespace.resolve("algorithm-parameters.json");
        String content = """
                {"algorithm_name":"my-algo","algorithm_version":"1",
                 "parameter_id":"training_cutoff_time_20001026T003000Z-attempt",
                 "ran_at":"2000-10-26T00:35:00Z", "training_cutoff_time":"2000-10-26T02:30:00+02:00"}
                """;
        Files.writeString(metadata, content);
        var id = new AlgorithmId("my-algo", "1");
        assertEquals(java.time.Instant.parse("2000-10-26T00:30:00Z"),
                AlgorithmUtils.readAlgorithmParameterMetadata(id, namespace.getParent().toFile(), true)
                        .trainingCutoffTime().orElseThrow());
    }

    @ParameterizedTest
    @ValueSource(strings = {"2000-10-26", "2000-10-26T02:00:00+02:00"})
    @SuppressWarnings("deprecation")
    void loadsV11CutoffAndIdentityFromZipAndDirectory(String legacyTime) throws Exception {
        String parameterId = "last_train_date_2000-10-24-last_test_date_2000-10-26";
        String content = """
                {"algorithm_name":"my-algo","algorithm_version":"1","parameter_id":"%s",
                 "ran_at":"2000-10-26T06:00:00Z","last_test_time":"%s"}
                """.formatted(parameterId, legacyTime);
        Path source = Files.createDirectories(tmpDir.resolve("legacy/my-algo"));
        Files.writeString(source.resolve("algorithm-parameters.json"), content);
        Path zipPath = tmpDir.resolve("legacy.zip");
        try (var zip = new ZipOutputStream(Files.newOutputStream(zipPath))) {
            zip.putNextEntry(new ZipEntry("my-algo/algorithm-parameters.json"));
            zip.write(content.getBytes(StandardCharsets.UTF_8));
            zip.closeEntry();
        }
        for (Path parameters : java.util.List.of(zipPath, source.getParent())) {
            var metadata = AlgorithmUtils.readAlgorithmParameterMetadata(
                    new AlgorithmId("my-algo", "1"), parameters.toFile(), true);
            assertEquals(parameterId, metadata.parameterId());
            assertEquals(Instant.parse("2000-10-26T00:00:00Z"), metadata.trainingCutoffTime().orElseThrow());
            assertEquals(metadata.trainingCutoffTime(), metadata.lastTestTime());
        }
    }

    @Test
    void completeParameterLoaderRejectsPatchMetadataEvenInAnExtractedDirectory() throws Exception {
        Path namespace = Files.createDirectories(tmpDir.resolve("patch/my-algo"));
        Files.writeString(namespace.resolve("algorithm-parameters.json"), """
                {"algorithm_name":"my-algo","algorithm_version":"1","parameter_id":"patch",
                 "artifact_type":"patch", "ran_at":"2000-09-22T00:20:00Z",
                 "base_training_cutoff_time":"2000-09-22T00:00:00Z", "training_cutoff_time":"2000-09-22T00:15:00Z"}
                """);
        assertThrows(IllegalArgumentException.class, () -> AlgorithmUtils.readAlgorithmParameterMetadata(
                new AlgorithmId("my-algo", "1"), namespace.getParent().toFile(), true));
    }
}
