package com.hotvect.offlineutils.commandline;

import ch.qos.logback.classic.LoggerContext;
import ch.qos.logback.classic.encoder.PatternLayoutEncoder;
import ch.qos.logback.core.FileAppender;
import com.codahale.metrics.MetricRegistry;
import com.codahale.metrics.Slf4jReporter;
import com.fasterxml.jackson.core.type.TypeReference;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.PropertyNamingStrategies;
import com.google.common.base.Charsets;
import com.google.common.base.Throwables;
import com.google.common.io.Files;
import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.execution.InputSemantic;
import com.hotvect.onlineutils.experimentmanagement.algodownload.ArtifactUriAlgorithmDownloadClient;
import com.hotvect.onlineutils.experimentmanagement.httpclient.EmsSnapshotExporter;
import com.hotvect.onlineutils.experimentmanagement.httpclient.ExperimentManagementServiceClient;
import com.hotvect.onlineutils.experimentmanagement.httpclient.FileExperimentManagementStateSource;
import com.hotvect.onlineutils.experimentmanagement.httpclient.EmsHistoryDocument;
import com.hotvect.onlineutils.experimentmanagement.httpclient.EmsStateSnapshotDocument;
import com.hotvect.onlineutils.experimentmanagement.models.AlgorithmMetadata;
import com.hotvect.onlineutils.experimentmanagement.models.ParameterRevision;
import com.hotvect.onlineutils.hotdeploy.util.AlgorithmUtils;
import com.hotvect.onlineutils.hotdeploy.util.MalformedAlgorithmException;
import com.hotvect.onlineutils.serving.EmsPredictionRuntime;
import com.hotvect.onlineutils.serving.FixedCompositionRuntime;
import com.hotvect.onlineutils.serving.FixedFeatureExtractionRuntime;
import com.hotvect.onlineutils.serving.OfflineRoot;
import com.hotvect.onlineutils.util.Closeables;
import com.hotvect.utils.AlgorithmDefinitionReader;
import com.hotvect.utils.HyperparamUtils;
import io.micrometer.core.instrument.Clock;
import io.micrometer.core.instrument.MeterRegistry;
import io.micrometer.core.instrument.dropwizard.DropwizardConfig;
import io.micrometer.core.instrument.dropwizard.DropwizardMeterRegistry;
import io.micrometer.core.instrument.util.HierarchicalNameMapper;
import org.slf4j.Logger;
import org.slf4j.LoggerFactory;
import picocli.CommandLine;
import picocli.CommandLine.Command;
import picocli.CommandLine.ArgGroup;
import picocli.CommandLine.Mixin;
import picocli.CommandLine.Model.ArgSpec;
import picocli.CommandLine.Model.CommandSpec;
import picocli.CommandLine.Option;
import picocli.CommandLine.ParameterException;
import picocli.CommandLine.Spec;

import java.io.File;
import java.io.IOException;
import java.net.URL;
import java.net.URI;
import java.net.URLClassLoader;
import java.nio.file.Path;
import java.time.Duration;
import java.util.*;
import java.util.concurrent.Callable;
import java.util.concurrent.TimeUnit;
import java.util.stream.Collectors;

import static com.google.common.base.Preconditions.checkArgument;
import static com.google.common.base.Preconditions.checkState;

public class Main {
    private static final ObjectMapper OM;

    static {
        OM = new ObjectMapper();
        OM.setPropertyNamingStrategy(PropertyNamingStrategies.SNAKE_CASE);
    }

    private static final Logger LOGGER = LoggerFactory.getLogger(Main.class);
    private static final MetricRegistry METRIC_REGISTRY = new MetricRegistry();
    
    private static DropwizardConfig createDropwizardConfig() {
        return new DropwizardConfig() {
            @Override
            public String get(String key) {
                return null;
            }
            
            @Override
            public String prefix() {
                return "";
            }
        };
    }
    
    private static final MeterRegistry METER_REGISTRY = new DropwizardMeterRegistry(
            createDropwizardConfig(),
            METRIC_REGISTRY,
            HierarchicalNameMapper.DEFAULT,
            Clock.SYSTEM
    ) {
        @Override
        protected Double nullGaugeValue() {
            return Double.NaN;
        }
    };

    private static void configureLogFile(File logfile){
                LoggerContext loggerContext = (LoggerContext) LoggerFactory.getILoggerFactory();

                FileAppender fileAppender = new FileAppender();
                fileAppender.setContext(loggerContext);
                fileAppender.setName("logfile");
                fileAppender.setFile(logfile.getAbsolutePath());

                PatternLayoutEncoder encoder = new PatternLayoutEncoder();
                encoder.setContext(loggerContext);
                encoder.setPattern("%r %thread %level - %msg%n");
                encoder.start();

                fileAppender.setEncoder(encoder);
                fileAppender.start();

                // attach the rolling file appender to the logger of your choice
                ch.qos.logback.classic.Logger logbackLogger = loggerContext.getLogger(Logger.ROOT_LOGGER_NAME);
                logbackLogger.addAppender(fileAppender);

            }

    public static void main(String[] args) {
        int exitCode = new CommandLine(new RootCommand()).execute(args);
        System.exit(exitCode);
    }

    static void validateOutputOrderingOptions(CommandSpec spec, boolean ordered, boolean unordered, int writerNumShards) {
        if (ordered && unordered) {
            throw new ParameterException(spec.commandLine(), "At most one of --ordered and --unordered may be specified.");
        }
        if (ordered && writerNumShards > 1) {
            throw new ParameterException(
                    spec.commandLine(),
                    "--writer-num-shards > 1 may only be used with --unordered. Ordered output always writes a single part file."
            );
        }
    }

    static void applyExecutionOptions(Options opts, ExecutionOptions execution) {
        opts.maxThreads = execution.maxThreads;
        opts.batchSize = execution.batchSize;
        opts.queueLength = execution.queueLength;
        opts.readQueueLength = execution.readQueueLength;
        opts.writeQueueLength = execution.writeQueueLength;
        opts.samples = execution.samples;
    }

    static void applyOutputOrderingOptions(Options opts, OutputOrderingOptions ordering) {
        opts.ordered = ordering.ordered;
        opts.unordered = ordering.unordered;
        opts.writerNumShards = ordering.writerNumShards;
    }

    static OfflineAlgorithmSource selectedEncodingAlgorithmSource(
            CommandSpec spec, EncodingAlgorithmSourceOptions algorithmSource, List<File> domainModelJars) {
        OfflineAlgorithmSource.Direct root = null;
        if (algorithmSource.direct != null) {
            var direct = algorithmSource.direct;
            root = new OfflineAlgorithmSource.Direct(direct.algorithmJar, direct.algorithmDefinition,
                    domainModelJars, direct.additionalJarFiles, direct.parameters);
        }
        if (algorithmSource.fixed != null && root != null && !root.additionalJars().isEmpty()) {
            throw new ParameterException(spec.commandLine(), "Composed execution uses --domain-model-jar for shared classes");
        }
        return algorithmSource.fixed == null ? root
                : new OfflineAlgorithmSource.Fixed(algorithmSource.fixed.composition, domainModelJars, root);
    }

