"""Access of the running account to configuration and state (design §18.5, ADR-0028).

A host may switch between the system service, which runs as its own account, and runs
started in a console, by root, an administrator or another account. Files one of them
created may be out of reach for the other. The start-up check names them and points to
``code-syncer repair-permissions``, which hands them back to the service account after
asking.
"""

from __future__ import annotations

import contextlib
import getpass
import logging
import os
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from code_syncer.core.net import ConfigError

log = logging.getLogger(__name__)

IS_WINDOWS = sys.platform == "win32"
SERVICE_USER = "code-syncer"  # the system user install.sh creates
SERVICE_ACCOUNT_WINDOWS = r"NT SERVICE\code-syncer"  # the service install.ps1 registers
MAX_SHOWN = 10
SQLITE_SIDE_FILES = ("-wal", "-shm", "-journal")
# What install.ps1 creates in the data root: the only names the Windows repair resets.
INSTALLED = ("config.yaml", "master_key", "role", "data", "cache", "logs")
TMP_DIR = "tmp"  # the Windows workers' scratch directory in the cache (design §8.10)


class AccessError(ConfigError):
    """The running account cannot reach files it needs; the message says how to fix it."""


@dataclass(frozen=True)
class Problem:
    path: Path
    need: str  # "read" or "write"
    owner: str


@dataclass
class Needs:
    """What a command needs: files to read, files and directories to write, and the
    cache roots whose repositories are looked at one level deep."""

    read: list[Path] = field(default_factory=list)
    write_files: list[Path] = field(default_factory=list)
    write_dirs: list[Path] = field(default_factory=list)
    caches: list[Path] = field(default_factory=list)


def account() -> str:
    """The running account, as shown to the user."""
    try:
        return getpass.getuser()
    except Exception:  # no name for this uid
        return str(os.getuid()) if hasattr(os, "getuid") else "?"


def owner(path: Path) -> str:
    """The owner's name on POSIX; empty on Windows, where access follows the ACL."""
    if sys.platform == "win32":
        return ""
    try:
        uid = path.lstat().st_uid
    except OSError:
        return ""
    import pwd

    try:
        return pwd.getpwuid(uid).pw_name
    except KeyError:
        return str(uid)


def _can_read(path: Path) -> bool:
    if not IS_WINDOWS:
        return os.access(path, os.R_OK)
    try:  # os.access ignores ACLs on Windows: open it
        with open(path, "rb"):
            return True
    except OSError:
        return False


def _can_write_file(path: Path) -> bool:
    if not IS_WINDOWS:
        return os.access(path, os.W_OK)
    try:
        os.close(os.open(path, os.O_RDWR | getattr(os, "O_BINARY", 0)))
        return True
    except OSError:
        return False


def _can_write_dir(path: Path) -> bool:
    if not IS_WINDOWS:
        return os.access(path, os.W_OK | os.X_OK)
    try:  # create and remove a file: what writing there needs
        fd, name = tempfile.mkstemp(prefix=".access-", dir=path)
    except OSError:
        return False
    os.close(fd)
    with contextlib.suppress(OSError):
        os.unlink(name)
    return True


def _present(path: Path) -> bool:
    """Whether the path exists; one that cannot even be looked at counts as present,
    so that the access check names it (Path.exists() says False then)."""
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    except OSError:
        return True
    return True


def _existing(path: Path) -> Path:
    """The path, or its closest existing parent: where it would be created."""
    while not _present(path) and path.parent != path:
        path = path.parent
    return path


def _subdirs(path: Path) -> list[Path]:
    try:
        return sorted(p for p in path.iterdir() if p.is_dir() and not p.is_symlink())
    except OSError:
        return []


def _cache_entries(root: Path) -> Iterator[Path]:
    """What the worker keeps in the cache root, the repositories (``<job>.git``) and
    the scratch directory; anything else there (``lost+found``, another account's
    directory) is not the worker's business. On POSIX also the direct entries of each
    repository: os.access is cheap there, while Windows checks a directory by creating
    a file in it, and its inherited ACLs rarely differ below."""
    for repo in _subdirs(root):
        if not (repo.name.endswith(".git") or repo.name == TMP_DIR):
            continue
        yield repo
        if IS_WINDOWS or repo.name == TMP_DIR:
            continue
        try:
            yield from sorted(repo.iterdir())
        except OSError:
            continue


