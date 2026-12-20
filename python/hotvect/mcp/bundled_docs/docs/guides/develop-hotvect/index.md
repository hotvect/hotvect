---
title: Release and version Hotvect
description: Keep the Hotvect framework version aligned across Maven, Python, delivery, and lock files
tags: [development, versioning]
difficulty: beginner
estimated_time: 5 minutes
prerequisites:
  - hotvect source checkout
  - Python 3.11–3.13 installed
related_docs:
  - ../../reference/version-compatibility/index.md
related_commands:
  - make bump-version
  - python scripts/check_versions.py
---

# Release and version Hotvect


## Versioning

Hotvect uses semantic versioning. For details consult [Hotvect Versions and Compatibility](../../reference/version-compatibility/index.md).

The Java version is set in `<revision>` in the root `pom.xml`. All Maven modules inherit it.
The same release version is used in `delivery.yaml`, the two Python packages, and `uv.lock`.

From the repository root, use the bump command to update these files together:

```bash
make -C python bump-version VERSION=patch
```

Use `major`, `minor`, `patch`, or an exact `X.Y.Z` for `VERSION`.

To build a Maven snapshot locally, run `mvn clean install -Dchangelist=-SNAPSHOT`.
The flag adds the suffix for that build without editing the POMs.
