package com.hotvect.spark;

import org.apache.hadoop.conf.Configuration;
import org.apache.hadoop.fs.FileContext;
import org.apache.hadoop.fs.FileSystem;
import org.apache.hadoop.fs.Options;
import org.apache.hadoop.fs.Path;
import org.apache.parquet.hadoop.util.HadoopOutputFile;
import org.apache.parquet.io.LocalOutputFile;
import org.apache.parquet.io.OutputFile;

import java.io.IOException;
import java.io.OutputStream;
import java.nio.file.Files;
import java.nio.file.StandardOpenOption;

/** Driver-side staging and publication. Spark reads the original distributed paths. */
final class OutcomeDriverFiles {
    final Path root;
    private final FileSystem hadoop;

    OutcomeDriverFiles(Path root, Configuration conf) throws IOException {
        var uri = root.toUri();
        if (uri.getAuthority() == null && (uri.getScheme() == null || "dbfs".equals(uri.getScheme()))
                && uri.getPath().startsWith("/Volumes/")) {
            // Databricks exposes UC volume files through the driver mount. Raw Hadoop DBFS rejects them.
            this.root = root;
            this.hadoop = null;
        } else {
            var fs = root.getFileSystem(conf);
            this.root = fs.makeQualified(root);
            this.hadoop = "file".equals(fs.getUri().getScheme()) ? null : fs;
        }
    }

    private static java.nio.file.Path local(Path path) {
        return java.nio.file.Path.of(path.toUri().getPath());
    }

    boolean exists() throws IOException {
        return hadoop == null ? Files.exists(local(root)) : hadoop.exists(root);
    }

    void createDirectories(Path dir) throws IOException {
        if (hadoop == null) Files.createDirectories(local(dir));
        else hadoop.mkdirs(dir);
    }

    OutputFile parquet(Path file) throws IOException {
        return hadoop == null ? new LocalOutputFile(local(file)) : HadoopOutputFile.fromPath(file, hadoop.getConf());
    }

    OutputStream create(Path file) throws IOException {
        return hadoop == null ? Files.newOutputStream(local(file), StandardOpenOption.CREATE_NEW, StandardOpenOption.WRITE)
                : hadoop.create(file, false);
    }

    void publish(Path stage) throws IOException {
        if (hadoop == null) Files.move(local(stage), local(root));
        else FileContext.getFileContext(root.toUri(), hadoop.getConf()).rename(stage, root, Options.Rename.NONE);
    }

    void deleteIfExists(Path path) throws IOException {
        if (hadoop == null) Files.deleteIfExists(local(path));
        else hadoop.delete(path, false);
    }
}
