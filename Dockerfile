FROM eclipse-temurin:21-jdk AS jdk
FROM ghcr.io/astral-sh/uv:0.13.15 AS uv-tools
FROM python:3.11-slim-bookworm

ENV PYTHONUNBUFFERED=1

ARG S5CMD_VERSION=2.3.0

# Copy JDK 21 into the image (avoid distro package availability issues).
COPY --from=jdk /opt/java/openjdk /opt/java/openjdk
COPY --from=uv-tools /uv /usr/local/bin/uv
ENV JAVA_HOME=/opt/java/openjdk
ENV PATH="$JAVA_HOME/bin:$PATH"

RUN apt-get update && \
    apt-get install -y \
    build-essential \
    ca-certificates \
    curl \
    git && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

RUN set -eux; \
    arch="$(dpkg --print-architecture)"; \
    case "$arch" in \
        amd64) s5cmd_arch="64bit" ;; \
        arm64) s5cmd_arch="arm64" ;; \
        *) echo "Unsupported architecture for s5cmd: $arch" >&2; exit 1 ;; \
    esac; \
    archive="s5cmd_${S5CMD_VERSION}_Linux-${s5cmd_arch}.tar.gz"; \
    tmp_dir="$(mktemp -d)"; \
    curl -fsSL "https://github.com/peak/s5cmd/releases/download/v${S5CMD_VERSION}/${archive}" -o "${tmp_dir}/${archive}"; \
    curl -fsSL "https://github.com/peak/s5cmd/releases/download/v${S5CMD_VERSION}/s5cmd_checksums.txt" -o "${tmp_dir}/s5cmd_checksums.txt"; \
    cd "$tmp_dir"; \
    grep "  ${archive}$" s5cmd_checksums.txt > s5cmd_checksum.txt; \
    sha256sum -c s5cmd_checksum.txt; \
    tar -xzf "$archive" -C /usr/local/bin s5cmd; \
    chmod +x /usr/local/bin/s5cmd; \
    cd /; \
    rm -rf "$tmp_dir"; \
    s5cmd version

RUN mkdir /opt/hotvect
COPY python /opt/hotvect
WORKDIR /opt/hotvect
RUN uv sync --locked --no-dev --extra sagemaker
ENV PATH="/opt/hotvect/.venv/bin:$PATH"

ENTRYPOINT ["sagemaker-entrypoint"]
