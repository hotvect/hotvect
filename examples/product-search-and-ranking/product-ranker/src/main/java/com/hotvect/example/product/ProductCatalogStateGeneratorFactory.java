package com.hotvect.example.product;

import com.hotvect.api.algodefinition.AlgorithmDefinition;
import com.hotvect.api.algodefinition.state.SnapshotGenerator;
import com.hotvect.api.algodefinition.state.SnapshotGeneratorFactory;

public final class ProductCatalogStateGeneratorFactory implements SnapshotGeneratorFactory {
    @Override
    public SnapshotGenerator getGenerator(AlgorithmDefinition algorithmDefinition, ClassLoader classLoader) {
        return new ProductCatalogStateGenerator();
    }
}
