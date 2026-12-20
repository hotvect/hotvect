package com.hotvect.offlineutils.commandline;

import org.junit.jupiter.api.Assertions;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.Arguments;
import org.junit.jupiter.params.provider.MethodSource;
import picocli.CommandLine;
import picocli.CommandLine.ParameterException;

import java.io.File;
import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;
import java.util.stream.Stream;

class OptionsTest {

    @Test
    void testCommaSeparatedSource() {
        Main.SourceFilesOption options = new Main.SourceFilesOption();
        CommandLine cmd = new CommandLine(options);

        cmd.parseArgs("--source", "file1.txt,file2.txt,dir1");
        Map<String, List<File>> sourceFiles = options.sourceFiles.files;

        Assertions.assertEquals(1, sourceFiles.size());
        Assertions.assertTrue(sourceFiles.containsKey("default"));
        Assertions.assertEquals(3, sourceFiles.get("default").size());
        Assertions.assertEquals("file1.txt", sourceFiles.get("default").get(0).getName());
        Assertions.assertEquals("file2.txt", sourceFiles.get("default").get(1).getName());
        Assertions.assertEquals("dir1", sourceFiles.get("default").get(2).getName());
    }

    @Test
    void testJsonObjectSource() {
        Main.SourceFilesOption options = new Main.SourceFilesOption();
        CommandLine cmd = new CommandLine(options);

        cmd.parseArgs("--source", "{\"json\":[\"file1.json\",\"file2.json\"],\"csv\":[\"data1.csv\",\"data2.csv\"]}");
        Map<String, List<File>> sourceFiles = options.sourceFiles.files;

        Assertions.assertEquals(2, sourceFiles.size());
        Assertions.assertTrue(sourceFiles.containsKey("json"));
        Assertions.assertTrue(sourceFiles.containsKey("csv"));
        Assertions.assertEquals(2, sourceFiles.get("json").size());
        Assertions.assertEquals(2, sourceFiles.get("csv").size());
        Assertions.assertEquals("file1.json", sourceFiles.get("json").get(0).getName());
        Assertions.assertEquals("file2.json", sourceFiles.get("json").get(1).getName());
        Assertions.assertEquals("data1.csv", sourceFiles.get("csv").get(0).getName());
        Assertions.assertEquals("data2.csv", sourceFiles.get("csv").get(1).getName());
    }

    @Test
    void testInvalidJsonFormat() {
        Main.SourceFilesOption options = new Main.SourceFilesOption();
        CommandLine cmd = new CommandLine(options);

        Assertions.assertThrows(ParameterException.class, () ->
                cmd.parseArgs("--source", "{\"invalid_json")
        );
    }

    @Test
    void testJsonArraySource() {
        Main.SourceFilesOption options = new Main.SourceFilesOption();
        CommandLine cmd = new CommandLine(options);

        cmd.parseArgs("--source", "[\"file1.txt\",\"file2.txt\"]");
        Map<String, List<File>> sourceFiles = options.sourceFiles.files;

        Assertions.assertEquals(1, sourceFiles.size());
        Assertions.assertTrue(sourceFiles.containsKey("default"));
        Assertions.assertEquals(2, sourceFiles.get("default").size());
        Assertions.assertEquals("file1.txt", sourceFiles.get("default").get(0).getName());
        Assertions.assertEquals("file2.txt", sourceFiles.get("default").get(1).getName());
    }

    @Test
    void testMultipleSourceOptionsThrowsException() {
        Main.SourceFilesOption options = new Main.SourceFilesOption();
        CommandLine cmd = new CommandLine(options);

        Assertions.assertThrows(ParameterException.class, () ->
                cmd.parseArgs("--source", "file1.txt", "--source", "file2.txt")
        );
    }

    @Test
    void testSingleKeyJsonSource() {
        Main.SourceFilesOption options = new Main.SourceFilesOption();
        CommandLine cmd = new CommandLine(options);

        cmd.parseArgs("--source", "{\"training\":[\"file1.txt\",\"file2.txt\",\"dir1\"]}");
        Map<String, List<File>> sourceFiles = options.sourceFiles.files;

        Assertions.assertEquals(1, sourceFiles.size());
        Assertions.assertTrue(sourceFiles.containsKey("training"));
        Assertions.assertEquals(3, sourceFiles.get("training").size());
        Assertions.assertEquals("file1.txt", sourceFiles.get("training").get(0).getName());
        Assertions.assertEquals("file2.txt", sourceFiles.get("training").get(1).getName());
        Assertions.assertEquals("dir1", sourceFiles.get("training").get(2).getName());
    }

    @Test
    void testWriterNumShardsDefaultValue() {
        Main.EncodeCommand encode = new Main.EncodeCommand();
        CommandLine cmd = new CommandLine(encode);
        cmd.parseArgs(
                "--algorithm-jar", "algo.jar",
                "--algorithm-definition", "algo",
                "--parameters", "params.zip",
                "--source", "file1.txt",
                "--dest", "encoded"
        );

        Assertions.assertEquals(-1, encode.ordering.writerNumShards);
    }