def check(needs: Needs) -> list[Problem]:
    """What the running account cannot read or write; missing paths are fine as long
    as they can be created."""
    problems: list[Problem] = []

    def add(path: Path, need: str) -> None:
        problems.append(Problem(path, need, owner(path)))

    for path in needs.read:
        if _present(path) and not _can_read(path):
            add(path, "read")
    for path in needs.write_files:
        if _present(path) and not _can_write_file(path):
            add(path, "write")
    dirs = list(needs.write_dirs)
    for root in needs.caches:
        dirs.append(root)
        if root.is_dir():
            for entry in _cache_entries(root):
                if entry.is_symlink():
                    continue
                if entry.is_dir():
                    dirs.append(entry)
                elif not _can_write_file(entry):
                    add(entry, "write")
    seen: set[Path] = set()
    for path in dirs:
        target = _existing(path)
        if target in seen:
            continue
        seen.add(target)
        if not (target.is_dir() and _can_write_dir(target)):
            add(target, "write")
    return problems


def _quoted(path: Path) -> str:
    if IS_WINDOWS:
        return f'"{path}"' if " " in str(path) else str(path)
    import shlex

    return shlex.quote(str(path))


def repair_hint(config_file: Path | None) -> str:
    """Two ways out: hand the files to the service account, or run as an account that
    can reach them; which one fits depends on who failed."""
    config = f" --config {_quoted(config_file)}" if config_file else ""
    repair = f"`code-syncer repair-permissions{config}`"
    if IS_WINDOWS:
        return (
            f"If this is the service: from an elevated PowerShell run {repair}; it lists"
            " the changes and asks first.\nIn a console: run code-syncer elevated"
            " (Run as administrator)."
        )
    return (
        f"If this is the service ({SERVICE_USER}): as root run {repair}; it lists the"
        f" changes and asks first.\nOtherwise: run as {SERVICE_USER}"
        f" (`sudo -u {SERVICE_USER} code-syncer ...`) or as root."
    )


def describe(problems: list[Problem], config_file: Path | None) -> str:
    lines = [f"code-syncer cannot access these files as {account()}:"]
    for problem in problems[:MAX_SHOWN]:
        who = f", owner {problem.owner}" if problem.owner else ""
        lines.append(f"  {problem.path} (needs {problem.need}{who})")
    if len(problems) > MAX_SHOWN:
        lines.append(f"  ... and {len(problems) - MAX_SHOWN} more")
    lines.append(repair_hint(config_file))
    return "\n".join(lines)


def ensure(needs: Needs, config_file: Path | None) -> None:
    """Raise AccessError naming the files the running account cannot reach."""
    problems = check(needs)
    if problems:
        raise AccessError(describe(problems, config_file))


def ensure_readable(path: Path) -> None:
    """The configuration file comes first: everything else is named in it."""
    if _present(path) and not _can_read(path):
        raise AccessError(describe([Problem(path, "read", owner(path))], path))


def warn_if_root_on_foreign_state(data_dir: Path) -> None:
    """Root running in a console leaves files the service account cannot write."""
    if sys.platform == "win32" or os.geteuid() != 0:
        return
    try:
        uid = data_dir.stat().st_uid
    except OSError:
        return
    if uid != 0:
        name = owner(data_dir)
        log.warning(
            "running as root, but %s belongs to %s: files created now will belong to root"
            " and the service may then fail to start. Run as %s (sudo -u %s code-syncer"
            " ...), or run `code-syncer repair-permissions` afterwards.",
            data_dir,
            name,
            name,
            name,
        )


