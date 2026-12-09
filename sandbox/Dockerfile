# syntax=docker/dockerfile:1
# Build with the repo root as context:  docker build -f sandbox/Dockerfile --build-arg BASE_IMAGE=... .
ARG BASE_IMAGE=ubuntu:latest
FROM ${BASE_IMAGE}

ARG UID=1000
ARG GID=1000

# Tools the model's Python session and shell-outs can use; python3 + venv for the runner.
RUN \
  if command -v apt-get >/dev/null 2>&1; then \
    DEBIAN_FRONTEND=noninteractive apt-get update -qq && \
    DEBIAN_FRONTEND=noninteractive apt-get install -y -qq \
      coreutils grep sed patch bash ripgrep python3 python3-venv curl git ca-certificates && \
    rm -rf /var/lib/apt/lists/*; \
  elif command -v apk >/dev/null 2>&1; then \
    apk add --no-cache coreutils grep sed patch bash ripgrep python3 py3-virtualenv curl git ca-certificates; \
  else \
    echo "unsupported base image: no apt-get or apk" >&2; exit 1; \
  fi

# ipython runs in a venv (PEP 668 blocks system pip); the runner itself needs nothing else.
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir ipython

COPY runner/ /opt/runwild/

# Same UID/GID as the host user so files in the mounted workspace keep their ownership.
RUN groupadd -g ${GID} sandbox 2>/dev/null || true && \
    useradd -m -u ${UID} -g ${GID} -s /bin/bash sandbox 2>/dev/null || true

ENV PYTHONPATH=/opt/runwild PYTHONUNBUFFERED=1
CMD ["sleep", "infinity"]