    static OfflineAlgorithmSource selectedComposedAlgorithmSource(
            CommandSpec spec,
            ComposedAlgorithmSourceOptions algorithmSource,
            List<File> domainModelJars) {
        if (algorithmSource.fixed != null && algorithmSource.ems != null) {
            throw new ParameterException(spec.commandLine(), "--composition and --ems-slot are mutually exclusive.");
        }
        OfflineAlgorithmSource.Direct root = null;
        if (algorithmSource.direct != null) {
            root = new OfflineAlgorithmSource.Direct(
                    algorithmSource.direct.algorithmJar,
                    algorithmSource.direct.algorithmDefinition,
                    domainModelJars,
                    algorithmSource.direct.additionalJarFiles,
                    algorithmSource.direct.parameters);
            if (algorithmSource.fixed == null && algorithmSource.ems == null) {
                return root;
            }
            if (!root.additionalJars().isEmpty()) {
                throw new ParameterException(spec.commandLine(),
                        "Composed execution uses --domain-model-jar for shared classes; declare algorithms in the source.");
            }
        }
        if (algorithmSource.fixed != null) {
            return new OfflineAlgorithmSource.Fixed(
                    algorithmSource.fixed.composition,
                    domainModelJars, root);
        }
        if (algorithmSource.ems.emsHistory != null && !"predict".equals(spec.name())
                && !("performance-test".equals(spec.name()) && root != null)) {
            throw new ParameterException(spec.commandLine(), "--ems-history requires predict or a candidate performance-test.");
        }
        if ("performance-test".equals(spec.name()) && algorithmSource.ems.assignmentKeyJsonPointer == null) {
            throw new ParameterException(spec.commandLine(), "EMS performance-test requires --assignment-key-json-pointer.");
        }
        try {
            return new OfflineAlgorithmSource.Ems(
                    algorithmSource.ems.emsSlot,
                    algorithmSource.ems.emsState,
                    algorithmSource.ems.emsHistory,
                    algorithmSource.ems.assignmentKeyJsonPointer,
                    algorithmSource.ems.requestTimeJsonPointer,
                    algorithmSource.ems.debugDataJsonPointer,
                    domainModelJars, root);
        } catch (IllegalArgumentException error) {
            throw new ParameterException(spec.commandLine(), error.getMessage(), error);
        }
    }

    static void applyAlgorithmSource(Options opts, OfflineAlgorithmSource algorithmSource) {
        opts.algorithmSource = Objects.requireNonNull(algorithmSource, "algorithmSource must not be null");
    }

    @Command(
            name = "hotvect-offline-util",
            description = "Hotvect offline utility.",
            mixinStandardHelpOptions = true,
            subcommands = {
                    EncodeCommand.class,
                    PredictCommand.class,
                    AuditCommand.class,
                    GenerateOutcomeCommand.class, ApplyRewardCommand.class, GenerateStateCommand.class,
                    GenerateSnapshotCommand.class,
                    GeneratePatchCommand.class,
                    PerformanceTestCommand.class,
                    EmsSnapshotExportCommand.class
            }
    )
    public static final class RootCommand implements Callable<Integer> {
        @Spec
        private CommandSpec spec;

        @Override
        public Integer call() {
            spec.commandLine().usage(System.err);
            return CommandLine.ExitCode.USAGE;
        }
    }

    @Command(
            name = "ems-snapshot-export",
            description = "Capture the active EMS state reachable from one prediction root slot.",
            mixinStandardHelpOptions = true)
    public static final class EmsSnapshotExportCommand implements Callable<Integer> {
        @Spec private CommandSpec spec;

        @Option(names = {"--root-slot"}, required = true, description = "Root EMS slot to capture.")
        public String rootSlot;

        @Option(names = {"--output"}, required = true, description = "New snapshot JSON file to write atomically.")
        public File output;

        @Option(names = {"--ems-uri"}, required = true, description = "Configured EMS base URI.")
        public String emsUri;

        @Option(
                names = {"--ems-connect-timeout-seconds"},
                required = true,
                description = "EMS connection timeout in seconds.")
        public double emsConnectTimeoutSeconds;

        @Option(
                names = {"--ems-read-timeout-seconds"},
                required = true,
                description = "EMS response timeout in seconds.")
        public double emsReadTimeoutSeconds;

        @Option(
                names = {"--domain-model-jar"},
                description = "JAR loaded above captured artifact JARs for shared domain-model classes.",
                split = ",")
        public List<File> domainModelJars = new ArrayList<>();

        @Override
        public Integer call() throws Exception {
            if (rootSlot == null || rootSlot.isBlank()) {
                throw new ParameterException(spec.commandLine(), "--root-slot must not be blank.");
            }
            if (emsUri == null || emsUri.isBlank()) {
                throw new ParameterException(spec.commandLine(), "--ems-uri must not be blank.");
            }
            if (emsConnectTimeoutSeconds <= 0 || emsReadTimeoutSeconds <= 0) {
                throw new ParameterException(spec.commandLine(), "EMS HTTP timeouts must be positive.");
            }
            String bearerToken = System.getenv("HOTVECT_EMS_BEARER_TOKEN");
            if (bearerToken == null || bearerToken.isBlank()) {
                throw new ParameterException(
                        spec.commandLine(),
                        "HOTVECT_EMS_BEARER_TOKEN is required for EMS snapshot export.");
            }

            URLClassLoader domainModelClassLoader = null;
            try {
                ClassLoader parentClassLoader = Main.class.getClassLoader();
                if (!domainModelJars.isEmpty()) {
                    URL[] urls = new URL[domainModelJars.size()];
                    for (int index = 0; index < domainModelJars.size(); index++) {
                        File jar = domainModelJars.get(index);
                        checkArgument(jar.isFile(), "Domain-model JAR does not exist or is not a file: %s", jar);
                        urls[index] = jar.toURI().toURL();
                    }
                    domainModelClassLoader = new URLClassLoader(urls, parentClassLoader);
                    parentClassLoader = domainModelClassLoader;
                }

                ExperimentManagementServiceClient client = new ExperimentManagementServiceClient(
                        URI.create(emsUri),
                        Duration.ofMillis(Math.round(emsConnectTimeoutSeconds * 1000)),
                        Duration.ofMillis(Math.round(emsReadTimeoutSeconds * 1000)),
                        () -> bearerToken);
                EmsSnapshotExporter exporter = new EmsSnapshotExporter(
                        client,
                        new ArtifactUriAlgorithmDownloadClient(),
                        parentClassLoader,
                        METER_REGISTRY);
                var document = exporter.export(rootSlot, output.toPath());
                LOGGER.info(
                        "Exported EMS snapshot: rootSlot={}, slots={}, output={}",
                        rootSlot,
                        document.slots().keySet(),
                        output.getAbsolutePath());
                return 0;
            } finally {
                if (domainModelClassLoader != null) {
                    domainModelClassLoader.close();
                }
            }
        }
    }

    static int runTask(String taskName, Options opts) {
        Slf4jReporter reporter = Slf4jReporter
                .forRegistry(METRIC_REGISTRY)
                .outputTo(LOGGER)
                .convertRatesTo(TimeUnit.SECONDS)
                .convertDurationsTo(TimeUnit.MILLISECONDS)
                .build();
        return doRunTask(taskName, opts, reporter);
    }

    private static int doRunTask(String taskName, Options opts, Slf4jReporter reporter) {
        ProgressJsonlReporter progressReporter = null;
        try {
            CommandlineUtility.expandTildaOnFileFields(opts);
            if (opts.metadataLocation.getName().endsWith(".json")) {
                throw new IllegalArgumentException("--metadata-path now expects a directory, not a .json file. Example: --metadata-path myrun.metadata");
            }
            File metadataDir = CommandlineUtility.ensureDirectoryExists(opts.metadataLocation, "--metadata-path");
            File logFileLocation = CommandlineUtility.logFile(metadataDir);
            configureLogFile(logFileLocation);

            reporter.start(20, TimeUnit.SECONDS);
            try (OfflineTaskContext offlineTaskContext = getOfflineTaskContext(taskName, opts)) {
                progressReporter = new ProgressJsonlReporter(
                        METRIC_REGISTRY,
                        OM,
                        metadataDir,
                        taskName,
                        opts,
                        offlineTaskContext.algorithmDefinition()
                );
                progressReporter.start();
                Callable<Map<String, Object>> task = switch (taskName) {
                    case "encode" -> new EncodeTask<>(offlineTaskContext);
                    case "predict" -> new PredictTask<>(offlineTaskContext);
                    case "generate-outcome", "apply-reward" -> new OutcomeTask(offlineTaskContext);
                    case "generate-state" -> new GenerateStateTask(offlineTaskContext);
                    case "generate-snapshot" -> new GenerateSnapshotTask(offlineTaskContext);
                    case "generate-patch" -> new GeneratePatchTask(offlineTaskContext);
                    case "audit" -> new AuditTask<>(offlineTaskContext);
                    case "performance-test" -> new PerformanceTestTask<>(offlineTaskContext);
                    default -> throw new AssertionError("Unknown task: " + taskName);
                };

                Map<String, Object> metadata = task.call();
                metadata.put("logfile", logFileLocation.getAbsolutePath());

                File metadataFile = CommandlineUtility.metadataJsonFile(metadataDir);
                OM.writeValue(metadataFile, metadata);
                progressReporter.writeEnd(metadata);
                LOGGER.info("Wrote metadata: {}", metadataFile);
                LOGGER.debug("Task metadata: {}", metadata);
                return 0;
            }

        } catch (Throwable e) {
            if (progressReporter != null) {
                progressReporter.writeFailure(e);
            }
            Throwable root = Throwables.getRootCause(e);
            if (root instanceof InterruptedException) {
                LOGGER.warn("Task was aborted");
                System.err.println("Task was aborted, check error logs.");
            } else {
                LOGGER.error("Exception encountered:", e);
                System.err.println(Throwables.getStackTraceAsString(e));
            }
            return 1;
        } finally {
            reporter.report();
            reporter.stop();
            if (progressReporter != null) {
                progressReporter.close();
            }
        }
    }

