# A current distribution with git and OpenSSH from the OS packages (design §18.3).
FROM debian:13-slim
RUN apt-get update && apt-get install -y --no-install-recommends git openssh-client \
    && rm -rf /var/lib/apt/lists/*
