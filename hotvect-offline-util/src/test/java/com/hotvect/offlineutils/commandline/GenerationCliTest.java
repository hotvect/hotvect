package com.hotvect.offlineutils.commandline;

import java.io.File;
import java.nio.file.Path;
import java.util.List;
import java.util.Map;
import org.junit.jupiter.api.Test;
import org.junit.jupiter.api.io.TempDir;
import picocli.CommandLine;
import static org.junit.jupiter.api.Assertions.*;

class GenerationCliTest {
    @Test
    void legacySourcesRetainBaselineParsingAndInvocation(@TempDir Path directory) {
        for (String source : List.of("a,b", "[\"a\",\"b\"]", "{\"default\":[\"a\",\"b\"]}")) {
            var command = new Main.GenerateStateCommand();
            new CommandLine(command).parseArgs("--algorithm-jar", "algorithm.jar", "--algorithm-definition", "state",
                    "--source", source, "--dest", directory.resolve("state").toString(),
                    "--metadata-path", directory.resolve("metadata").toString());
            var files = Map.of("default", List.of(new File("a"), new File("b")));
            assertEquals(files, command.sources.sourceFiles.files);
            assertEquals(Map.of("sources", files, "destination", command.destination.destinationFile),
                    GenerateStateTask.generate(new GenerateStateTaskTest.LegacyLambdaFactory(), null,
                            getClass().getClassLoader(), command.sources.sourceFiles.files, command.destination.destinationFile));
        }
    }

    @Test
    void commandInputsCannotBeInterchanged() {
        assertThrows(CommandLine.ParameterException.class, () -> new CommandLine(new Main.GenerateStateCommand())
                .parseArgs("--algorithm-jar", "a.jar", "--algorithm-definition", "a", "--request", "request.json"));
        assertThrows(CommandLine.ParameterException.class, () -> new CommandLine(new Main.GenerateSnapshotCommand())
                .parseArgs("--algorithm-jar", "a.jar", "--algorithm-definition", "a", "--source", "a", "--dest", "b"));
    }

}