def sqlite_files(database_url: str) -> list[Path]:
    """The SQLite database file and the files SQLite creates beside it."""
    from sqlalchemy.engine import make_url

    url = make_url(database_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        return []
    db = Path(url.database)
    return [db, *(db.with_name(db.name + suffix) for suffix in SQLITE_SIDE_FILES)]


def log_dirs(log_dir: Path) -> list[Path]:
    """The run log directory and its year and month directories."""
    dirs = [log_dir]
    for year in _subdirs(log_dir):
        dirs.append(year)
        dirs.extend(_subdirs(year))
    return dirs


# --- repair --------------------------------------------------------------------------


def is_privileged() -> bool:
    if sys.platform == "win32":
        import ctypes

        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except OSError:
            return False
    return bool(os.geteuid() == 0)


@dataclass
class Action:
    """One kind of change: what it does, the paths it touches and how to apply it."""

    summary: str
    paths: list[Path]
    apply: Callable[[], None]


def _system_dirs() -> set[str]:
    if sys.platform == "win32":
        names = ("SYSTEMROOT", "PROGRAMFILES", "PROGRAMFILES(X86)", "PROGRAMDATA", "PUBLIC")
        dirs = {Path(os.environ[n]) for n in names if os.environ.get(n)}
        dirs |= {Path.home(), Path.home().parent}
    else:
        dirs = {Path(p) for p in ("/bin", "/boot", "/dev", "/etc", "/home", "/lib", "/opt")}
        dirs |= {Path(p) for p in ("/proc", "/root", "/run", "/sbin", "/srv", "/sys", "/tmp")}  # noqa: S108
        dirs |= {Path(p) for p in ("/usr", "/var", "/var/lib", "/var/cache", "/var/log")}
        dirs.add(Path.home())
    return {os.path.normcase(str(d.resolve())) for d in dirs}


def refuse_system_dir(path: Path) -> None:
    """A repair changes a whole tree: never a file system root or a system directory
    (a typo such as ``data_dir: /var/lib``)."""
    resolved = path.resolve()
    if resolved.parent == resolved or os.path.normcase(str(resolved)) in _system_dirs():
        raise ConfigError(f"refusing to change {resolved}: a system directory, not code-syncer's")


def _walk(root: Path) -> Iterator[Path]:
    """The root and everything below it, without following symbolic links."""
    if not _present(root):
        return
    yield root
    if root.is_symlink() or not root.is_dir():
        return
    for top, dirs, files in os.walk(root, followlinks=False):
        for name in dirs + files:
            yield Path(top, name)


def _readable_by(st: os.stat_result, uid: int, groups: Iterable[int]) -> bool:
    if st.st_uid == uid:
        return bool(st.st_mode & stat.S_IRUSR)
    if st.st_gid in set(groups):
        return bool(st.st_mode & stat.S_IRGRP)
    return bool(st.st_mode & stat.S_IROTH)


def _chown_tree(root: Path, uid: int, gid: int) -> None:
    """Change owners through directory handles, never following a symbolic link, so
    that a link swapped in since the plan cannot redirect the change. Hard-linked files
    are left alone (their other names may be anywhere); vanished entries are skipped."""
    if sys.platform == "win32":
        raise NotImplementedError("owners are POSIX")
    try:
        st = os.lstat(root)
    except FileNotFoundError:
        return
    if (st.st_uid, st.st_gid) != (uid, gid) and not (stat.S_ISREG(st.st_mode) and st.st_nlink > 1):
        os.chown(root, uid, gid, follow_symlinks=False)
    if not stat.S_ISDIR(st.st_mode):
        return
    for _top, dirs, files, fd in os.fwalk(root, follow_symlinks=False):
        for name in dirs + files:
            try:
                st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                if (st.st_uid, st.st_gid) == (uid, gid):
                    continue
                if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                    continue
                os.chown(name, uid, gid, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                continue


def posix_plan(user: str, trees: Iterable[Path], readable: Iterable[Path]) -> list[Action]:
    """Linux: the trees (and database files) go to the user and its primary group;
    configuration and secret files the user cannot read become readable by that group.
    Files it can already read, for instance through a group it belongs to, stay as
    they are."""
    if sys.platform == "win32":
        raise NotImplementedError("owners and modes are POSIX")
    import grp
    import pwd

    try:
        entry = pwd.getpwnam(user)
    except KeyError as exc:
        raise ConfigError(f"no such user: {user}") from exc
    uid, gid = entry.pw_uid, entry.pw_gid
    groups = os.getgrouplist(user, gid)
    group = grp.getgrgid(gid).gr_name
    trees = list(dict.fromkeys(trees))
    chown: dict[Path, None] = {}  # a database file may also lie in a tree
    skipped: list[Path] = []
    for root in trees:
        for path in _walk(root):
            try:
                st = path.lstat()
            except FileNotFoundError:
                continue
            if (st.st_uid, st.st_gid) == (uid, gid):
                continue
            if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                skipped.append(path)
            else:
                chown[path] = None
    shared: list[Path] = []
    for path in readable:
        try:
            st = os.stat(path, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode) and not _readable_by(st, uid, groups):
            shared.append(path)
    if skipped:
        log.warning(
            "left alone, hard-linked elsewhere: %s", ", ".join(map(str, skipped[:MAX_SHOWN]))
        )

    def do_chown() -> None:
        for root in trees:
            _chown_tree(root, uid, gid)

    def do_share() -> None:
        for path in shared:
            # Through a handle on the file itself: a link swapped in since the plan
            # makes the open fail instead of redirecting the change.
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            except FileNotFoundError:
                continue
            try:
                st = os.fstat(fd)
                if stat.S_ISREG(st.st_mode):
                    os.fchown(fd, -1, gid)
                    os.fchmod(fd, stat.S_IMODE(st.st_mode) | stat.S_IRGRP)
            finally:
                os.close(fd)

    actions = []
    if chown:
        actions.append(Action(f"give to {user}:{group}", list(chown), do_chown))
    if shared:
        actions.append(Action(f"change the group to {group} and add group read", shared, do_share))
    return actions


ICACLS = Path(os.environ.get("SYSTEMROOT", r"C:\Windows")) / "System32" / "icacls.exe"


def _icacls(*args: str) -> None:
    """Without /C: with it icacls skips files it cannot change and still exits 0."""
    done = subprocess.run(
        [str(ICACLS), *args], capture_output=True, text=True, errors="replace", check=False
    )
    if done.returncode != 0:
        raise OSError(f"icacls {' '.join(args)}: {(done.stdout + done.stderr).strip()}")


def windows_account_exists(name: str) -> bool:
    """Whether Windows knows the account (a service's virtual account exists only
    while the service is registered)."""
    if sys.platform != "win32":
        return False
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    sid_size, domain_size, use = wintypes.DWORD(0), wintypes.DWORD(0), wintypes.DWORD(0)
    advapi32.LookupAccountNameW(
        None,
        name,
        None,
        ctypes.byref(sid_size),
        None,
        ctypes.byref(domain_size),
        ctypes.byref(use),
    )
    # Asked for the sizes only: a known account fails with "insufficient buffer".
    return ctypes.get_last_error() == 122  # ERROR_INSUFFICIENT_BUFFER


def _under(path: Path, root: Path) -> bool:
    return path == root or root in path.parents


def _is_link(path: Path) -> bool:
    return path.is_symlink() or path.is_junction()


def links_in(paths: Iterable[Path]) -> list[Path]:
    """Symbolic links and junctions at or below the paths: icacls /T follows them."""
    found: list[Path] = []
    for path in paths:
        if _is_link(path):
            found.append(path)
            continue
        if not path.is_dir():
            continue
        for top, dirs, files in os.walk(path, followlinks=False):
            for name in dirs + files:
                if _is_link(Path(top, name)):
                    found.append(Path(top, name))
            dirs[:] = [d for d in dirs if not _is_link(Path(top, d))]
    return found


def windows_plan(
    user: str, root: Path, trees: Iterable[Path], files: Iterable[Path] = ()
) -> list[Action]:
    """Windows: what install.ps1 created in the data root, the contents of configured
    directories elsewhere and database files elsewhere inherit their ACLs again; then
    the account reads the root and writes the state directories again (resetting
    drops the grants install.ps1 put on them). Directories outside the root keep their
    own ACL. Links in these trees are refused: icacls /T would follow them."""
    refuse_system_dir(root)
    if not root.is_dir():
        return []
    trees = [t for t in trees if t.is_dir()]
    installed = [root / name for name in INSTALLED]

    def covered(path: Path) -> bool:
        return any(_under(path, entry) for entry in installed)

    # Configured directories install.ps1 did not create, outside the root or not:
    # their contents are reset, the directory keeps its own ACL.
    outside = [t for t in trees if t != root and not covered(t)]
    databases = [f for f in files if f.is_file() and not covered(f)]
    resets = [root / name for name in INSTALLED if _present(root / name)]
    resets += [child for tree in outside for child in sorted(tree.iterdir())]
    resets += databases
    links = links_in(resets)
    if links:
        shown = "\n  ".join(map(str, links[:MAX_SHOWN]))
        raise ConfigError(
            f"links in code-syncer's files, which a reset would follow:\n  {shown}\n"
            "remove them, or fix the ACLs by hand"
        )
    writable = [root / name for name in ("data", "cache", "logs")] + trees
    dirs = sorted({d for d in writable if d.is_dir()})

    def reset() -> None:
        if links_in(resets):  # made since the plan
            raise OSError("links appeared in code-syncer's files; nothing was reset")
        for path in resets:
            args = [str(path), "/reset", "/Q"]
            if path.is_dir():
                args.insert(1, "/T")
            _icacls(*args)

    def grant() -> None:
        _icacls(str(root), "/grant", f"{user}:(OI)(CI)RX", "/Q")
        for path in dirs:
            _icacls(str(path), "/grant", f"{user}:(OI)(CI)M", "/Q")
        for path in databases:
            _icacls(str(path), "/grant", f"{user}:M", "/Q")

    actions = []
    if resets:
        actions.append(Action("inherit ACLs again (as installed)", resets, reset))
    targets = [root, *dirs, *databases]
    actions.append(Action(f"let {user} read {root} and write its state", targets, grant))
    return actions


def show(actions: list[Action]) -> str:
    lines = []
    for action in actions:
        lines.append(f"- {action.summary}: {len(action.paths)} path(s)")
        lines.extend(f"    {p}" for p in action.paths[:MAX_SHOWN])
        if len(action.paths) > MAX_SHOWN:
            lines.append(f"    ... and {len(action.paths) - MAX_SHOWN} more")
    return "\n".join(lines)
