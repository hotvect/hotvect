package com.hotvect.example.product;

import com.fasterxml.jackson.databind.JsonNode;
import com.hotvect.api.algodefinition.AlgorithmParameterMetadata;
import com.hotvect.api.algodefinition.state.StateFactory;
import com.hotvect.api.algodefinition.storage.LocalStateStorage;
import com.hotvect.api.data.AvailableAction;
import com.hotvect.api.execution.ExecutionContext;

import java.io.BufferedReader;
import java.io.InputStream;
import java.io.InputStreamReader;
import java.nio.charset.StandardCharsets;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.Optional;

public final class ProductCatalogStateFactory implements StateFactory<ProductCatalogState> {
    static final String CATALOG_PARAMETER = "catalog.jsonl";

    @Override
    public ProductCatalogState create(
            AlgorithmParameterMetadata snapshotMetadata,
            ExecutionContext context,
            Optional<LocalStateStorage> storage,
            Map<String, InputStream> snapshotInputs,
            Optional<JsonNode> hyperparameters) {
        InputStream catalogStream = snapshotInputs.get(CATALOG_PARAMETER);
        if (catalogStream == null) {
            throw new IllegalArgumentException(
                    "Missing " + CATALOG_PARAMETER + "; available parameters: " + snapshotInputs.keySet()
            );
        }
        List<AvailableAction<Product>> products = new ArrayList<>();
        try (BufferedReader reader = new BufferedReader(new InputStreamReader(catalogStream, StandardCharsets.UTF_8))) {
            String line;
            int lineNumber = 0;
            while ((line = reader.readLine()) != null) {
                lineNumber++;
                if (line.isBlank()) {
                    throw new IllegalArgumentException(CATALOG_PARAMETER + " contains a blank row at line " + lineNumber);
                }
                ProductCatalogJson.Entry entry = ProductCatalogJson.decode(line);
                products.add(AvailableAction.of(
                        entry.actionId(),
                        entry.product(),
                        Map.of("action_name", entry.product().title())
                ));
            }
        } catch (Exception error) {
            throw new IllegalArgumentException("Could not load " + CATALOG_PARAMETER, error);
        }
        return new ProductCatalogState(products);
    }
}
