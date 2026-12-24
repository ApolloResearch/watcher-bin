# Build from the SDK directory: docker build -f examples/litellm/Dockerfile .
ARG PYTHON_IMAGE=python:3.12-slim
FROM ghcr.io/astral-sh/uv:0.13.17@sha256:8378047194bd6f361220fb1a9af9cebb3f348ae967f2c7d5997d47fc3dd64fe9 AS uv
FROM ${PYTHON_IMAGE}
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 openssl && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml README.md LICENSE THIRD_PARTY_LICENSES.md /build/sdk/
COPY src /build/sdk/src
COPY examples/litellm/pyproject.toml examples/litellm/uv.lock examples/litellm/README.md /build/sdk/examples/litellm/
COPY examples/litellm/src /build/sdk/examples/litellm/src
RUN uv export --directory /build/sdk/examples/litellm --frozen --no-dev --no-emit-project \
      --no-emit-package watcher-sdk --output-file /tmp/requirements.lock.txt \
    && uv pip install --system --require-hashes --no-deps -r /tmp/requirements.lock.txt \
    && uv pip install --system --no-deps /build/sdk /build/sdk/examples/litellm \
    && uv pip check --system
# Generate and cache Prisma as part of the image. The generated client embeds
# the engine path, so both build and runtime must use a shared non-root path.
ENV PRISMA_BINARY_CACHE_DIR=/opt/prisma/binaries PRISMA_NODEENV_CACHE_DIR=/opt/prisma/nodeenv
RUN python -c 'from importlib.util import find_spec; from pathlib import Path; import subprocess; spec = find_spec("litellm"); subprocess.run(["prisma", "generate", "--schema", str(Path(spec.origin).parent / "proxy/schema.prisma")], check=True)' \
    && chmod -R a+rX /opt/prisma \
    && groupadd --gid 1000 watcher \
    && useradd --uid 1000 --gid 1000 --no-create-home --home-dir /tmp watcher
ENV DISABLE_SCHEMA_UPDATE=true PYTHONDONTWRITEBYTECODE=1 HOME=/tmp
# check=skip=SecretsUsedInArgOrEnv
ENV GITHUB_COPILOT_TOKEN_DIR=/tmp/github-copilot
USER 1000:1000
CMD ["uvicorn", "watcher_litellm.copilot:app", "--host", "0.0.0.0", "--port", "4000", "--workers", "1"]