    private static OfflineTaskContext getOfflineTaskContext(String taskName, Options opts) throws Exception {
        OfflineAlgorithmSource source = Objects.requireNonNull(
                opts.algorithmSource,
                "algorithmSource must not be null");
        return switch (source) {
            case OfflineAlgorithmSource.Direct direct -> getDirectTaskContext(taskName, opts, direct);
            case OfflineAlgorithmSource.Fixed fixed -> {
                if ("encode".equals(taskName) || "audit".equals(taskName)) {
                    yield getFixedEncodingTaskContext(opts, taskName, fixed);
                } else {
                    if (!Set.of("generate-outcome", "apply-reward").contains(taskName)) {
                        requireComposedTask(taskName, "Fixed composition");
                    }
                    yield getFixedCompositionTaskContext(opts, taskName, fixed);
                }
            }
            case OfflineAlgorithmSource.Ems ems -> {
                requireComposedTask(taskName, "EMS composition");
                yield getEmsPredictionTaskContext(opts, taskName, ems);
            }
        };
    }

    static OfflineTaskContext getDirectTaskContext(
            String taskName,
            Options opts,
            OfflineAlgorithmSource.Direct source) throws Exception {
        checkArgument(
                source.algorithmJar().exists() && source.algorithmJar().isFile(),
                "Specified algorithm jar does not exist or is not a file: %s",
                source.algorithmJar().getAbsolutePath());
        URLClassLoader domainModelClassLoader = null;
        URLClassLoader algoClassLoader = null;
        try {
            domainModelClassLoader = openDomainModelClassLoader(source.domainModelJars());
            ClassLoader parentClassLoader = domainModelClassLoader == null
                    ? Main.class.getClassLoader()
                    : domainModelClassLoader;

            URL algoJarLocation = source.algorithmJar().toURI().toURL();
            List<URL> classPath = new ArrayList<>();
            if (!source.additionalJars().isEmpty()) {
                LOGGER.info("Additional jar files specified:{}", source.additionalJars());
            }
            for (File additionalJarFile : source.additionalJars()) {
                classPath.add(additionalJarFile.toURI().toURL());
            }
            classPath.add(algoJarLocation);

            algoClassLoader = new URLClassLoader(classPath.toArray(new URL[0]), parentClassLoader);

            Optional<AlgorithmDefinition> algorithmDefinition = readAlgorithmDefinitionFromFile(source);
            if (algorithmDefinition.isEmpty()) {
                // No external algorithm definition, read it from the jar
                AlgorithmDefinition algoDef = AlgorithmUtils.readAlgorithmDefinitionFromClassLoader(
                        source.algorithmDefinition(),
                        algoClassLoader,
                        new AlgorithmDefinitionReader(InputSemantic.OFFLINE));
                algorithmDefinition = Optional.of(algoDef);
                LOGGER.debug("Read algorithm definition from jar {} {}", source.algorithmJar(), algorithmDefinition.get());

            } else {
                LOGGER.debug("Read customized algorithm definition:{}", algorithmDefinition.get());
            }

            Optional<JsonNode> rawAlgorithmDef = algorithmDefinition.map(AlgorithmDefinition::rawAlgorithmDefinition);

            LOGGER.debug("Original options specified:{}", opts);

            applyExecutionOptions(opts, algorithmDefinition.get(), taskName);

            // For safety reasons, samples can only be read from the algorithm definition for
            // predict and performance-test, and only when CLI leaves them unset.
            if ("performance-test".equals(taskName)) {
                opts.samples = resolveTaskScopedExecutionIntOption(rawAlgorithmDef, opts.samples, taskName, "samples");
                opts.samplePoolSize = resolveTaskScopedExecutionIntOption(
                        rawAlgorithmDef,
                        opts.samplePoolSize,
                        taskName,
                        "sample_pool_size"
                );
                opts.performanceTestWorkloadMode = resolvePerformanceTestWorkloadMode(rawAlgorithmDef, opts.performanceTestWorkloadMode);
            }

            if ("predict".equals(taskName)) {
                opts.samples = resolveTaskScopedExecutionIntOption(rawAlgorithmDef, opts.samples, taskName, "samples");
            }

            LOGGER.debug("Options after possible overrides:{}", opts);

            return OfflineTaskContext.forDirect(
                    taskName,
                    algoClassLoader,
                    METER_REGISTRY,
                    opts,
                    algorithmDefinition.get(),
                    domainModelClassLoader);
        } catch (Exception | Error failure) {
            Closeables.closeAfterFailure(failure, algoClassLoader, domainModelClassLoader);
            throw failure;
        }
    }

    private static void requireComposedTask(String taskName, String source) {
        if (!"predict".equals(taskName) && !"performance-test".equals(taskName)) {
            throw new IllegalArgumentException(source + " is supported only for predict and performance-test");
        }
    }

    private static OfflineTaskContext getEmsPredictionTaskContext(
            Options opts,
            String taskName,
            OfflineAlgorithmSource.Ems source) throws Exception {
        URLClassLoader domainModelClassLoader = null;
        EmsPredictionRuntime.Periods prepared = null;
        List<String> stateSources = new ArrayList<>();
        try {
            domainModelClassLoader = openDomainModelClassLoader(source.domainModelJars());
            ClassLoader parentClassLoader = domainModelClassLoader == null
                    ? Main.class.getClassLoader()
                    : domainModelClassLoader;

            List<EmsHistoryDocument.Period> periods = List.of();
            var sources = new ArrayList<FileExperimentManagementStateSource>();
            if (source.history() != null) {
                EmsHistoryDocument history = EmsHistoryDocument.read(source.history().toPath());
                if (!source.rootSlot().equals(history.rootSlot())) {
                    throw new IllegalArgumentException("EMS history belongs to root slot " + history.rootSlot());
                }
                periods = history.periods();
                if (periods.isEmpty()) {
                    throw new IllegalArgumentException("EMS history contains no configuration for prediction");
                }
                // Benchmark one pinned environment; performance tests do not route historical rows.
                var selectedPeriods = "performance-test".equals(taskName) ? List.of(periods.getLast()) : periods;
                for (var period : selectedPeriods) {
                    var state = "performance-test".equals(taskName)
                            ? pinLatestFeatureRevisions(period.state()) : period.state();
                    sources.add(new FileExperimentManagementStateSource(state));
                    stateSources.add(source.history().toURI() + "#from=" + period.from());
                }
            } else {
                Path emsStatePath = source.state().toPath().toAbsolutePath().normalize();
                sources.add(new FileExperimentManagementStateSource(emsStatePath));
                stateSources.add(emsStatePath.toUri().toString());
            }
            prepared = emsPredictionBuilder(opts, source, parentClassLoader, taskName).buildPeriods(sources);
            List<EmsPredictionRuntime> runtimes = prepared.runtimes();
            List<AlgorithmDefinition> rootDefinitions = runtimes.getFirst().rootDefinitions();
            return OfflineTaskContext.forEmsPrediction(
                    METER_REGISTRY,
                    opts,
                    rootDefinitions.get(0),
                    runtimes,
                    prepared,
                    domainModelClassLoader,
                    stateSources,
                    source.rootSlot(),
                    source.assignmentKeyJsonPointer(),
                    source.replayServingSelection(), source.debugDataJsonPointer(), periods, source.requestTimeJsonPointer(),
                    source.root() != null);
        } catch (Exception | Error failure) {
            Closeables.closeAfterFailure(failure, prepared, domainModelClassLoader);
            throw failure;
        }
    }

