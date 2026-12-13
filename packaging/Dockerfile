# Code Syncer container image (design §18.2, ADR-0024).
# Build from the repository root: docker build -f packaging/Dockerfile -t code-syncer .

# The Web interface does not depend on the target architecture: build it natively.
# Base images by tag and digest: rebuilding gives the same bases until updated here.
FROM --platform=$BUILDPLATFORM node:26-slim@sha256:d1bc497dd8ceb2b022365a924f667bca16d1cfe64079911ede70f426a8346818 AS web
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN mkdir -p ../src/code_syncer/server && npm run -s build

FROM ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 AS uv

FROM python:3.15-slim-trixie@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d AS build
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /src
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
COPY --from=web /src/src/code_syncer/server/static ./src/code_syncer/server/static
RUN uv export --frozen --no-dev --extra postgres --no-emit-project \
        --format requirements-txt -q > /tmp/requirements.txt \
    && uv venv -q /opt/code-syncer \
    && uv pip install -q --python /opt/code-syncer/bin/python --no-build --require-hashes \
        -r /tmp/requirements.txt \
    && uv build -q --wheel --out-dir /tmp/wheel \
    && uv pip install -q --python /opt/code-syncer/bin/python --no-deps /tmp/wheel/*.whl \
    && /opt/code-syncer/bin/python -m compileall -q /opt/code-syncer/lib

FROM python:3.15-slim-trixie@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d
RUN apt-get update \
    && apt-get install -y --no-install-recommends git git-lfs openssh-client ca-certificates tini \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --system --uid 10001 --user-group --home-dir /data --no-create-home code-syncer \
    && install -d -m 0750 -o 10001 -g 10001 /data
COPY --from=build /opt/code-syncer /opt/code-syncer
ENV PATH=/opt/code-syncer/bin:$PATH
USER 10001
VOLUME /data
EXPOSE 8080
# The Server's address inside the container; set it for another port or native TLS
# (certificate not checked: this only asks whether the process answers).
ENV HEALTHCHECK_URL=http://127.0.0.1:8080/healthz
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s \
    CMD ["python", "-c", "import os, ssl, urllib.request; urllib.request.urlopen(os.environ['HEALTHCHECK_URL'], timeout=4, context=ssl._create_unverified_context())"]
# tini reaps the git helpers a stopped run leaves behind and forwards SIGTERM, which
# stops a Worker cleanly (design §9.3); allow it the time: docker stop --time 60.
ENTRYPOINT ["tini", "--", "code-syncer"]
CMD ["all-in-one", "--data-dir", "/data", "--host", "0.0.0.0"]
