#!/usr/bin/env bash
# Build the offline packages (design §18.3, ADR-0024). Runs in the dev container:
# needs uv, Node.js, curl, zstd, GNU tar and Python 3.15 (for bytecode), and
# internet access for the pinned downloads.
# Output: dist/code-syncer-<version>-linux-<arch>.tar.gz,
# dist/code-syncer-<version>-windows-x86_64.zip (design §18.4; WINDOWS=0 skips it)
# and dist/SHA256SUMS.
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

    # The Windows files (and its service wrapper) never go into the Linux package.
    tar -C packaging/files --exclude=./windows -cf - . | tar -C "$stage" -xf -
    chmod 0755 "$stage/bin/code-syncer" "$stage/install.sh"
    echo "$version" > "$stage/VERSION"
    chmod -R u+rwX,go+rX,go-w "$stage"
    tar --sort=name --mtime="@$epoch" --owner=0 --group=0 --numeric-owner \
        --pax-option=exthdr.name=%d/PaxHeaders/%f,delete=atime,delete=ctime \
        -cf - -C "$work" "$name" | gzip -9n > "$out/$name.tar.gz"
    built+=("$name.tar.gz")
done

if [ "${WINDOWS:-1}" = 1 ]; then
    # Windows (design §18.4): the dependencies as wheels for CPython 3.15 on win_amd64,
    # installed by install.ps1 into a virtual environment of the host's own Python.
    name="code-syncer-$version-windows-x86_64"
    stage="$work/$name"
    echo "==> $name"
    mkdir -p "$stage/wheels" "$stage/bin" "$stage/licenses"
    # pip judges environment markers by the build machine, not by --platform: decide
    # them for Windows first (tzdata, say, is needed there only).
    uv run -q --no-project --with "pip==$PIP_VERSION" python -I - \
        "$work/requirements.txt" "$stage/wheels/requirements.txt" "$PYTHON_VERSION" <<'PY'
import re, sys
from pip._vendor.packaging.markers import Marker
source, target, version = sys.argv[1:]
windows = {
    "sys_platform": "win32", "platform_system": "Windows", "os_name": "nt",
    "platform_machine": "AMD64", "implementation_name": "cpython",
    "platform_python_implementation": "CPython",
    "python_version": ".".join(version.split(".")[:2]), "python_full_version": version,
}
kept, block = [], []
def flush():
    if not block:
        return
    first = block[0]
    if " ; " in first:
        req, marker = first.split(" ; ", 1)
        marker = Marker(marker.rstrip(" \\"))
        # Hosts run any 3.15.x on any Windows release: such a marker counts only when
        # every one of them answers alike.
        unknown = [v for v in ("platform_release", "platform_version") if v in str(marker)]
        if unknown:
            sys.exit(f"cannot decide {', '.join(unknown)} for Windows: {first.strip()}")
        answers = {
            marker.evaluate({**windows, "python_full_version": patch,
                             "implementation_version": patch})
            for patch in (f"{windows['python_version']}.{n}" for n in range(100))
        }
        if len(answers) > 1:
            sys.exit(f"the answer depends on the 3.15 patch release: {first.strip()}")
        if not answers.pop():
            block.clear()
            return
        block[0] = req + " \\"
    kept.extend(block)
    block.clear()
for line in open(source, encoding="utf-8").read().splitlines():
    if line and not line.startswith((" ", "#")):
        flush()
    block.append(line)
flush()
open(target, "w", encoding="utf-8", newline="\n").write("\n".join(kept) + "\n")
PY
    # --no-deps: the list is complete (uv's lock); pip would judge the dependencies'
    # own markers by the build machine again. install.ps1's --require-hashes checks it.
    uv run -q --no-project --with "pip==$PIP_VERSION" python -I -m pip download -q --no-deps \
        --dest "$stage/wheels" --platform win_amd64 --python-version "$py_minor" \
        --implementation cp --only-binary=:all: --require-hashes -r "$stage/wheels/requirements.txt"
    cp "$work"/wheel/*.whl "$stage/wheels/"
    shawl_zip=$(fetch "https://github.com/mtkennerly/shawl/releases/download/v$SHAWL_VERSION/shawl-v$SHAWL_VERSION-win64.zip" "$SHAWL_SHA256")
    shawl_legal=$(fetch "https://github.com/mtkennerly/shawl/releases/download/v$SHAWL_VERSION/shawl-v$SHAWL_VERSION-legal.zip" "$SHAWL_LEGAL_SHA256")
    "$python" -I - "$shawl_zip" "$shawl_legal" "$stage" <<'PY'
import sys, zipfile
binary, legal, stage = sys.argv[1:]
with zipfile.ZipFile(binary) as z:
    open(f"{stage}/bin/shawl.exe", "wb").write(z.read("shawl.exe"))
with zipfile.ZipFile(legal) as z:
    [text] = [n for n in z.namelist() if n.endswith(".txt")]
    open(f"{stage}/licenses/shawl.txt", "wb").write(z.read(text))
PY
    # bin\code-syncer.exe is made by install.ps1, which knows the final paths.
    cp packaging/files/windows/install.ps1 packaging/files/windows/config.example.yaml "$stage/"
    printf '%s\r\n' "$version" > "$stage/VERSION"
    cat > "$stage/licenses/README.txt" <<'NOTE'
shawl.txt  Shawl, the service wrapper, and what it is built from (MIT)
The licenses of the Python packages are in the wheels under wheels\, and once
installed in venv\Lib\site-packages\*.dist-info\.
NOTE
    # Reproducible: entries sorted, times from the last commit.
    "$python" -I - "$work" "$name" "$out/$name.zip" "$epoch" <<'PY'
import os, sys, time, zipfile
work, name, target, epoch = sys.argv[1], sys.argv[2], sys.argv[3], int(sys.argv[4])
stamp = time.gmtime(max(epoch, 315532800))[:6]  # zip cannot go before 1980
files = sorted(
    os.path.relpath(os.path.join(d, f), work)
    for d, _, fs in os.walk(os.path.join(work, name)) for f in fs
)
with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
    for rel in files:
        info = zipfile.ZipInfo(rel.replace(os.sep, "/"), stamp)
        info.compress_type = zipfile.ZIP_DEFLATED
        info.external_attr = 0o644 << 16
        with open(os.path.join(work, rel), "rb") as fh:
            z.writestr(info, fh.read())
PY
    built+=("$name.zip")
fi

cd "$out"
sha256sum "${built[@]}" > SHA256SUMS
cat SHA256SUMS