    static EmsStateSnapshotDocument pinLatestFeatureRevisions(EmsStateSnapshotDocument state) {
        var algorithms = new LinkedHashMap<>(state.algorithms());
        // History exports bind the bootstrap; a benchmark pins the final retained state instead.
        state.parameterRevisions().forEach((id, revisions) -> {
            var latest = ParameterRevision.latest(revisions);
            var code = algorithms.get(id);
            algorithms.put(id, new AlgorithmMetadata(code.algorithmName(), code.algorithmVersion(),
                    latest.parameterId(), code.absoluteS3AlgorithmJarPath(), latest.uri()));
        });
        return new EmsStateSnapshotDocument(state.slots(), algorithms, state.parameterRevisions(), state.provenance(), state.parameterOverrides());
    }

    private static EmsPredictionRuntime.Builder emsPredictionBuilder(
            Options opts,
            OfflineAlgorithmSource.Ems source,
            ClassLoader parentClassLoader,
            String taskName) throws Exception {
        EmsPredictionRuntime.Builder builder = EmsPredictionRuntime.builder()
                .rootSlot(source.rootSlot())
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .algorithmParentClassLoader(parentClassLoader)
                .executionContext(managedExecutionContext(taskName, opts))
                .resolveExecutionContext(definitions -> {
                    applyManagedExecutionOptions(opts, definitions, taskName);
                    return managedExecutionContext(taskName, opts);
                })
                .enableFeatureLogging(opts.logFeatures)
                .meterRegistry(METER_REGISTRY);
        if (source.root() != null) {
            builder.root(readOfflineRoot(source.root(), parentClassLoader));
        }
        return builder;
    }

    private static OfflineTaskContext getFixedCompositionTaskContext(
            Options opts,
            String taskName,
            OfflineAlgorithmSource.Fixed source) throws Exception {
        checkArgument(
                source.composition().exists() && source.composition().isFile(),
                "Fixed composition does not exist or is not a file: %s",
                source.composition().getAbsolutePath());

        URLClassLoader domainModelClassLoader = null;
        FixedCompositionRuntime runtime = null;
        try {
            domainModelClassLoader = openDomainModelClassLoader(source.domainModelJars());
            ClassLoader parentClassLoader = domainModelClassLoader == null
                    ? Main.class.getClassLoader()
                    : domainModelClassLoader;

            var builder = fixedCompositionBuilder(opts, source, parentClassLoader, taskName);
            if ("apply-reward".equals(taskName)) {
                return OfflineTaskContext.forFixedArtifact(METER_REGISTRY, opts, builder.inspectRootArtifact(), domainModelClassLoader);
            }
            runtime = "generate-outcome".equals(taskName) ? builder.buildOutcomeGenerator() : builder.build();
            return OfflineTaskContext.forFixedPrediction(METER_REGISTRY, opts, runtime, domainModelClassLoader);
        } catch (Exception | Error failure) {
            Closeables.closeAfterFailure(failure, runtime, domainModelClassLoader);
            throw failure;
        }
    }

    private static OfflineTaskContext getFixedEncodingTaskContext(Options opts, String taskName,
            OfflineAlgorithmSource.Fixed source) throws Exception {
        URLClassLoader domainModelClassLoader = null;
        FixedFeatureExtractionRuntime runtime = null;
        try {
            domainModelClassLoader = openDomainModelClassLoader(source.domainModelJars());
            ClassLoader parent = domainModelClassLoader == null ? Main.class.getClassLoader() : domainModelClassLoader;
            var builder = FixedFeatureExtractionRuntime.builder().composition(source.composition().toPath())
                    .downloadClient(new ArtifactUriAlgorithmDownloadClient()).algorithmParentClassLoader(parent);
            if (source.root() != null) {
                builder.root(readOfflineRoot(source.root(), parent));
            }
            runtime = builder.build();
            applyExecutionOptions(opts, runtime.rootDefinition(), taskName);
            return OfflineTaskContext.forFixedEncoding(METER_REGISTRY, opts, runtime, domainModelClassLoader);
        } catch (Exception | Error failure) {
            Closeables.closeAfterFailure(failure, runtime, domainModelClassLoader);
            throw failure;
        }
    }

    private static FixedCompositionRuntime.Builder fixedCompositionBuilder(
            Options opts,
            OfflineAlgorithmSource.Fixed source,
            ClassLoader parentClassLoader,
            String taskName) throws Exception {
        FixedCompositionRuntime.Builder builder = FixedCompositionRuntime.builder()
                .composition(source.composition().toPath())
                .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                .algorithmParentClassLoader(parentClassLoader)
                .executionContext(managedExecutionContext(taskName, opts))
                .resolveExecutionContext(definitions -> {
                    applyManagedExecutionOptions(opts, definitions, taskName);
                    return managedExecutionContext(taskName, opts);
                })
                .enableFeatureLogging(opts.logFeatures)
                .meterRegistry(METER_REGISTRY);
        if (source.root() != null) {
            builder.root(readOfflineRoot(source.root(), parentClassLoader));
        }
        return builder;
    }

    private static OfflineRoot readOfflineRoot(
            OfflineAlgorithmSource.Direct source, ClassLoader parentClassLoader) throws Exception {
        checkArgument(source.algorithmJar().isFile(), "Root algorithm JAR does not exist: %s", source.algorithmJar());
        AlgorithmDefinition definition;
        Optional<AlgorithmDefinition> supplied = readAlgorithmDefinitionFromFile(source);
        if (supplied.isPresent()) {
            definition = supplied.get();
        } else {
            try (URLClassLoader loader = new URLClassLoader(
                    new URL[]{source.algorithmJar().toURI().toURL()}, parentClassLoader)) {
                definition = AlgorithmUtils.readAlgorithmDefinitionFromClassLoader(
                        source.algorithmDefinition(), loader, new AlgorithmDefinitionReader(InputSemantic.OFFLINE));
            }
        }
        return new OfflineRoot(definition, source.algorithmJar().toPath(),
                source.parameters() == null ? null : source.parameters().toPath());
    }

    private static URLClassLoader openDomainModelClassLoader(List<File> domainModelJars) throws IOException {
        if (domainModelJars.isEmpty()) {
            return null;
        }
        URL[] urls = new URL[domainModelJars.size()];
        for (int index = 0; index < domainModelJars.size(); index++) {
            File jar = domainModelJars.get(index);
            checkArgument(jar.isFile(), "Domain-model JAR does not exist or is not a file: %s", jar);
            urls[index] = jar.toURI().toURL();
        }
        return new URLClassLoader(urls, Main.class.getClassLoader());
    }

    private static ExecutionContext managedExecutionContext(String taskName, Options opts) {
        if (!"performance-test".equals(taskName)) {
            return ExecutionContext.batch(InputSemantic.OFFLINE);
        }
        return ExecutionContext.of(
                PerformanceTestTask.resolveWorkloadMode(opts.performanceTestWorkloadMode),
                InputSemantic.OFFLINE);
    }