    @Test
    void testEncodeDoesNotRequireParameters() {
        Main.EncodeCommand encode = new Main.EncodeCommand();
        CommandLine cmd = new CommandLine(encode);

        cmd.parseArgs(
                "--algorithm-jar", "algo.jar",
                "--algorithm-definition", "algo",
                "--source", "file1.txt",
                "--dest", "encoded"
        );

        Assertions.assertNull(encode.algorithmSource.direct.parameters);
    }

    @Test
    void encodeAcceptsSourceDestMappingsWithoutSourceOrDest() {
        Main.EncodeInputOptions input = new Main.EncodeInputOptions();
        input.sourceDestMappingsFile = new File("mappings.json");
        CommandLine commandLine = new CommandLine(new Main.EncodeCommand());

        Assertions.assertDoesNotThrow(
                () -> Main.validateEncodeInputOptions(commandLine.getCommandSpec(), input)
        );
    }

    @Test
    void encodeRejectsSourceDestMappingsCombinedWithSourceOrDest() {
        Main.EncodeInputOptions input = new Main.EncodeInputOptions();
        input.sourceDestMappingsFile = new File("mappings.json");
        input.sourceFiles = new Main.SourceFilesOption.SourceFilesSpec(Map.of("default", List.of(new File("input"))));
        CommandLine commandLine = new CommandLine(new Main.EncodeCommand());

        ParameterException exception = Assertions.assertThrows(
                ParameterException.class,
                () -> Main.validateEncodeInputOptions(commandLine.getCommandSpec(), input)
        );

        Assertions.assertTrue(exception.getMessage().contains("cannot be combined"));
    }

    @Test
    void encodeRejectsSourceWithoutDest() {
        Main.EncodeInputOptions input = new Main.EncodeInputOptions();
        input.sourceFiles = new Main.SourceFilesOption.SourceFilesSpec(Map.of("default", List.of(new File("input"))));
        CommandLine commandLine = new CommandLine(new Main.EncodeCommand());

        ParameterException exception = Assertions.assertThrows(
                ParameterException.class,
                () -> Main.validateEncodeInputOptions(commandLine.getCommandSpec(), input)
        );

        Assertions.assertTrue(exception.getMessage().contains("either --source together with --dest"));
    }

    @Test
    void readsSourceDestMappings(@TempDir Path tempDir) throws IOException {
        Path mappingsFile = tempDir.resolve("mappings.json");
        Files.writeString(
                mappingsFile,
                """
                        [
                          {"sources": ["input/day-1"], "dest": "output/day-1"},
                          {"sources": ["input/day-2", "input/day-2-extra"], "dest": "output/day-2"}
                        ]
                        """
        );
        CommandLine commandLine = new CommandLine(new Main.EncodeCommand());

        List<SourceDestMapping> mappings = Main.readSourceDestMappings(
                commandLine.getCommandSpec(),
                mappingsFile.toFile()
        );

        Assertions.assertEquals(2, mappings.size());
        Assertions.assertEquals(List.of(new File("input/day-1")), mappings.get(0).sources());
        Assertions.assertEquals(new File("output/day-2"), mappings.get(1).dest());
    }

    static Stream<Arguments> invalidSourceDestMappings() {
        return Stream.of(
                Arguments.of("[]", "at least one mapping"),
                Arguments.of("[null]", "must be an object"),
                Arguments.of("[{\"sources\": [], \"dest\": \"output\"}]", "non-blank source"),
                Arguments.of("[{\"sources\": [\"\"], \"dest\": \"output\"}]", "non-blank source"),
                Arguments.of("[{\"sources\": [\"input\"]}]", "contain dest"),
                Arguments.of("[{\"sources\": [\"input\"], \"dest\": \" \"}]", "contain dest"),
                Arguments.of(
                        """
                                [
                                  {"sources": ["input/day-1"], "dest": "output/day-1"},
                                  {"sources": ["input/day-2"], "dest": "output/../output/day-1"}
                                ]
                                """,
                        "Duplicate destination"
                )
        );
    }

    @ParameterizedTest
    @MethodSource("invalidSourceDestMappings")
    void rejectsInvalidSourceDestMappings(String json, String expectedError, @TempDir Path tempDir) throws IOException {
        Path mappingsFile = tempDir.resolve("mappings.json");
        Files.writeString(mappingsFile, json);
        CommandLine commandLine = new CommandLine(new Main.EncodeCommand());

        ParameterException exception = Assertions.assertThrows(
                ParameterException.class,
                () -> Main.readSourceDestMappings(commandLine.getCommandSpec(), mappingsFile.toFile())
        );

        Assertions.assertTrue(exception.getMessage().contains(expectedError));
    }

    @Test
    void testPredictDoesNotRequireParameters() {
        Main.PredictCommand predict = new Main.PredictCommand();
        CommandLine cmd = new CommandLine(predict);

        cmd.parseArgs(
                "--algorithm-jar", "algo.jar",
                "--algorithm-definition", "algo",
                "--source", "file1.txt",
                "--dest", "prediction"
        );

        Assertions.assertNull(predict.algorithmSource.direct.parameters);
    }

