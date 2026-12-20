package com.hotvect.spark;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.state.PatchGeneratorFactory;
import com.hotvect.api.algodefinition.state.SnapshotGeneratorFactory;
import com.hotvect.api.execution.InputSemantic;
import com.hotvect.offlineutils.commandline.GeneratePatchTask;
import com.hotvect.offlineutils.commandline.GenerateSnapshotTask;
import com.hotvect.offlineutils.commandline.Main.AlgorithmJarAndDefinitionOptions;
import com.hotvect.offlineutils.commandline.Main.MetadataOption;
import com.hotvect.offlineutils.commandline.StateGenerationDocument;
import com.hotvect.onlineutils.hotdeploy.StrictChildFirstClassLoader;
import com.hotvect.utils.AlgorithmDefinitionReader;
import org.apache.spark.sql.SparkSession;
import picocli.CommandLine;
import picocli.CommandLine.Mixin;
import picocli.CommandLine.Option;
import picocli.CommandLine.Parameters;

import java.io.File;
import java.io.IOException;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.ArrayList;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Locale;
import java.util.Map;
import java.util.Objects;
import java.util.Set;
import java.util.jar.JarFile;

/** Runs one algorithm-owned state generation operation in the Spark driver's JVM. */
public final class SparkStateGeneration {
    private SparkStateGeneration() { }

    public static void main(String[] args) throws Exception {
        Options options = parse(args);
        generate(SparkSession.builder().getOrCreate(), options);
    }

    /** Uses the supplied session, including its session-local views, SQL settings and catalog. */
    public static Map<String, Object> run(SparkSession session, String... args) throws Exception {
        return generate(Objects.requireNonNull(session, "session"), parse(args));
    }

    private static final class Options {
        @Parameters(index = "0", arity = "1", paramLabel = "generate-snapshot|generate-patch")
        String operation;

        @Mixin AlgorithmJarAndDefinitionOptions algorithm = new AlgorithmJarAndDefinitionOptions();
        @Mixin MetadataOption metadata = new MetadataOption();
        @Option(names = "--request", required = true) File request;
    }

    private static Options parse(String[] args) {
        Options options = new Options();
        new CommandLine(options).parseArgs(args);
        // A Databricks job parameter is a string, including when its optional list is empty.
        if (options.algorithm.additionalJarFiles.equals(List.of(new File("")))) {
            options.algorithm.additionalJarFiles = List.of();
        }
        if (!Set.of("generate-snapshot", "generate-patch").contains(options.operation)) {
            throw new IllegalArgumentException("Expected generate-snapshot or generate-patch, got " + options.operation);
        }
        return options;
    }

    private static Map<String, Object> generate(SparkSession session, Options options) throws Exception {
        AlgorithmDefinition definition = definition(options.algorithm);
        boolean snapshot = options.operation.equals("generate-snapshot");
        String field = snapshot ? "snapshot_generator_factory_classname" : "patch_generator_factory_classname";
        String factoryName = snapshot ? definition.generateStateFactoryName()
                : definition.rawAlgorithmDefinition().path(field).asText();
        if (factoryName == null || factoryName.isBlank()) {
            throw new IllegalArgumentException(definition.algorithmId() + " must declare " + field);
        }

        List<File> jars = new ArrayList<>();
        jars.add(options.algorithm.algorithmJar);
        jars.addAll(options.algorithm.additionalJarFiles);
        URL[] urls = new URL[jars.size()];
        for (int i = 0; i < jars.size(); i++) {
            Path jar = jars.get(i).toPath().toRealPath();
            if (!Files.isRegularFile(jar)) {
                throw new IllegalArgumentException("Expected a JAR file: " + jar);
            }
            urls[i] = jar.toUri().toURL();
        }

        // Spark serves these driver-local JARs to executors that deserialize algorithm UDFs and closures.
        for (URL url : urls) session.addArtifact(url.toURI());

        Thread driver = Thread.currentThread();
        ClassLoader parent = driver.getContextClassLoader();
        try (var loader = new StrictChildFirstClassLoader(urls, parent, Set.of(factoryName))) {
            driver.setContextClassLoader(loader);
            try {
                Class<?> factoryType = Class.forName(factoryName, false, loader);
                Map<String, Object> generated;
                Path destination;
                if (snapshot) {
                    var request = StateGenerationDocument.read(options.request);
                    destination = request.destinationDir();
                    var factory = newFactory(factoryType, SparkSnapshotGeneratorFactory.class);
                    SnapshotGeneratorFactory bound = (def, cl) -> factory.getGenerator(def, cl, session);
                    generated = GenerateSnapshotTask.generate(bound, definition, loader, request);
                } else {
                    var request = StateGenerationDocument.readPatch(options.request);
                    destination = request.destinationDir();
                    var factory = newFactory(factoryType, SparkPatchGeneratorFactory.class);
                    PatchGeneratorFactory bound = (def, cl) -> factory.getGenerator(def, cl, session);
                    generated = GeneratePatchTask.generate(bound, definition, loader, request);
                }
                Map<String, Object> metadata = new LinkedHashMap<>();
                if (generated != null) metadata.putAll(generated);
                metadata.put("state_generator", factoryName);
                metadata.put("task_type", snapshot ? "GenerateSnapshotTask" : "GeneratePatchTask");
                metadata.put("destination_file", destination.toString());
                Path dir = options.metadata.metadataLocation.toPath();
                metadata.put("metadata_location", dir.toString());
                Files.createDirectories(dir);
                new ObjectMapper().writeValue(dir.resolve("metadata.json").toFile(), metadata);
                return metadata;
            } finally {
                driver.setContextClassLoader(parent);
            }
        }
    }

    private static <T> T newFactory(Class<?> type, Class<T> contract) throws ReflectiveOperationException {
        if (!contract.isAssignableFrom(type)) {
            throw new IllegalArgumentException(type.getName() + " must implement " + contract.getName()
                    + " to run with hotvect-spark");
        }
        return type.asSubclass(contract).getConstructor().newInstance();
    }

    private static AlgorithmDefinition definition(AlgorithmJarAndDefinitionOptions algorithm) throws IOException {
        var reader = new AlgorithmDefinitionReader(InputSemantic.OFFLINE);
        String name = algorithm.algorithmDefinition;
        if (name.toLowerCase(Locale.ROOT).endsWith(".json")) {
            return reader.parse(Files.readString(Path.of(name)));
        }
        try (var jar = new JarFile(algorithm.algorithmJar)) {
            var entry = jar.getJarEntry(name + "-algorithm-definition.json");
            if (entry == null) throw new IllegalArgumentException("Missing definition for " + name + " in " + jar.getName());
            try (var input = jar.getInputStream(entry)) {
                var definition = reader.parseCommitted(new String(input.readAllBytes(), StandardCharsets.UTF_8));
                if (!name.equals(definition.algorithmId().algorithmName())) {
                    throw new IllegalArgumentException("Expected algorithm " + name + " in " + jar.getName());
                }
                return definition;
            }
        }
    }
}
