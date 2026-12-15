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
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
COPY --from=uv /uv /uvx /usr/local/bin/
# Keep the virtualenv inside the container so the bind-mounted checkout stays clean.
ENV UV_LINK_MODE=copy UV_PROJECT_ENVIRONMENT=/opt/venv UV_PYTHON_DOWNLOADS=never
# Tests run as an ordinary user, as in production: as root the ownership and permission
# tests skip, and Git's ownership check must stay in force (no global safe.directory).
# On Linux hosts pass the checkout owner's IDs so Git trusts the bind-mounted checkout
# and the container can write to it. (Not UID/GID: UID is read-only in bash.)
# /run/sshd is sshd's privilege separation directory; the SSH tests cannot create it.
ARG DEV_UID=1000
ARG DEV_GID=1000
RUN test "$DEV_UID" != 0 || { echo "DEV_UID must not be 0" >&2; exit 1; }; \
    groupadd -o -g "$DEV_GID" dev \
    && useradd -o -m -u "$DEV_UID" -g "$DEV_GID" -s /bin/bash dev \
    && install -d -o dev -g dev /opt/venv \
    && install -d -m 0755 /run/sshd
USER dev