    private static void applyExecutionOptions(Options opts, AlgorithmDefinition definition, String taskName) {
        // Fill unset execution options from the definition. Explicit CLI values win.
        opts.executionDefaultsAlgorithm = definition.algorithmId().toString();
        Optional<JsonNode> raw = Optional.of(definition.rawAlgorithmDefinition());
        opts.maxThreads = resolveExecutionIntOption(raw, opts.maxThreads, taskName, "max_threads");
        opts.queueLength = resolveExecutionIntOption(raw, opts.queueLength, taskName, "queue_length");
        opts.readQueueLength = resolveExecutionIntOption(raw, opts.readQueueLength, taskName, "read_queue_length");
        opts.writeQueueLength = resolveExecutionIntOption(raw, opts.writeQueueLength, taskName, "write_queue_length");
        opts.batchSize = resolveExecutionIntOption(raw, opts.batchSize, taskName, "batch_size");
    }

    static void applyManagedExecutionOptions(
            Options opts,
            List<AlgorithmDefinition> definitions,
            String taskName) {
        // A replay job uses the first root's defaults once, including options it leaves unset.
        if (opts.executionDefaultsAlgorithm != null) {
            return;
        }
        AlgorithmDefinition definition = definitions.getFirst();
        Optional<JsonNode> raw = Optional.of(definition.rawAlgorithmDefinition());
        applyExecutionOptions(opts, definition, taskName);
        opts.samples = resolveTaskScopedExecutionIntOption(raw, opts.samples, taskName, "samples");
        if ("performance-test".equals(taskName)) {
            opts.samplePoolSize = resolveTaskScopedExecutionIntOption(
                    raw, opts.samplePoolSize, taskName, "sample_pool_size");
            opts.performanceTestWorkloadMode = PerformanceTestTask.resolveWorkloadMode(
                    resolvePerformanceTestWorkloadMode(raw, opts.performanceTestWorkloadMode))
                    .name().toLowerCase(Locale.ROOT);
        } else if ("predict".equals(taskName)) {
            if (!opts.ordered && !opts.unordered) {
                opts.ordered = HyperparamUtils.getOrDefault(
                        raw, JsonNode::asBoolean, false, "hotvect_execution_parameters", taskName, "ordered");
                opts.unordered = !opts.ordered;
            }
            if (opts.requireUnorderedOutput && opts.ordered) {
                throw new IllegalArgumentException("Parallel one-shot prediction requires unordered output");
            }
            opts.writerNumShards = resolveTaskScopedExecutionIntOption(
                    raw, opts.writerNumShards, taskName, "writer_num_shards");
        }
    }

    static String resolvePerformanceTestWorkloadMode(Optional<JsonNode> rawAlgorithmDef, String cliValue) {
        if (cliValue != null && !cliValue.isBlank()) {
            return cliValue;
        }
        return HyperparamUtils.getOrDefault(
                rawAlgorithmDef,
                JsonNode::asText,
                cliValue,
                "hotvect_execution_parameters", "performance-test", "workload_mode"
        );
    }

    static int resolveExecutionIntOption(
            Optional<JsonNode> rawAlgorithmDef,
            int cliValue,
            String taskName,
            String optionName
    ) {
        if (cliValue != -1) {
            return cliValue;
        }
        return HyperparamUtils.getOrDefault(
                rawAlgorithmDef,
                JsonNode::asInt,
                HyperparamUtils.getOrDefault(
                        rawAlgorithmDef,
                        JsonNode::asInt,
                        cliValue,
                        "hotvect_execution_parameters", optionName
                ),
                "hotvect_execution_parameters", taskName, optionName
        );
    }

    static int resolveTaskScopedExecutionIntOption(
            Optional<JsonNode> rawAlgorithmDef,
            int cliValue,
            String taskName,
            String optionName
    ) {
        if (cliValue != -1) {
            return cliValue;
        }
        return HyperparamUtils.getOrDefault(
                rawAlgorithmDef,
                JsonNode::asInt,
                cliValue,
                "hotvect_execution_parameters", taskName, optionName
        );
    }

    private static Optional<AlgorithmDefinition> readAlgorithmDefinitionFromFile(
            OfflineAlgorithmSource.Direct source) throws IOException {
        if (source.algorithmDefinition().toLowerCase(Locale.ROOT).endsWith(".json")) {
            File algorithmDefinitionFile = new File(source.algorithmDefinition());
            checkState(algorithmDefinitionFile.exists(), "Algorithm definition file does not exist:" + algorithmDefinitionFile.getAbsolutePath());
            return Optional.of(new AlgorithmDefinitionReader(InputSemantic.OFFLINE)
                    .parse(Files.asCharSource(algorithmDefinitionFile, Charsets.UTF_8).read()));
        } else {
            // algorithm specified as its name, no algorithm definition specified as file
            return Optional.empty();
        }
    }

    public static final class AlgorithmJarAndDefinitionOptions {
        @Option(names = {"--algorithm-jar"}, required = true, description = "The jar containing the algorithm.")
        public File algorithmJar;

        @Option(
                names = {"--algorithm-definition"},
                required = true,
                description = "Either the algorithm name as string, or a path to a JSON file containing the custom algorithm definition."
        )
        public String algorithmDefinition;

        @Option(
                names = {"--additional-jars"},
                description = "Additional jars that should be made available during processing.",
                split = ","
        )
        public List<File> additionalJarFiles = new ArrayList<>();
    }

    public static final class ComposedAlgorithmSourceOptions {
        @ArgGroup(exclusive = false, multiplicity = "0..1")
        public DirectAlgorithmSourceOptions direct;

        @ArgGroup(exclusive = false, multiplicity = "0..1")
        public FixedAlgorithmSourceOptions fixed;

        @ArgGroup(exclusive = false, multiplicity = "0..1")
        public EmsAlgorithmSourceOptions ems;
    }

    public static final class EncodingAlgorithmSourceOptions {
        @ArgGroup(exclusive = false, multiplicity = "0..1")
        public DirectAlgorithmSourceOptions direct;

        @ArgGroup(exclusive = false, multiplicity = "0..1")
        public FixedAlgorithmSourceOptions fixed;
    }

    public static final class DirectAlgorithmSourceOptions {
        @Option(names = {"--algorithm-jar"}, required = true, description = "The local JAR containing the algorithm.")
        public File algorithmJar;

        @Option(
                names = {"--algorithm-definition"},
                required = true,
                description = "Local algorithm name or a path to a complete algorithm-definition JSON file."
        )
        public String algorithmDefinition;

        @Option(
                names = {"--additional-jars"},
                description = "Additional local JARs made available during processing.",
                split = ","
        )
        public List<File> additionalJarFiles = new ArrayList<>();

        @Option(
                names = {"--parameters"},
                description = "Path to parameter source directory or ZIP package to be used when the algorithm requires one."
        )
        public File parameters;
    }

    public static final class FixedAlgorithmSourceOptions {
        @Option(
                names = {"--composition"},
                required = true,
                description = "Strict fixed-composition JSON (root, algorithms, slot_bindings) for offline encode, audit, predict or performance-test."
        )
        public File composition;

    }

    public static final class EmsAlgorithmSourceOptions {
        @Option(names = {"--ems-slot"}, required = true, description = "Root EMS slot to route for every input record.")
        public String emsSlot;

        @Option(
                names = {"--ems-state"},
                description = "Pinned local EMS state JSON document."
        )
        public File emsState;

        @Option(
                names = {"--assignment-key-json-pointer"},
                description = "RFC 6901 JSON Pointer locating each input record's EMS assignment key."
        )
        public String assignmentKeyJsonPointer;

        @Option(names = {"--ems-history"}, description = "Reusable historical configuration from hv exp history export.")
        public File emsHistory;

        @Option(names = {"--request-time-json-pointer"}, description = "RFC 6901 pointer to the request's ISO-8601 timestamp.")
        public String requestTimeJsonPointer;

