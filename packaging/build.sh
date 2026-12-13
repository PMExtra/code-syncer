#!/usr/bin/env bash
# Build the offline packages (design §18.3, ADR-0024). Runs in the dev container:
# needs uv, Node.js, curl, zstd, GNU tar and Python 3.15 (for bytecode), and
# internet access for the pinned downloads.
# Output: dist/code-syncer-<version>-linux-<arch>.tar.gz and dist/SHA256SUMS.
set -euo pipefail

repo=$(cd "$(dirname "$0")/.." && pwd)
# shellcheck source=packaging/versions.env
. "$repo/packaging/versions.env"
archs=${ARCHS:-"x86_64 aarch64"}
out="$repo/dist"
downloads=${DOWNLOAD_CACHE:-"$repo/.cache/packaging"}
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
mkdir -p "$out" "$downloads"
umask 022  # whatever the caller's umask, nothing in the package is group/world-writable
# Reproducible archives: file times from the last commit.
epoch=${SOURCE_DATE_EPOCH:-$(git -C "$repo" log -1 --format=%ct)}

die() { echo "build.sh: $*" >&2; exit 1; }

# A pinned download, verified against its recorded SHA-256 (kept in a cache).
fetch() {
    local url=$1 sha=$2 file
    file="$downloads/$(basename "$url")"
    if ! echo "$sha  $file" | sha256sum -c --status 2>/dev/null; then
        curl -fsSL --retry 3 -o "$file.part" "$url"
        mv "$file.part" "$file"
        echo "$sha  $file" | sha256sum -c --status || die "checksum mismatch: $url"
    fi
    printf '%s' "$file"
}

cd "$repo"
version=$(uv version --short)
py_minor=${PYTHON_VERSION%.*}
# The bytecode is never checked against the runtime again: the same compiler.
python=$(python3 -I -c 'import sys; print(sys.executable)')
[ "$("$python" -I -c 'import platform; print(platform.python_version())')" = "$PYTHON_VERSION" ] ||
    die "python3 must be $PYTHON_VERSION to precompile bytecode for the bundled runtime"

echo "==> Web interface and wheel"
(cd web && npm ci --no-audit --no-fund --silent && npm run -s build)
uv build --wheel --out-dir "$work/wheel" -q
uv export --frozen --no-dev --extra postgres --no-emit-project --format requirements-txt -q \
    > "$work/requirements.txt"

lfs_license_url="https://raw.githubusercontent.com/git-lfs/git-lfs/v$GIT_LFS_VERSION/LICENSE.md"
lfs_license=$(fetch "$lfs_license_url" "$GIT_LFS_LICENSE_SHA256")

built=()
for arch in $archs; do
    case "$arch" in
        x86_64) lfs_arch=amd64 ;;
        aarch64) lfs_arch=arm64 ;;
        *) die "unknown architecture: $arch" ;;
    esac
    name="code-syncer-$version-linux-$arch"
    stage="$work/$name"
    echo "==> $name"
    py_sha_var="PYTHON_SHA256_$arch"
    lfs_sha_var="GIT_LFS_SHA256_$arch"
    py_full_sha_var="PYTHON_FULL_SHA256_$arch"
    pbs="https://github.com/astral-sh/python-build-standalone/releases/download/$PBS_RELEASE"
    pbs="$pbs/cpython-$PYTHON_VERSION%2B$PBS_RELEASE-$arch-unknown-linux-gnu"
    python_tgz=$(fetch "$pbs-install_only_stripped.tar.gz" "${!py_sha_var}")
    python_full=$(fetch "$pbs-debug-full.tar.zst" "${!py_full_sha_var}")
    lfs_tgz=$(fetch "https://github.com/git-lfs/git-lfs/releases/download/v$GIT_LFS_VERSION/git-lfs-linux-$lfs_arch-v$GIT_LFS_VERSION.tar.gz" "${!lfs_sha_var}")

    mkdir -p "$stage/libexec" "$stage/licenses" "$work/lfs-$arch"
    tar -xzf "$python_tgz" -C "$stage"
    # Not needed by a service: IDLE, Tk, pip's bootstrap, build tooling.
    py_lib="$stage/python/lib/python$py_minor"
    rm -rf "$py_lib"/{idlelib,tkinter,turtledemo,ensurepip} "$py_lib"/lib-dynload/_tkinter.* \
        "$stage"/python/lib/{libtcl,libtk,tcl,tk,itcl,thread}* "$stage/python/lib/pkgconfig" \
        "$stage"/python/bin/{idle,pydoc,pip}* "$stage"/python/bin/python*-config
    site="$stage/python/lib/python$py_minor/site-packages"
    platform=(--python-platform "$arch-$MANYLINUX" --python-version "$py_minor")
    uv pip install -q --no-build --require-hashes --target "$site" "${platform[@]}" \
        -r "$work/requirements.txt"
    uv pip install -q --no-deps --target "$site" "${platform[@]}" "$work"/wheel/*.whl
    rm -rf "${site:?}/bin"  # console scripts point at this build's interpreter
    # pip is not needed to run, and nothing is installed later.
    rm -rf "$site"/pip "$site"/pip-*.dist-info
    # Reproducible: drop what records this build's paths and times (and its RECORD lines).
    for record in "$site"/*.dist-info/RECORD; do
        dist_info=$(dirname "$record")
        rm -f "$dist_info/direct_url.json" "$dist_info/uv_cache.json"
        sed -i -E '/\/(direct_url|uv_cache)\.json,/d' "$record"
    done
    # Hash-based bytecode for the standard library and the packages: valid as long as
    # the sources are, whatever the file times; source paths as installed. One process
    # and a fixed hash seed: marshal's output depends on the interpreter's state.
    env -i PYTHONHASHSEED=0 "$python" -P -s -m compileall -q -j 1 --invalidation-mode unchecked-hash \
        -s "$stage" -p /opt/code-syncer/current "$py_lib" >/dev/null

    tar -xzf "$lfs_tgz" -C "$work/lfs-$arch"
    install -m 0755 "$work/lfs-$arch"/git-lfs-*/git-lfs "$stage/libexec/git-lfs"
    cp "$lfs_license" "$stage/licenses/git-lfs.md"
    mkdir -p "$stage/licenses/python"
    tar --zstd -xf "$python_full" -C "$work/lfs-$arch" python/licenses
    cp "$work/lfs-$arch"/python/licenses/* "$stage/licenses/python/"
    cat > "$stage/licenses/README" <<'NOTE'
python/   CPython and the libraries the python-build-standalone runtime links
          statically (OpenSSL, SQLite, libffi, zlib, ...)
git-lfs.md  git-lfs (MIT)
The licenses of the Python packages are in python/lib/python3.*/site-packages/
*.dist-info/ next to each package.
NOTE

    cp -R packaging/files/. "$stage/"
    chmod 0755 "$stage/bin/code-syncer" "$stage/install.sh"
    echo "$version" > "$stage/VERSION"
    chmod -R u+rwX,go+rX,go-w "$stage"
    tar --sort=name --mtime="@$epoch" --owner=0 --group=0 --numeric-owner \
        --pax-option=exthdr.name=%d/PaxHeaders/%f,delete=atime,delete=ctime \
        -cf - -C "$work" "$name" | gzip -9n > "$out/$name.tar.gz"
    built+=("$name.tar.gz")
done

cd "$out"
sha256sum "${built[@]}" > SHA256SUMS
cat SHA256SUMS
