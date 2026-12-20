package com.hotvect.serve;

import java.io.File;
import java.util.ArrayList;
import java.util.Collections;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;
import java.net.URL;
import java.net.URLClassLoader;

import com.hotvect.api.execution.ExecutionContext;
import com.hotvect.api.execution.InputSemantic;
import com.hotvect.onlineutils.experimentmanagement.algodownload.ArtifactUriAlgorithmDownloadClient;
import com.hotvect.onlineutils.serving.FixedCompositionRuntime;

final class LocalRuntimeCatalog implements AutoCloseable {
    private final List<AlgorithmRuntime> runtimes;
    private final Map<String, AlgorithmRuntime> runtimesById;
    private final URLClassLoader domainModelClassLoader;

    private LocalRuntimeCatalog(
            List<AlgorithmRuntime> runtimes,
            Map<String, AlgorithmRuntime> runtimesById,
            URLClassLoader domainModelClassLoader) {
        this.runtimes = runtimes;
        this.runtimesById = runtimesById;
        this.domainModelClassLoader = domainModelClassLoader;
    }

    static LocalRuntimeCatalog create(ServerOptions opts) throws Exception {
        validateMode(opts);
        ArrayList<AlgorithmRuntime> loadedRuntimes = new ArrayList<>();
        URLClassLoader domainModelClassLoader = null;
        try {
            domainModelClassLoader = openDomainModelClassLoader(opts.domainModelJars);
            ClassLoader algorithmParentClassLoader = domainModelClassLoader == null
                    ? Thread.currentThread().getContextClassLoader()
                    : domainModelClassLoader;
            if (!opts.compositions.isEmpty()) {
                for (File composition : opts.compositions) {
                    loadedRuntimes.add(loadComposition(composition, algorithmParentClassLoader));
                }
            } else if (opts.localRuntimeConfig != null) {
                LocalRuntimeConfig config = LocalRuntimeConfig.load(opts.localRuntimeConfig);
                for (LocalRuntimeConfig.RuntimeSpec runtimeSpec : config.runtimes()) {
                    loadedRuntimes.add(loadRuntime(
                            runtimeSpec.algorithmJar(),
                            runtimeSpec.algorithmName(),
                            runtimeSpec.algorithmOverride(),
                            runtimeSpec.parameterPath(),
                            algorithmParentClassLoader));
                }
            } else {
                loadedRuntimes.add(loadRuntime(
                        opts.algorithmJar,
                        opts.algorithmName,
                        opts.algorithmOverride,
                        opts.parameterPath,
                        algorithmParentClassLoader));
            }
            LocalRuntimeCatalog catalog = fromLoadedRuntimes(loadedRuntimes, domainModelClassLoader);
            domainModelClassLoader = null;
            return catalog;
        } catch (Exception | Error failure) {
            closeLoadedRuntimes(loadedRuntimes, failure);
            closeDomainModelClassLoader(domainModelClassLoader, failure);
            throw failure;
        }
    }

    static LocalRuntimeCatalog fromLoadedRuntimes(List<AlgorithmRuntime> loadedRuntimes) {
        return fromLoadedRuntimes(loadedRuntimes, null);
    }

    private static LocalRuntimeCatalog fromLoadedRuntimes(
            List<AlgorithmRuntime> loadedRuntimes,
            URLClassLoader domainModelClassLoader) {
        if (loadedRuntimes == null || loadedRuntimes.isEmpty()) {
            throw new IllegalArgumentException("At least one local runtime is required");
        }
        ArrayList<AlgorithmRuntime> sorted = new ArrayList<>(loadedRuntimes);
        sorted.sort(Comparator.comparing(runtime -> runtime.identity().value()));
        LinkedHashMap<String, AlgorithmRuntime> runtimesById = new LinkedHashMap<>();
        for (AlgorithmRuntime runtime : sorted) {
            String algorithmRuntimeId = runtime.identity().value();
            AlgorithmRuntime previous = runtimesById.put(algorithmRuntimeId, runtime);
            if (previous != null) {
                throw new IllegalArgumentException(
                        "Duplicate local algorithm_runtime_id: " + algorithmRuntimeId);
            }
        }
        return new LocalRuntimeCatalog(
                List.copyOf(sorted),
                Collections.unmodifiableMap(new LinkedHashMap<>(runtimesById)),
                domainModelClassLoader);
    }

    List<AlgorithmRuntime> runtimes() {
        return runtimes;
    }

    AlgorithmRuntime selectOrDefault(String algorithmRuntimeIdOrNull) {
        if (algorithmRuntimeIdOrNull == null || algorithmRuntimeIdOrNull.isBlank()) {
            return runtimes.getFirst();
        }
        AlgorithmRuntime runtime = runtimesById.get(algorithmRuntimeIdOrNull);
        if (runtime != null) {
            return runtime;
        }
        throw new ContractViolationException(
                "Unknown algorithm_runtime_id: " + algorithmRuntimeIdOrNull,
                "Available local runtimes: " + String.join(", ", runtimesById.keySet()));
    }