        @Option(names = {"--debug-data-json-pointer"}, defaultValue = "",
                description = "RFC 6901 pointer to the debug object or JSON-encoded object containing __serving_selection; defaults to the whole record.")
        public String debugDataJsonPointer = "";

    }

    public static final class DomainModelJarOptions {
        @Option(
                names = {"--domain-model-jar"},
                description = "JAR loaded above every direct, EMS, or fixed-composition artifact for shared domain-model classes.",
                split = ","
        )
        public List<File> jars = new ArrayList<>();
    }

    public static final class MetadataOption {
        @Option(
                names = {"--metadata-path"},
                paramLabel = "METADATA_DIR",
                description = "Directory where metadata.json and hotvect-offline-utils.log will be written.",
                defaultValue = "metadata"
        )
        public File metadataLocation = new File("metadata");
    }

    public static final class DestinationOption {
        @Option(
                names = {"--dest"},
                required = true,
                paramLabel = "DESTINATION_PATH",
                description = "Destination path. For encode, predict, and audit, this is a directory containing part files (part-00000<ext>, part-00001<ext>, ...). Ordered predict/audit write a single part file (part-00000<ext>). For generate-state it may be a file or directory depending on the state generator."
        )
        public File destinationFile;
    }

    public static final class SourceFilesOption {
        /**
         * Wrapper type so picocli treats {@code --source} as a single-occurrence option.
         *
         * Picocli renders Map-typed options as repeatable in usage ("[--source]..."), even if
         * a custom parameterConsumer rejects multiple occurrences. Using a dedicated wrapper
         * keeps the parsed structure while making help/usage match actual behavior.
         */
        public static final class SourceFilesSpec {
            public final Map<String, List<File>> files;

            public SourceFilesSpec(Map<String, List<File>> files) {
                this.files = files;
            }
        }

        @Option(
                names = {"--source"},
                required = true,
                paramLabel = "SOURCE",
                description = "Data source paths (files or directories). Directories are traversed recursively. "
                        + "Format: JSON starting with '{' or '[' (e.g., '{\"type\":[\"file\"]}' or '[\"file1\",\"file2\"]') "
                        + "or comma-separated paths (file1,file2).",
                parameterConsumer = SourceFileConsumer.class
        )
        public SourceFilesSpec sourceFiles;
    }

    public static final class EncodeInputOptions {
        @Option(
                names = {"--source"},
                paramLabel = "SOURCE",
                description = "Data source paths (files or directories). Directories are traversed recursively. "
                        + "Format: JSON starting with '{' or '[' (e.g., '{\"type\":[\"file\"]}' or '[\"file1\",\"file2\"]') "
                        + "or comma-separated paths (file1,file2). Must be used together with --dest.",
                parameterConsumer = SourceFileConsumer.class
        )
        public SourceFilesOption.SourceFilesSpec sourceFiles;

        @Option(
                names = {"--dest"},
                paramLabel = "DESTINATION_PATH",
                description = "Destination directory containing encoded part files. Must be used together with --source."
        )
        public File destinationFile;

        @Option(
                names = {"--source-dest-mappings"},
                paramLabel = "FILE",
                description = "JSON file containing source/destination mappings. Cannot be combined with --source or --dest."
        )
        public File sourceDestMappingsFile;
    }

    public static final class ExecutionOptions {
        @Option(names = {"--max-threads"}, description = "Number of threads to be used for processing.", defaultValue = "-1")
        public int maxThreads = -1;

        @Option(names = {"--batch-size"}, description = "Size of the micro-batch used while processing.", defaultValue = "-1")
        public int batchSize = -1;

        @Option(names = {"--queue-length"}, description = "Size of the queues used for file IO.", defaultValue = "-1")
        public int queueLength = -1;

        @Option(names = {"--read-queue-length"}, description = "Size of the read queue used for unordered file IO.", defaultValue = "-1")
        public int readQueueLength = -1;

        @Option(names = {"--write-queue-length"}, description = "Size of the write queue used for unordered file IO.", defaultValue = "-1")
        public int writeQueueLength = -1;

        @Option(names = {"--samples"}, paramLabel = "N", description = "Number of records to process (-1 for all).", defaultValue = "-1")
        public int samples = -1;
    }

    public static final class OutputOrderingOptions {
        @Option(names = {"--ordered"}, description = "Whether the order in the output should strictly follow the order in the input.")
        public boolean ordered;

        @Option(names = {"--unordered"}, description = "Allow unordered internal processing. Output is written as part files under the destination directory, and global row order is not preserved.")
        public boolean unordered;

        @Option(names = {"--writer-num-shards"}, description = "Number of unordered output part files. <=0: auto-determine count (minimum 1). >=1: explicit count.", defaultValue = "-1")
        public int writerNumShards = -1;
    }

    public static final class SourceFileConsumer implements CommandLine.IParameterConsumer {
        @Override
        public void consumeParameters(Stack<String> args, ArgSpec argSpec, CommandSpec commandSpec) {
            if (args.isEmpty()) {
                throw new ParameterException(commandSpec.commandLine(), "No value provided for --source");
            }

            SourceFilesOption.SourceFilesSpec current = argSpec.getValue();
            if (current != null) {
                throw new ParameterException(commandSpec.commandLine(), "--source option can only be specified once");
            }

            String arg = args.pop();

            Map<String, List<File>> sourceFiles;
            if (arg.startsWith("{") || arg.startsWith("[")) {
                sourceFiles = parseJsonInput(arg, commandSpec);
            } else {
                sourceFiles = parseCommaSeparatedInput(arg, commandSpec);
            }

            argSpec.setValue(new SourceFilesOption.SourceFilesSpec(sourceFiles));
        }

        private Map<String, List<File>> parseJsonInput(String json, CommandSpec commandSpec) {
            ObjectMapper mapper = new ObjectMapper();
            try {
                if (json.startsWith("[")) {
                    List<String> defaultFiles = mapper.readValue(json, new TypeReference<>() {});
                    Map<String, List<File>> result = new HashMap<>();
                    result.put("default", defaultFiles.stream().map(File::new).collect(Collectors.toList()));
                    return result;
                }
                Map<String, List<String>> typedInput = mapper.readValue(json, new TypeReference<>() {});
                Map<String, List<File>> result = new HashMap<>();

                for (Map.Entry<String, List<String>> entry : typedInput.entrySet()) {
                    List<File> files = new ArrayList<>();
                    for (String path : entry.getValue()) {
                        files.add(new File(path));
                    }
                    result.put(entry.getKey(), files);
                }
                return result;
            } catch (Exception e) {
                throw new ParameterException(commandSpec.commandLine(), "Invalid JSON format for --source", e);
            }
        }

        private Map<String, List<File>> parseCommaSeparatedInput(String input, CommandSpec commandSpec) {
            if (input.contains("{") || input.contains("}")) {
                throw new ParameterException(
                        commandSpec.commandLine(),
                        "--source expects either JSON (starting with '{' or '[') or comma-separated paths. " +
                                "Input did not start with '{' or '[' so it was parsed as comma-separated, but " +
                                "contains '{' or '}' which are not allowed as paths in hotvect. " +
                                "This likely indicates malformed JSON with outer quotes. " +
                                "Got: \"" + input + "\". " +
                                "Expected format: --source '{\"key\":[\"value\"]}'"
                );
            }

            List<File> files = new ArrayList<>();
            for (String path : input.split(",")) {
                files.add(new File(path.trim()));
            }
            return Collections.singletonMap("default", files);
        }
    }

    @Command(name = "encode", description = "Extract features from source data files and encode it.", mixinStandardHelpOptions = true)
    public static final class EncodeCommand implements Callable<Integer> {
        @Spec private CommandSpec spec;

