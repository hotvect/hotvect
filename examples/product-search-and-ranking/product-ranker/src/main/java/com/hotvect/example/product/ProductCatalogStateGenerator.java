package com.hotvect.example.product;

import com.hotvect.api.algodefinition.input.SourceData;
import com.hotvect.api.algodefinition.input.Unpartitioned;
import com.hotvect.api.algodefinition.state.SnapshotGenerator;
import com.hotvect.api.algodefinition.state.SnapshotGenerationRequest;

import java.io.BufferedWriter;
import java.io.IOException;
import java.nio.charset.StandardCharsets;
import java.nio.file.Files;
import java.nio.file.Path;
import java.util.Comparator;
import java.util.LinkedHashMap;
import java.util.List;
import java.util.Map;

final class ProductCatalogStateGenerator implements SnapshotGenerator {
    static final String SOURCE_NAME = "product_catalog";

    @Override
    public Map<String, Object> generate(SnapshotGenerationRequest request) {
        SourceData source = request.sources().get(SOURCE_NAME);
        if (!(source instanceof Unpartitioned catalog)) {
            throw new IllegalArgumentException("Expected static source data " + SOURCE_NAME + " but got " + source);
        }

        List<Path> files = dataFiles(catalog.root());
        if (files.isEmpty()) {
            throw new IllegalArgumentException("No catalog data files found in " + catalog.root());
        }

        Map<String, ProductCatalogJson.Entry> entries = new LinkedHashMap<>();
        for (Path file : files) {
            List<String> lines;
            try {
                lines = Files.readAllLines(file, StandardCharsets.UTF_8);
            } catch (IOException error) {
                throw new IllegalArgumentException("Could not read catalog source: " + file, error);
            }
            for (int index = 0; index < lines.size(); index++) {
                String line = lines.get(index);
                if (line.isBlank()) {
                    throw new IllegalArgumentException(file + " contains a blank row at line " + (index + 1));
                }
                ProductCatalogJson.Entry entry = ProductCatalogJson.decode(line);
                if (entries.putIfAbsent(entry.actionId(), entry) != null) {
                    throw new IllegalArgumentException("Duplicate catalog action_id: " + entry.actionId());
                }
            }
        }

        Path destination = request.destinationDir();
        try {
            Files.createDirectories(destination);
            try (BufferedWriter writer = Files.newBufferedWriter(
                    destination.resolve(ProductCatalogStateFactory.CATALOG_PARAMETER),
                    StandardCharsets.UTF_8
            )) {
                entries.values().stream()
                        .sorted(Comparator.comparing(ProductCatalogJson.Entry::actionId))
                        .forEach(entry -> writeEntry(writer, entry));
            }
        } catch (IOException error) {
            throw new IllegalArgumentException("Could not write product catalog state to " + destination, error);
        }

        Map<String, Object> metadata = new LinkedHashMap<>();
        metadata.put("catalog_size", entries.size());
        metadata.put("source_files", files.size());
        return metadata;
    }

    private static List<Path> dataFiles(Path root) {
        try (var paths = Files.walk(root)) {
            return paths.filter(Files::isRegularFile)
                    .filter(ProductCatalogStateGenerator::isDataFile)
                    .sorted()
                    .toList();
        } catch (IOException error) {
            throw new IllegalArgumentException("Could not scan catalog source: " + root, error);
        }
    }

    private static boolean isDataFile(Path path) {
        String name = path.getFileName().toString();
        return name.endsWith(".jsonl") || name.endsWith(".json") || name.startsWith("part-");
    }

    private static void writeEntry(BufferedWriter writer, ProductCatalogJson.Entry entry) {
        try {
            writer.write(ProductCatalogJson.encode(entry));
            writer.newLine();
        } catch (IOException error) {
            throw new IllegalArgumentException("Could not write catalog entry: " + entry.actionId(), error);
        }
    }
}