    @Override
    public void close() {
        try {
            for (AlgorithmRuntime runtime : runtimes.reversed()) {
                runtime.close();
            }
        } finally {
            closeDomainModelClassLoader(domainModelClassLoader, null);
        }
    }

    private static AlgorithmRuntime loadRuntime(
            File algorithmJar,
            String algorithmName,
            File algorithmOverride,
            File parameterPath,
            ClassLoader algorithmParentClassLoader) throws Exception {
        ValidationSupport.requireArgument(
                algorithmJar != null,
                "--algorithm-jar is required");
        ValidationSupport.requireArgument(
                algorithmName != null && !algorithmName.isBlank(),
                "--algorithm-name is required");
        ValidationSupport.requireArgument(
                parameterPath != null,
                "--parameter-path is required");
        ValidationSupport.requireArgument(
                algorithmJar.exists() && algorithmJar.isFile(),
                "--algorithm-jar not found: %s",
                absolutePathOrNull(algorithmJar));
        ValidationSupport.requireArgument(
                parameterPath.exists() && (parameterPath.isFile() || parameterPath.isDirectory()),
                "--parameter-path not found: %s",
                absolutePathOrNull(parameterPath));
        if (algorithmOverride != null) {
            ValidationSupport.requireArgument(
                    algorithmOverride.exists() && algorithmOverride.isFile(),
                    "--algorithm-override not found: %s",
                    algorithmOverride.getAbsolutePath());
        }
        return new AlgorithmRuntime(
                algorithmJar, algorithmName, algorithmOverride, parameterPath, algorithmParentClassLoader);
    }

    private static AlgorithmRuntime loadComposition(File composition, ClassLoader algorithmParentClassLoader) throws Exception {
        ValidationSupport.requireArgument(
                composition.exists() && composition.isFile(),
                "--composition not found: %s",
                composition.getAbsolutePath());
        FixedCompositionRuntime fixed = null;
        try {
            fixed = FixedCompositionRuntime.builder()
                    .composition(composition.toPath())
                    .downloadClient(new ArtifactUriAlgorithmDownloadClient())
                    .algorithmParentClassLoader(algorithmParentClassLoader)
                    .executionContext(ExecutionContext.batch(InputSemantic.OFFLINE))
                    .build();
            return new AlgorithmRuntime(fixed);
        } catch (Exception | Error failure) {
            if (fixed != null) {
                try {
                    fixed.close();
                } catch (RuntimeException closeFailure) {
                    failure.addSuppressed(closeFailure);
                }
            }
            throw failure;
        }
    }

    private static void validateMode(ServerOptions opts) {
        ValidationSupport.requireArgument(opts.compositions.isEmpty() || opts.localRuntimeConfig == null,
                "--composition cannot be combined with --local-runtime-config");
        if (opts.compositions.isEmpty() && opts.localRuntimeConfig == null) {
            return;
        }
        ValidationSupport.requireArgument(
                opts.algorithmJar == null && opts.algorithmName == null
                        && opts.algorithmOverride == null && opts.parameterPath == null,
                "--algorithm-jar, --algorithm-name, --algorithm-override and --parameter-path "
                        + "are only supported in single-runtime mode");
        if (opts.localRuntimeConfig != null) {
            ValidationSupport.requireArgument(
                    opts.localRuntimeConfig.isFile(),
                    "--local-runtime-config not found: %s",
                    opts.localRuntimeConfig.getAbsolutePath());
        }
    }

    private static String absolutePathOrNull(File file) {
        return file == null ? null : file.getAbsolutePath();
    }

    private static URLClassLoader openDomainModelClassLoader(List<File> domainModelJars) throws Exception {
        if (domainModelJars == null || domainModelJars.isEmpty()) {
            return null;
        }
        URL[] urls = new URL[domainModelJars.size()];
        for (int index = 0; index < domainModelJars.size(); index++) {
            File jar = domainModelJars.get(index);
            ValidationSupport.requireArgument(
                    jar != null && jar.isFile(),
                    "--domain-model-jar does not exist or is not a file: %s",
                    absolutePathOrNull(jar));
            urls[index] = jar.toURI().toURL();
        }
        return new URLClassLoader(urls, LocalRuntimeCatalog.class.getClassLoader());
    }

    private static void closeLoadedRuntimes(List<AlgorithmRuntime> loadedRuntimes, Throwable failure) {
        for (AlgorithmRuntime runtime : loadedRuntimes.reversed()) {
            try {
                runtime.close();
            } catch (RuntimeException closeFailure) {
                failure.addSuppressed(closeFailure);
            }
        }
    }

    private static void closeDomainModelClassLoader(URLClassLoader classLoader, Throwable failureOrNull) {
        if (classLoader == null) {
            return;
        }
        try {
            classLoader.close();
        } catch (Exception closeFailure) {
            if (failureOrNull != null) {
                failureOrNull.addSuppressed(closeFailure);
            } else {
                throw new IllegalStateException("Could not close domain-model classloader", closeFailure);
            }
        }
    }
}