        @ArgGroup(exclusive = false, multiplicity = "1")
        public EncodingAlgorithmSourceOptions algorithmSource;
        @Mixin public DomainModelJarOptions domainModelJars = new DomainModelJarOptions();
        @Mixin public ExecutionOptions execution = new ExecutionOptions();
        @Mixin public OutputOrderingOptions ordering = new OutputOrderingOptions();
        @Mixin public EncodeInputOptions input = new EncodeInputOptions();
        @Mixin public MetadataOption metadata = new MetadataOption();

        @Option(names = {"--dest-schema-description"}, paramLabel = "DEST_SCHEMA_DESCRIPTION_FILE", description = "The file to which the schema description of the destination file will be written.")
        public File schemaDescriptionFile;

        @Override
        public Integer call() {
            validateOutputOrderingOptions(spec, ordering.ordered, ordering.unordered, ordering.writerNumShards);
            validateEncodeInputOptions(spec, input);
            boolean mappingsMode = input.sourceDestMappingsFile != null;

            Options opts = new Options();
            applyAlgorithmSource(opts, selectedEncodingAlgorithmSource(spec, algorithmSource, domainModelJars.jars));
            applyExecutionOptions(opts, execution);
            if (mappingsMode) {
                opts.sourceDestMappings = readSourceDestMappings(spec, input.sourceDestMappingsFile);
            } else {
                opts.sourceFiles = input.sourceFiles.files;
                opts.destinationFile = input.destinationFile;
            }
            opts.metadataLocation = metadata.metadataLocation;
            applyOutputOrderingOptions(opts, ordering);
            opts.schemaDescriptionFile = schemaDescriptionFile;
            return runTask("encode", opts);
        }
    }

    static void validateEncodeInputOptions(CommandSpec spec, EncodeInputOptions input) {
        boolean mappingsMode = input.sourceDestMappingsFile != null;
        boolean singleSourceMode = input.sourceFiles != null || input.destinationFile != null;
        if (mappingsMode && singleSourceMode) {
            throw new ParameterException(
                    spec.commandLine(),
                    "--source-dest-mappings cannot be combined with --source or --dest."
            );
        }
        if (!mappingsMode && (input.sourceFiles == null || input.destinationFile == null)) {
            throw new ParameterException(
                    spec.commandLine(),
                    "Encode requires either --source together with --dest, or --source-dest-mappings."
            );
        }
    }

    static List<SourceDestMapping> readSourceDestMappings(CommandSpec spec, File mappingsFile) {
        final List<SourceDestMapping> mappings;
        try {
            mappings = OM.readValue(mappingsFile, new TypeReference<>() {});
        } catch (IOException e) {
            throw new ParameterException(
                    spec.commandLine(),
                    "Failed to read --source-dest-mappings from " + mappingsFile + ": " + e.getMessage(),
                    e
            );
        }

        if (mappings == null || mappings.isEmpty()) {
            throw new ParameterException(spec.commandLine(), "--source-dest-mappings must contain at least one mapping.");
        }

        Set<Path> destinations = new HashSet<>();
        for (int index = 0; index < mappings.size(); index++) {
            SourceDestMapping mapping = mappings.get(index);
            if (mapping == null) {
                throw new ParameterException(spec.commandLine(), "Mapping at index " + index + " must be an object.");
            }
            if (mapping.sources() == null || mapping.sources().isEmpty()
                    || mapping.sources().stream().anyMatch(source -> source == null || source.getPath().isBlank())) {
                throw new ParameterException(
                        spec.commandLine(),
                        "Mapping at index " + index + " must contain at least one non-blank source."
                );
            }
            if (mapping.dest() == null || mapping.dest().getPath().isBlank()) {
                throw new ParameterException(spec.commandLine(), "Mapping at index " + index + " must contain dest.");
            }
            Path normalizedDest = mapping.dest().toPath().toAbsolutePath().normalize();
            if (!destinations.add(normalizedDest)) {
                throw new ParameterException(
                        spec.commandLine(),
                        "Duplicate destination in --source-dest-mappings: " + mapping.dest()
                );
            }
        }
        return List.copyOf(mappings);
    }

    @Command(name = "predict", description = "Perform prediction (test) on the source file.", mixinStandardHelpOptions = true)
    public static final class PredictCommand implements Callable<Integer> {
        @Spec private CommandSpec spec;

        @ArgGroup(exclusive = false, multiplicity = "1")
        public ComposedAlgorithmSourceOptions algorithmSource;
        @Mixin public DomainModelJarOptions domainModelJars = new DomainModelJarOptions();
        @Mixin public ExecutionOptions execution = new ExecutionOptions();
        @Mixin public OutputOrderingOptions ordering = new OutputOrderingOptions();
        @Mixin public SourceFilesOption sources = new SourceFilesOption();
        @Mixin public DestinationOption destination = new DestinationOption();
        @Mixin public MetadataOption metadata = new MetadataOption();

        @Option(names = {"--log-features"}, description = "Enable feature logging during prediction for debugging.")
        public boolean logFeatures;

        @Option(
                names = {"--include-feature-store-responses"},
                description = "Include feature store responses in predict output under additional_properties.__feature_store_responses."
        )
        public boolean includeFeatureStoreResponses;

        @Option(names = {"--require-unordered-output"}, hidden = true)
        public boolean requireUnorderedOutput;

        @Override
        public Integer call() {
            validateOutputOrderingOptions(spec, ordering.ordered, ordering.unordered, ordering.writerNumShards);
            Options opts = new Options();
            applyAlgorithmSource(
                    opts,
                    selectedComposedAlgorithmSource(spec, algorithmSource, domainModelJars.jars));
            applyExecutionOptions(opts, execution);
            opts.sourceFiles = sources.sourceFiles.files;
            opts.destinationFile = destination.destinationFile;
            opts.metadataLocation = metadata.metadataLocation;
            applyOutputOrderingOptions(opts, ordering);
            opts.requireUnorderedOutput = requireUnorderedOutput;
            opts.logFeatures = logFeatures;
            opts.includeFeatureStoreResponses = includeFeatureStoreResponses;
            return runTask("predict", opts);
        }
    }

    /** Generator selection shared by the file and Spark runners. */
    public static class OutcomeAlgorithmOptions {
        @Spec CommandSpec spec;
        @ArgGroup(exclusive = false, multiplicity = "1") public EncodingAlgorithmSourceOptions algorithm;
        @Mixin public DomainModelJarOptions domain = new DomainModelJarOptions();

        public OfflineTaskContext open(String task) throws Exception {
            return getOfflineTaskContext(task, options());
        }

        Options options() {
            Options opts = new Options();
            applyAlgorithmSource(opts, selectedEncodingAlgorithmSource(spec, algorithm, domain.jars));
            return opts;
        }
    }

    public static final class RewardOptions {
        @Option(names = "--reward-function", required = true, description = "Fully qualified RewardFunctionFactory class.")
        public String factory;
        @Option(names = "--reward-jar", description = "Algorithm JAR containing the reward factory, when supplied separately.")
        public File jar;
    }

    public abstract static class OutcomeCommand implements Callable<Integer> {
        @Mixin OutcomeAlgorithmOptions algorithm = new OutcomeAlgorithmOptions();
        @Mixin MetadataOption metadata = new MetadataOption();
        @Option(names = "--predictions", required = true) File predictions;
        @Option(names = "--outcomes", required = true, description = "Typed .parquet or .tfrecord file.")
        File outcomes;

        Options options() {
            var opts = algorithm.options();
            opts.metadataLocation = metadata.metadataLocation;
            opts.predictions = predictions;
            opts.outcomes = outcomes;
            return opts;
        }
    }

    @Command(name = "generate-outcome", description = "Generate and save typed outcomes for predicted actions.", mixinStandardHelpOptions = true)
    public static final class GenerateOutcomeCommand extends OutcomeCommand {
        @Mixin SourceFilesOption sources = new SourceFilesOption();
        @Override public Integer call() {
            var opts = options();
            opts.sourceFiles = sources.sourceFiles.files;
            checkArgument(opts.sourceFiles.keySet().equals(Set.of("default")), "Expected one test data source");
            return runTask("generate-outcome", opts);
        }
    }

