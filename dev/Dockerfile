# Development and test environment (README "在容器中开发").
# Versions follow the latest stable / LTS releases; bump them deliberately.
FROM node:26.15.0-trixie-slim AS node
FROM ghcr.io/astral-sh/uv:0.13.15 AS uv

FROM python:3.15.3-trixie
# git-lfs and openssh-server back the LFS and SSH integration tests.
RUN apt-get update \
    && apt-get install -y --no-install-recommends git git-lfs openssh-server openssh-client \
        curl zstd shellcheck \
    && rm -rf /var/lib/apt/lists/*
# The checkout is bind-mounted and may belong to another UID (Linux hosts).
RUN git config --system --add safe.directory '*'
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
COPY --from=uv /uv /uvx /usr/local/bin/
# Keep the virtualenv inside the container so the bind-mounted checkout stays clean.
ENV UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never
