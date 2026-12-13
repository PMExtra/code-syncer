#!/usr/bin/env bash
# Install each offline package in offline containers and check it serves
# (design §18.3). Runs on a Docker host; other architectures run emulated.
# Usage: packaging/smoke.sh [dist-dir]
#        packaging/smoke.sh --image <image>   (the container image instead)
set -euo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)
if [ "${1:-}" = "--image" ]; then
    image=${2:?usage: smoke.sh --image <image>}
    echo "==> $image"
    docker run --rm --network none -v "$repo/packaging/smoke:/smoke:ro" --entrypoint sh \
        "$image" -c '
            set -eu
            git --version && git lfs version && ssh -V
            python -c "import base64, os; print(base64.b64encode(os.urandom(32)).decode())" \
                > /tmp/master_key
            CODE_SYNCER_MASTER_KEY_FILE=/tmp/master_key \
                code-syncer all-in-one --data-dir /data --host 0.0.0.0 > /tmp/server.log 2>&1 &
            python /smoke/check.py /tmp/server.log || { cat /tmp/server.log; exit 1; }
        '
    echo "==> ok"
    exit 0
fi
dist=$(cd "${1:-$repo/dist}" && pwd)
status=0
for package in "$dist"/code-syncer-*-linux-*.tar.gz; do
    arch=${package##*-linux-}
    arch=${arch%.tar.gz}
    case "$arch" in
        x86_64) platform=linux/amd64 ;;
        aarch64) platform=linux/arm64 ;;
        *) echo "unknown architecture in $package" >&2; exit 1 ;;
    esac
    for distro in rocky8 debian13; do
        image="code-syncer-smoke-$distro:$arch"
        docker build -q --platform "$platform" -t "$image" \
            -f "$repo/packaging/smoke/$distro.Dockerfile" "$repo/packaging/smoke" >/dev/null
        echo "==> $(basename "$package") on $distro"
        if docker run --rm --platform "$platform" --network none \
            -v "$package:/package.tar.gz:ro" -v "$repo/packaging/smoke:/smoke:ro" \
            "$image" sh /smoke/inside.sh /package.tar.gz; then
            echo "==> ok"
        else
            echo "==> FAILED"
            status=1
        fi
    done
done
exit $status
