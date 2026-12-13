#!/bin/sh
# Runs in an offline container: install the package and check it serves (design §18.3).
set -eu
tar -xzf "$1" -C /tmp
cd /tmp/code-syncer-*-linux-*
# A hardened root umask must not leave the release unreadable to the service.
(umask 077 && ./install.sh --no-systemd)
# Again, and from the installed release through the "current" link: both keep it intact.
./install.sh --no-systemd >/dev/null
/opt/code-syncer/current/install.sh --no-systemd >/dev/null
if ./install.sh --worker --no-systemd >/dev/null 2>&1; then
    echo "smoke: a server host was turned into a worker host" >&2
    exit 1
fi
# Newer release installed: this older one must refuse to replace it.
ln -sfn releases/999.0.0 /opt/code-syncer/current
if ./install.sh --no-systemd >/dev/null 2>&1; then
    echo "smoke: an older release replaced a newer one" >&2
    exit 1
fi
ln -sfn "releases/$(cat VERSION)" /opt/code-syncer/current
writable=$(find /opt/code-syncer /etc/code-syncer ! -type l -perm /022)
if [ -n "$writable" ]; then
    echo "smoke: group- or world-writable files:" >&2
    echo "$writable" | head >&2
    exit 1
fi
unreadable=$(find /opt/code-syncer ! -type l ! -perm -o+r)
if [ -n "$unreadable" ]; then
    echo "smoke: files the service cannot read:" >&2
    echo "$unreadable" | head >&2
    exit 1
fi
bin=/opt/code-syncer/current/bin/code-syncer
"$bin" --version
PATH="/opt/code-syncer/current/libexec:$PATH" git lfs version
# setpriv execs the service itself (runuser would re-raise the signal it forwards).
setpriv --reuid="$(id -u code-syncer)" --regid="$(id -g code-syncer)" --init-groups \
    "$bin" all-in-one --config /etc/code-syncer/config.yaml \
    > /tmp/server.log 2>&1 &
server=$!
/opt/code-syncer/current/python/bin/python3 -I /smoke/check.py /tmp/server.log || {
    cat /tmp/server.log
    exit 1
}
# systemctl stop sends SIGTERM: the service stops cleanly and soon.
kill -TERM "$server"
status=0
wait "$server" || status=$?
if [ "$status" != 0 ]; then
    echo "smoke: the service exited with $status on SIGTERM" >&2
    tail -20 /tmp/server.log >&2
    exit 1
fi
echo "smoke: stopped cleanly on SIGTERM"
