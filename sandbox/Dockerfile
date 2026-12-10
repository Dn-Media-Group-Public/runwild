# syntax=docker/dockerfile:1
# Build with the repo root as context:  docker build -f sandbox/Dockerfile --build-arg BASE_IMAGE=... .
ARG BASE_IMAGE=ubuntu:latest
FROM ${BASE_IMAGE}

ARG UID=10001
ARG GID=10001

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

# Fixed sandbox user (tier 1 / NFS); other tiers run as --user host uid:gid or 0:0 with no passwd entry.
RUN groupadd -g ${GID} sandbox 2>/dev/null || true && \
    useradd -m -u ${UID} -g ${GID} -s /bin/bash sandbox 2>/dev/null || true

# Workspace venv (created by the runner): always first on PATH, also for login shells / bashrc.
RUN printf '%s\n' \
  '[ -d /workspace/.runwild/venv/bin ] && case ":$PATH:" in ":/workspace/.runwild/venv/bin:"*) ;; *) export VIRTUAL_ENV=/workspace/.runwild/venv PATH=/workspace/.runwild/venv/bin:$PATH;; esac' \
  > /etc/profile.d/runwild-venv.sh && \
  for rc in /etc/bash.bashrc /etc/bash/bashrc; do \
    [ -f $rc ] && echo '. /etc/profile.d/runwild-venv.sh' >> $rc; done; true

ENV PYTHONPATH=/opt/runwild PYTHONUNBUFFERED=1 \
    VIRTUAL_ENV=/workspace/.runwild/venv PATH=/workspace/.runwild/venv/bin:$PATH
CMD ["sleep", "infinity"]
