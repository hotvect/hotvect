package com.hotvect.onlineutils.hotdeploy;

/** An owned feature-extraction graph, prepared without constructing the root model. */
public final class PreparedFeatureExtraction<DEPENDENCY> implements AutoCloseable {
    private final DEPENDENCY dependency;
    private final ClassLoader rootArtifactClassLoader;
    private final RuntimeGraphOwnership ownership;

    PreparedFeatureExtraction(DEPENDENCY dependency, ClassLoader classLoader, RuntimeGraphOwnership ownership) {
        this.dependency = dependency;
        this.rootArtifactClassLoader = classLoader;
        this.ownership = ownership;
    }

    public DEPENDENCY dependency() {
        ownership.requireOpen();
        return dependency;
    }

    public ClassLoader rootArtifactClassLoader() {
        ownership.requireOpen();
        return rootArtifactClassLoader;
    }

    @Override
    public void close() throws Exception {
        ownership.close();
    }
}
