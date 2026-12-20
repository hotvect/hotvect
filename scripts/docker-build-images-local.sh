#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." >/dev/null 2>&1 && pwd)"
cd "${ROOT_DIR}"

export DOCKER_BUILDKIT="${DOCKER_BUILDKIT:-1}"

# Local builds default to CPU wheels to avoid pulling CUDA runtimes.
HOTVECT_TORCH_BACKEND="${HOTVECT_TORCH_BACKEND:-cpu}"

BASE_TAG="${BASE_TAG:-hotvect:base-test}"
TF_TAG="${TF_TAG:-hotvect:tensorflow-test}"
TORCH_TAG="${TORCH_TAG:-hotvect:torch-test}"
TORCH_TF_TAG="${TORCH_TF_TAG:-hotvect:torch-tensorflow-test}"

set -x
docker build --platform linux/amd64 -t "${BASE_TAG}" .
docker build --platform linux/amd64 -f Dockerfile.tensorflow -t "${TF_TAG}" --build-arg "HOTVECT_BASE_IMAGE=${BASE_TAG}" .
docker build --platform linux/amd64 -f Dockerfile.torch -t "${TORCH_TAG}" \
  --build-arg "HOTVECT_BASE_IMAGE=${BASE_TAG}" \
  --build-arg "HOTVECT_TORCH_BACKEND=${HOTVECT_TORCH_BACKEND}" \
  .
docker build --platform linux/amd64 -f Dockerfile.torch-tensorflow -t "${TORCH_TF_TAG}" --build-arg "HOTVECT_BASE_IMAGE=${TORCH_TAG}" .
