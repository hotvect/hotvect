package com.hotvect.offlineutils.commandline;

import org.junit.jupiter.api.Assertions;
import org.junit.jupiter.api.Test;
import picocli.CommandLine;

import java.io.File;
import java.util.List;

class OfflineAlgorithmSourceTest {

    @Test
    void predictionRequiresAnAlgorithmSource() {
        CommandLine cli = new CommandLine(new Main.PredictCommand());
        Assertions.assertThrows(CommandLine.ParameterException.class, () -> cli.parseArgs(
                "--source", "input.jsonl", "--dest", "out", "--metadata-path", "meta"));
    }

    @Test
    void predictionRejectsBothComposedSources() {
        Main.PredictCommand command = new Main.PredictCommand();
        CommandLine cli = new CommandLine(command);
        cli.parseArgs("--composition", "composition.json", "--ems-slot", "root-slot",
                "--ems-state", "state.json", "--assignment-key-json-pointer", "/customer",
                "--source", "input.jsonl", "--dest", "out", "--metadata-path", "meta");
        Assertions.assertThrows(CommandLine.ParameterException.class, () -> Main.selectedComposedAlgorithmSource(
                cli.getCommandSpec(), command.algorithmSource, command.domainModelJars.jars));
    }

    @Test
    void predictionCanBindCurrentRootToEitherComposedSource() {
        for (List<String> selection : List.of(
                List.of("--composition", "composition.json"),
                List.of("--ems-slot", "root-slot", "--ems-state", "state.json",
                        "--assignment-key-json-pointer", "/customer"))) {
            Main.PredictCommand command = new Main.PredictCommand();
            CommandLine cli = new CommandLine(command);
            var args = new java.util.ArrayList<>(selection);
            args.addAll(List.of("--algorithm-jar", "trained.jar", "--algorithm-definition", "effective.json",
                    "--parameters", "fresh.zip", "--source", "input.jsonl", "--dest", "out",
                    "--metadata-path", "meta", "--domain-model-jar", "domain.jar"));
            cli.parseArgs(args.toArray(String[]::new));
            OfflineAlgorithmSource selected = Main.selectedComposedAlgorithmSource(
                    cli.getCommandSpec(), command.algorithmSource, command.domainModelJars.jars);
            OfflineAlgorithmSource.Direct root = switch (selected) {
                case OfflineAlgorithmSource.Fixed fixed -> fixed.root();
                case OfflineAlgorithmSource.Ems ems -> ems.root();
                default -> throw new AssertionError("Expected composed selection");
            };
            Assertions.assertEquals(new File("fresh.zip"), root.parameters());
            Assertions.assertEquals("effective.json", root.algorithmDefinition());
            Assertions.assertEquals(List.of(new File("domain.jar")), root.domainModelJars());
        }
    }

    @Test
    void directSourceExpandsTildePaths() {
        OfflineAlgorithmSource.Direct source = new OfflineAlgorithmSource.Direct(
                tildePath("algorithm.jar"),
                "algorithm",
                List.of(tildePath("domain-model.jar")),
                List.of(tildePath("additional.jar")),
                tildePath("parameters.zip"));

        Assertions.assertEquals(homePath("algorithm.jar"), source.algorithmJar());
        Assertions.assertEquals(List.of(homePath("domain-model.jar")), source.domainModelJars());
        Assertions.assertEquals(List.of(homePath("additional.jar")), source.additionalJars());
        Assertions.assertEquals(homePath("parameters.zip"), source.parameters());
    }

    @Test
    void fixedSourceExpandsTildePaths() {
        OfflineAlgorithmSource.Fixed source = new OfflineAlgorithmSource.Fixed(
                tildePath("composition.json"),
                List.of(tildePath("domain-model.jar")), null);

        Assertions.assertEquals(homePath("composition.json"), source.composition());
        Assertions.assertEquals(List.of(homePath("domain-model.jar")), source.domainModelJars());
    }

    @Test
    void emsSourceExpandsTildePaths() {
        OfflineAlgorithmSource.Ems source = new OfflineAlgorithmSource.Ems(
                "root-slot",
                tildePath("ems-state.json"), null,
                "/user/id", null,
                "",
                List.of(tildePath("domain-model.jar")), null);

        Assertions.assertEquals(homePath("ems-state.json"), source.state());
        Assertions.assertEquals(List.of(homePath("domain-model.jar")), source.domainModelJars());
    }

    @Test
    void historyCanBindAnExplicitCandidateRoot() {
        var root = new OfflineAlgorithmSource.Direct(new File("root.jar"), "root", List.of(), List.of(), null);
        var source = new OfflineAlgorithmSource.Ems(
                "root-slot", null, new File("history.json"), null, "/time", "", List.of(), root);
        Assertions.assertEquals(root, source.root());
    }

    private static File tildePath(String name) {
        return new File("~" + File.separator + name);
    }

    private static File homePath(String name) {
        return new File(System.getProperty("user.home"), name);
    }
}
