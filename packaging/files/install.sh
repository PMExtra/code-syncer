#!/bin/sh
# Install or upgrade Code Syncer from this offline package (design §18.1).
# Safe to run again: existing configuration and keys are never overwritten.
set -eu
umask 022  # a hardened root umask would leave the release unreadable to the service

usage() {
    cat <<'USAGE'
Usage: ./install.sh [--worker | --server] [--no-systemd]

  --worker      a standalone Worker host: no master key is created (Workers
                never hold the master key); remembered for later upgrades
  --server      a Server or all-in-one host (the default on a first install)
  --no-systemd  do not install the systemd units
USAGE
}

role=""
systemd=1
for arg in "$@"; do
    case "$arg" in
        --worker) role=worker ;;
        --server) role=server ;;
        --no-systemd) systemd=0 ;;
        -h | --help) usage; exit 0 ;;
        *) usage >&2; exit 2 ;;
    esac
done

die() { echo "install.sh: $*" >&2; exit 1; }
[ "$(id -u)" = 0 ] || die "run as root"

base=/opt/code-syncer
etc=/etc/code-syncer
user=code-syncer
# The package's real location: run through /opt/code-syncer/current, it is the
# installed release itself.
here=$(cd "$(dirname "$0")" && pwd -P)
version=$(cat "$here/VERSION")
dest="$base/releases/$version"

# The host's role is chosen once and kept: an upgrade that forgets --worker must not
# create a master key on a Worker host.
if [ -f "$etc/role" ]; then
    kept=$(cat "$etc/role")
    case "$kept" in
        server | worker) ;;
        *) die "$etc/role must contain 'server' or 'worker', not '$kept'" ;;
    esac
    if [ -n "$role" ] && [ "$role" != "$kept" ]; then
        die "this host is a '$kept' host ($etc/role); change that file to switch roles"
    fi
    role=$kept
fi
role=${role:-server}
if [ "$role" = worker ] && [ -e "$etc/master_key" ]; then
    die "a Worker host must not hold the master key: move $etc/master_key off this host"
fi

"$here/python/bin/python3" -I -B -c 'import code_syncer' ||
    die "the bundled Python does not run on this host (glibc >= 2.28 required)"

# Migrations only go forward: an older release cannot run on the upgraded database.
# Versions compare as PEP 440 orders them (0.2.0.dev1 < 0.2.0rc1 < 0.2.0 < 0.2.0.post1).
if [ -L "$base/current" ]; then
    installed=$(basename "$(readlink "$base/current")")
    "$here/python/bin/python3" -I -B - "$installed" "$version" <<'PY' ||
import math, re, sys
def key(v):
    m = re.fullmatch(r"(\d+(?:\.\d+)*)(?:(a|b|rc)(\d+))?(?:\.post(\d+))?(?:\.dev(\d+))?", v)
    if m is None:
        sys.exit(f"unrecognised version: {v}")
    release = [int(x) for x in m[1].split(".")]
    while release and release[-1] == 0:
        release.pop()
    phase = ["a", "b", "rc"].index(m[2]) if m[2] else (-1 if m[5] and not m[4] else 3)
    return (release, phase, int(m[3] or 0), int(m[4] or -1), int(m[5]) if m[5] else math.inf)
sys.exit(key(sys.argv[2]) < key(sys.argv[1]))
PY
        die "$installed is installed; downgrading to $version is not supported"
fi

# The release: copied, made root-owned and not writable by others, then swapped in.
mkdir -p "$base/releases"
if [ "$here" != "$(readlink -f "$dest" 2>/dev/null || true)" ]; then
    rm -rf "$dest.new" "$dest.old"
    cp -R "$here" "$dest.new"
    chown -R root:root "$dest.new"
    chmod -R u+rwX,go+rX,go-w "$dest.new"
    if [ -e "$dest" ]; then
        mv "$dest" "$dest.old"  # a service running this version keeps its open files
    fi
    mv "$dest.new" "$dest"
    rm -rf "$dest.old"
fi
ln -sfn "releases/$version" "$base/current.new"
mv -T "$base/current.new" "$base/current"
python="$dest/python/bin/python3"

# The service account, with a group of the same name.
if ! getent group "$user" >/dev/null; then
    groupadd --system "$user"
fi
if ! id "$user" >/dev/null 2>&1; then
    nologin=$(command -v nologin || echo /bin/false)
    useradd --system --gid "$user" --home-dir /var/lib/code-syncer --no-create-home \
        --shell "$nologin" "$user"
fi
# An existing account must still read the configuration without systemd's Group=.
if ! id -nG "$user" | tr ' ' '\n' | grep -qx "$user"; then
    usermod -a -G "$user" "$user"
fi

# Configuration and secrets: created once, never overwritten.
if [ ! -d "$etc" ]; then
    install -d -m 0750 -o root -g "$user" "$etc"
fi
if [ ! -e "$etc/role" ]; then
    echo "$role" > "$etc/role"
    chmod 0644 "$etc/role"
fi
if [ ! -e "$etc/config.yaml" ]; then
    install -m 0640 -o root -g "$user" "$dest/config.example.yaml" "$etc/config.yaml"
    echo "created $etc/config.yaml"
fi
if [ "$role" = server ] && [ ! -e "$etc/master_key" ]; then
    (
        umask 077
        "$python" -I -c 'import base64, os; print(base64.b64encode(os.urandom(32)).decode())' \
            > "$etc/master_key.new"
    )
    chown root:"$user" "$etc/master_key.new"
    chmod 0640 "$etc/master_key.new"
    mv "$etc/master_key.new" "$etc/master_key"
    echo "created $etc/master_key (back it up: without it, stored credentials are lost)"
fi
# What the units' StateDirectory / CacheDirectory provide, for hosts without systemd.
if [ "$role" = server ]; then
    install -d -m 0750 -o "$user" -g "$user" /var/lib/code-syncer
else
    install -d -m 0750 -o "$user" -g "$user" /var/cache/code-syncer
fi

if [ "$systemd" = 1 ]; then
    if [ -d /run/systemd/system ]; then
        install -m 0644 "$dest"/systemd/*.service /etc/systemd/system/
        systemctl daemon-reload
        echo "installed systemd units (not enabled)"
    else
        echo "systemd is not running here: units not installed (see $dest/systemd)"
    fi
fi

if [ "$role" = server ]; then
    start="systemctl enable --now code-syncer-all-in-one   (or code-syncer-server)"
else
    start="systemctl enable --now code-syncer-worker"
fi
cat <<EOF
Code Syncer $version installed in $dest ($role host).
Next steps:
  - edit $etc/config.yaml (design §17)
  - install git >= 2.32 and the OpenSSH client from the OS packages on Worker hosts
  - $start
After an upgrade, restart the running service; migrations run on start.
EOF
