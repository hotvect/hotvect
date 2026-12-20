---
title: Hotvect reference
description: Exact command, API, configuration, schema, compatibility, and troubleshooting contracts
tags: [reference, cli, java, configuration]
---

# Hotvect reference

Reference pages describe exact interfaces and supported fields. Start with [Concepts](../concepts/index.md) when you
need the mental model, the [system map](../components/index.md) when you need component and ownership boundaries, or
[Build and run](../guides/index.md) when you need an implementation or execution procedure.

<div class="grid cards" markdown>

-   **Glossary**

    Concise definitions of algorithm shapes, artifacts, identities, lifecycle stages, and runtime terms.

    [Open the glossary](glossary/index.md){ .hv-btn }

-   **Command-line interfaces**

    Canonical `hv` namespaces, compatibility commands, flags, outputs, and remote-execution behavior.

    [Open CLI reference](cli/index.md){ .hv-btn }

-   **Java API**

    Public modules, algorithm shapes, factories, instances, execution context, data contracts, and Javadocs.

    [Open Java API map](java-api/index.md){ .hv-btn }

-   **Ranking and prediction contracts**

    Exact request/response ordering, stable action identity, adapters, tie-breaking, metadata precedence, and JSON
    output shapes.

    [Open ranking contracts](ranking-and-prediction-contracts/index.md){ .hv-btn }

-   **Python EMS client**

    Typed read and mutation methods for a configured Experiment Management Service, with explicit authorization
    boundaries.

    [Open Python EMS client](python-ems-client/index.md){ .hv-btn }

-   **EMS server API**

    The complete static OpenAPI endpoint and schema reference exported from the standalone EMS service.

    [Open EMS server API](ems-server-api/index.md){ .hv-btn }

-   **Algorithm definition**

    Definition fields, override semantics, runtime settings, worker configuration, and dependency overrides.

    [Open definition contract](algorithm-definition/index.md){ .hv-btn }

-   **Configuration**

    User-level CLI configuration and environment variables.

    [Open configuration reference](config/index.md){ .hv-btn }

-   **Compatibility**

    Framework, algorithm package, parameter package, Java, and training-image compatibility boundaries.

    [Open compatibility reference](version-compatibility/index.md){ .hv-btn }

-   **Generated transformer backends**

    CatBoost, TensorFlow, and ONNX feature types, encoder/inference pairing, runtime settings, and custom-backend extension
    points.

    [Open backend reference](generated-transformer-backends/index.md){ .hv-btn }

-   **ONNX scoring**

    Model spec, inference settings, native model loading, and scorer ownership.

    [Open ONNX reference](onnx/index.md){ .hv-btn }

</div>

## Find an answer

- Start with [FAQ](faq/index.md) for recurring setup, data, artifact, caching, and composition questions.
- Use [Troubleshooting](troubleshooting/index.md) for concrete failure signals and log locations.
- Use `hv docs search "<question>"` to search the documentation bundled with the installed runtime.