    @Test
    void performanceTestAcceptsFixedCompositionWithoutParameters() {
        Main.PerformanceTestCommand performanceTest = new Main.PerformanceTestCommand();
        CommandLine cmd = new CommandLine(performanceTest);

        cmd.parseArgs(
                "--composition", "composition.json",
                "--source", "requests.jsonl"
        );

        Assertions.assertEquals(
                new File("composition.json"),
                performanceTest.algorithmSource.fixed.composition);
    }

    @Test
    void testWriterNumShardsExplicitValue() {
        Main.EncodeCommand encode = new Main.EncodeCommand();
        CommandLine cmd = new CommandLine(encode);
        cmd.parseArgs(
                "--algorithm-jar", "algo.jar",
                "--algorithm-definition", "algo",
                "--parameters", "params.zip",
                "--source", "file1.txt",
                "--dest", "encoded",
                "--writer-num-shards", "8"
        );

        Assertions.assertEquals(8, encode.ordering.writerNumShards);
    }

    @Test
    void testWriterNumShardsZero() {
        Main.EncodeCommand encode = new Main.EncodeCommand();
        CommandLine cmd = new CommandLine(encode);
        cmd.parseArgs(
                "--algorithm-jar", "algo.jar",
                "--algorithm-definition", "algo",
                "--parameters", "params.zip",
                "--source", "file1.txt",
                "--dest", "encoded",
                "--writer-num-shards", "0"
        );

        Assertions.assertEquals(0, encode.ordering.writerNumShards);
    }

    @Test
    void testWriterNumShardsNegative() {
        Main.EncodeCommand encode = new Main.EncodeCommand();
        CommandLine cmd = new CommandLine(encode);
        cmd.parseArgs(
                "--algorithm-jar", "algo.jar",
                "--algorithm-definition", "algo",
                "--parameters", "params.zip",
                "--source", "file1.txt",
                "--dest", "encoded",
                "--writer-num-shards", "-1"
        );

        Assertions.assertEquals(-1, encode.ordering.writerNumShards);
    }

    @Test
    void predictAndAuditRejectOrderedWithMoreThanOneWriterShard() {
        CommandLine predictCmd = new CommandLine(new Main.PredictCommand());
        ParameterException predictException = Assertions.assertThrows(
                ParameterException.class,
                () -> Main.validateOutputOrderingOptions(predictCmd.getCommandSpec(), true, false, 2)
        );
        Assertions.assertTrue(predictException.getMessage().contains("--writer-num-shards > 1"));

        CommandLine auditCmd = new CommandLine(new Main.AuditCommand());
        ParameterException auditException = Assertions.assertThrows(
                ParameterException.class,
                () -> Main.validateOutputOrderingOptions(auditCmd.getCommandSpec(), true, false, 2)
        );
        Assertions.assertTrue(auditException.getMessage().contains("single part file"));
    }

    @Test
    void testSplitQueueLengthOptions() {
        Main.EncodeCommand encode = new Main.EncodeCommand();
        CommandLine cmd = new CommandLine(encode);
        cmd.parseArgs(
                "--algorithm-jar", "algo.jar",
                "--algorithm-definition", "algo",
                "--parameters", "params.zip",
                "--source", "file1.txt",
                "--dest", "encoded",
                "--read-queue-length", "13",
                "--write-queue-length", "17"
        );

        Assertions.assertEquals(13, encode.execution.readQueueLength);
        Assertions.assertEquals(17, encode.execution.writeQueueLength);
    }

    @Test
    void historyPredictionAcceptsTimeAndAssignmentPointersAndRejectsMixedSources() {
        Main.PredictCommand predict = new Main.PredictCommand();
        CommandLine cmd = new CommandLine(predict);
        cmd.parseArgs("--ems-slot", "root-slot", "--ems-history", "history.json",
                "--request-time-json-pointer", "/occurred_at", "--assignment-key-json-pointer", "/customer",
                "--debug-data-json-pointer", "/metadata/debug", "--source", "requests.jsonl", "--dest", "predictions");
        OfflineAlgorithmSource.Ems source = (OfflineAlgorithmSource.Ems) Main.selectedComposedAlgorithmSource(
                cmd.getCommandSpec(), predict.algorithmSource, List.of());
        Assertions.assertEquals("/customer", source.assignmentKeyJsonPointer());
        Assertions.assertTrue(source.replayServingSelection());
        Assertions.assertEquals("/metadata/debug", source.debugDataJsonPointer());
        Assertions.assertEquals("/occurred_at", source.requestTimeJsonPointer());
        Assertions.assertNull(source.state());
        predict.algorithmSource.ems.emsState = new java.io.File("state.json");
        Assertions.assertThrows(ParameterException.class, () -> Main.selectedComposedAlgorithmSource(
                cmd.getCommandSpec(), predict.algorithmSource, List.of()));
    }
}