    @Command(name = "apply-reward", description = "Score saved predictions from a typed outcome file.", mixinStandardHelpOptions = true)
    public static final class ApplyRewardCommand extends OutcomeCommand {
        @Mixin DestinationOption destination = new DestinationOption();
        @Mixin RewardOptions reward = new RewardOptions();
        @Override public Integer call() {
            var opts = options();
            opts.destinationFile = destination.destinationFile;
            opts.rewardFunction = reward.factory;
            opts.rewardJar = reward.jar;
            return runTask("apply-reward", opts);
        }
    }

    @Command(name = "audit", description = "Produce audit output from source file.", mixinStandardHelpOptions = true)
    public static final class AuditCommand implements Callable<Integer> {
        @Spec private CommandSpec spec;

        @ArgGroup(exclusive = false, multiplicity = "1")
        public EncodingAlgorithmSourceOptions algorithmSource;
        @Mixin public DomainModelJarOptions domainModelJars = new DomainModelJarOptions();
        @Mixin public ExecutionOptions execution = new ExecutionOptions();
        @Mixin public OutputOrderingOptions ordering = new OutputOrderingOptions();
        @Mixin public SourceFilesOption sources = new SourceFilesOption();
        @Mixin public DestinationOption destination = new DestinationOption();
        @Mixin public MetadataOption metadata = new MetadataOption();

        @Option(
                names = {"--include-feature-store-responses"},
                description = "Include feature store responses in audit output under additional_properties.__feature_store_responses."
        )
        public boolean includeFeatureStoreResponses;

        @Override
        public Integer call() {
            validateOutputOrderingOptions(spec, ordering.ordered, ordering.unordered, ordering.writerNumShards);
            Options opts = new Options();
            applyAlgorithmSource(opts, selectedEncodingAlgorithmSource(spec, algorithmSource, domainModelJars.jars));
            applyExecutionOptions(opts, execution);
            opts.sourceFiles = sources.sourceFiles.files;
            opts.destinationFile = destination.destinationFile;
            opts.metadataLocation = metadata.metadataLocation;
            applyOutputOrderingOptions(opts, ordering);
            opts.includeFeatureStoreResponses = includeFeatureStoreResponses;
            return runTask("audit", opts);
        }
    }

    @Command(name = "generate-state", description = "Generate legacy state using StateGeneratorFactory.", mixinStandardHelpOptions = true)
    public static final class GenerateStateCommand implements Callable<Integer> {
        @Mixin public AlgorithmJarAndDefinitionOptions algo = new AlgorithmJarAndDefinitionOptions();
        @Mixin public SourceFilesOption sources = new SourceFilesOption();
        @Mixin public DestinationOption destination = new DestinationOption();
        @Mixin public MetadataOption metadata = new MetadataOption();

        @Override
        public Integer call() {
            Options opts = new Options();
            applyAlgorithmSource(opts, new OfflineAlgorithmSource.Direct(
                    algo.algorithmJar, algo.algorithmDefinition, List.of(), algo.additionalJarFiles, null));
            opts.sourceFiles = sources.sourceFiles.files;
            opts.destinationFile = destination.destinationFile;
            opts.metadataLocation = metadata.metadataLocation;
            return runTask("generate-state", opts);
        }
    }

    @Command(name = "generate-snapshot", description = "Generate a complete snapshot from a request (SnapshotGeneratorFactory, or deprecated StateGeneratorFactory).", mixinStandardHelpOptions = true)
    public static final class GenerateSnapshotCommand implements Callable<Integer> {
        @Mixin public AlgorithmJarAndDefinitionOptions algo = new AlgorithmJarAndDefinitionOptions();
        @Mixin public MetadataOption metadata = new MetadataOption();
        @Option(names = "--request", required = true,
                description = "JSON generation request with target time, inputs and destination.")
        public File generationRequest;

        @Override
        public Integer call() throws Exception {
            Options opts = new Options();
            applyAlgorithmSource(
                    opts,
                    new OfflineAlgorithmSource.Direct(
                            algo.algorithmJar,
                            algo.algorithmDefinition,
                            List.of(),
                            algo.additionalJarFiles,
                            null));
            opts.generationRequest = StateGenerationDocument.read(generationRequest);
            opts.sourceFiles = GenerationTask.mountedSourceFiles(opts.generationRequest.sources(), "The file runner");
            opts.destinationFile = opts.generationRequest.destinationDir().toFile();
            opts.metadataLocation = metadata.metadataLocation;
            return runTask("generate-snapshot", opts);
        }
    }

    @Command(name = "generate-patch", description = "Generate a patch using PatchGeneratorFactory.", mixinStandardHelpOptions = true)
    public static final class GeneratePatchCommand implements Callable<Integer> {
        @Mixin public AlgorithmJarAndDefinitionOptions algo = new AlgorithmJarAndDefinitionOptions();
        @Mixin public MetadataOption metadata = new MetadataOption();
        @Option(names = "--request", required = true, description = "JSON patch request with logical base and target times, inputs and destination.")
        public File generationRequest;

        @Override
        public Integer call() throws Exception {
            Options opts = new Options();
            applyAlgorithmSource(opts, new OfflineAlgorithmSource.Direct(
                    algo.algorithmJar, algo.algorithmDefinition, List.of(), algo.additionalJarFiles, null));
            opts.patchGenerationRequest = StateGenerationDocument.readPatch(generationRequest);
            opts.sourceFiles = GenerationTask.mountedSourceFiles(opts.patchGenerationRequest.sources(), "The file runner");
            opts.destinationFile = opts.patchGenerationRequest.destinationDir().toFile();
            opts.metadataLocation = metadata.metadataLocation;
            return runTask("generate-patch", opts);
        }
    }

    @Command(name = "performance-test", description = "Perform a performance test.", mixinStandardHelpOptions = true)
    public static final class PerformanceTestCommand implements Callable<Integer> {
        @Spec private CommandSpec spec;

        @ArgGroup(exclusive = false, multiplicity = "1")
        public ComposedAlgorithmSourceOptions algorithmSource;
        @Mixin public DomainModelJarOptions domainModelJars = new DomainModelJarOptions();
        @Mixin public ExecutionOptions execution = new ExecutionOptions();
        @Mixin public SourceFilesOption sources = new SourceFilesOption();
        @Mixin public MetadataOption metadata = new MetadataOption();

        @Option(
                names = {"--target-rps"},
                description = "Target requests/sec. When set (>0), overrides --target-throughput-fraction.",
                defaultValue = "-1"
        )
        public double targetRps = -1.0;

        @Option(
                names = {"--target-throughput-fraction"},
                description = "Fraction of warmup mean throughput to use as target requests/sec when --target-rps is not set. 0 disables pacing.",
                defaultValue = "0.8"
        )
        public double targetThroughputFraction = 0.8;

        @Option(
                names = {"--workload-mode"},
                description = "Execution workload mode for performance-test. Supported values: realtime, batch. Default: realtime."
        )
        public String workloadMode;

        @Option(
                names = {"--sample-pool-size"},
                description = "Number of decoded requests to keep in the in-memory sample pool before measured repeats. "
                        + "Defaults to min(--samples, 3000) when --samples is set, otherwise 3000.",
                defaultValue = "-1"
        )
        public int samplePoolSize = -1;

        @Override
        public Integer call() {
            Options opts = new Options();
            applyAlgorithmSource(
                    opts,
                    selectedComposedAlgorithmSource(spec, algorithmSource, domainModelJars.jars));
            applyExecutionOptions(opts, execution);
            opts.samplePoolSize = samplePoolSize;
            opts.sourceFiles = sources.sourceFiles.files;
            opts.metadataLocation = metadata.metadataLocation;
            opts.targetRps = targetRps;
            opts.targetThroughputFraction = targetThroughputFraction;
            opts.performanceTestWorkloadMode = workloadMode;
            return runTask("performance-test", opts);
        }
    }

}
