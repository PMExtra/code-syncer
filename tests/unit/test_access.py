"""Access when switching between the service and direct runs (REQ-NFR-01, ADR-0028,
design §18.5)."""

from __future__ import annotations

import io
import logging
import os
import subprocess
import sys
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from code_syncer import access, cli
from code_syncer.access import Action, Needs
from code_syncer.core.net import ConfigError

Deny = Callable[[Path, str], None]

IS_WINDOWS = sys.platform == "win32"


@pytest.fixture
def deny() -> Iterator[Deny]:
    """Take read or write access to a path away from the running account."""
    undo: list[Path] = []

    def take(path: Path, what: str) -> None:
        if IS_WINDOWS:
            from code_syncer.worker.git import ICACLS, _current_sid

            rights = {"read": "(R)", "write": "(WD,AD)", "enter": "(OI)(CI)(R)"}[what]
            subprocess.run(
                [ICACLS, str(path), "/deny", f"*{_current_sid()}:{rights}"],
                check=True,
                capture_output=True,
            )
        else:
            path.chmod(0o555 if what == "write" else 0o000)
        undo.append(path)

    if sys.platform != "win32" and os.geteuid() == 0:
        pytest.skip("root reaches everything")
    yield take
    for path in undo:
        if IS_WINDOWS:
            from code_syncer.worker.git import ICACLS, _current_sid

            subprocess.run([ICACLS, str(path), "/remove:d", f"*{_current_sid()}"], check=False)
        else:
            path.chmod(0o755 if path.is_dir() else 0o644)


def test_unreadable_files_and_unwritable_directories_are_named_req_nfr_01_adr_0028(
    tmp_path: Path, deny: Deny
) -> None:
    secret = tmp_path / "master_key"
    secret.write_text("x")
    data = tmp_path / "data"
    logs = data / "logs" / "2026" / "12"
    logs.mkdir(parents=True)
    cache = tmp_path / "cache"
    repo = cache / "job.git"
    repo.mkdir(parents=True)
    stray = cache / "lost+found"  # not the worker's: never a reason to stop
    stray.mkdir()
    deny(secret, "read")
    deny(logs, "write")
    deny(repo, "write")
    deny(stray, "write")
    needs = Needs(
        read=[secret, tmp_path / "missing.pem"],  # a missing file is not this check's
        write_dirs=[data, *access.log_dirs(data / "logs"), tmp_path / "new" / "dir"],
        caches=[cache],
    )
    problems = {(p.path, p.need) for p in access.check(needs)}
    assert problems == {(secret, "read"), (logs, "write"), (repo, "write")}
    with pytest.raises(access.AccessError) as raised:
        access.ensure(needs, tmp_path / "config.yaml")
    message = str(raised.value)
    assert str(secret) in message and "repair-permissions --config" in message


def test_a_cache_others_can_write_is_fine_req_nfr_01_adr_0028(tmp_path: Path) -> None:
    """The cache need not be the worker's alone (user decision): only what the
    running account cannot reach counts."""
    repo = tmp_path / "cache" / "job.git"
    (repo / "objects").mkdir(parents=True)
    (repo / "HEAD").write_text("ref: refs/heads/main\n")
    if not IS_WINDOWS:
        (tmp_path / "cache").chmod(0o777)
    assert access.check(Needs(caches=[tmp_path / "cache"])) == []


def test_sqlite_files_req_nfr_01_adr_0028(tmp_path: Path) -> None:
    db = tmp_path / "x.db"
    assert access.sqlite_files(f"sqlite:///{db}") == [
        db,
        tmp_path / "x.db-wal",
        tmp_path / "x.db-shm",
        tmp_path / "x.db-journal",
    ]
    assert access.sqlite_files("postgresql+psycopg://u:p@h/db") == []
    assert access.sqlite_files("sqlite://") == []


def _config(tmp_path: Path) -> Path:
    data = tmp_path / "data"
    data.mkdir(parents=True)
    config = tmp_path / "config.yaml"
    key = "A" * 43 + "="
    config.write_text(f"data_dir: '{data}'\nmaster_key: '{key}'\n", encoding="utf-8")
    return config


def test_a_service_command_stops_with_guidance_req_nfr_01_adr_0028(
    tmp_path: Path, deny: Deny, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path)
    deny(tmp_path / "data", "write")
    assert cli.main(["migrate", "--config", str(config)]) == 2
    err = capsys.readouterr().err
    assert str(tmp_path / "data") in err and "repair-permissions" in err


def test_an_unreadable_config_file_comes_with_guidance_req_nfr_01_adr_0028(
    tmp_path: Path, deny: Deny, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path)
    deny(config, "read")
    assert cli.main(["migrate", "--config", str(config)]) == 2
    err = capsys.readouterr().err
    assert str(config) in err and "repair-permissions" in err


def test_a_config_directory_out_of_reach_comes_with_guidance_req_nfr_01_adr_0028(
    tmp_path: Path, deny: Deny, capsys: pytest.CaptureFixture[str]
) -> None:
    """An unelevated console under the installed layout: the directory itself is out
    of reach, and the file then looks missing to Path.exists()."""
    config = _config(tmp_path / "root")
    deny(config.parent, "enter")
    assert cli.main(["migrate", "--config", str(config)]) == 2
    err = capsys.readouterr().err
    assert str(config) in err and "repair-permissions" in err


def test_admin_commands_check_only_the_database_req_nfr_01_adr_0028(
    tmp_path: Path, deny: Deny
) -> None:
    """migrate and reset-password against PostgreSQL need nothing in the data
    directory; the server does."""
    from code_syncer.config import load_config

    config = _config(tmp_path)
    deny(tmp_path / "data", "write")
    loaded = load_config(config, {"database.url": "postgresql+psycopg://u:p@db/x"})
    cli._check_access(loaded, "admin", config)
    with pytest.raises(access.AccessError):
        cli._check_access(loaded, "server", config)


@pytest.mark.skipif(IS_WINDOWS, reason="root and owners are POSIX")
def test_root_on_the_service_accounts_state_is_warned_req_nfr_01_adr_0028(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    if sys.platform == "win32" or os.geteuid() == 0:
        pytest.skip("the state must belong to another account")
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    with caplog.at_level(logging.WARNING, logger="code_syncer.access"):
        access.warn_if_root_on_foreign_state(tmp_path)
    assert "files created now will belong to root" in caplog.text


@pytest.mark.skipif(IS_WINDOWS, reason="owners and modes are POSIX")
def test_posix_repair_plan_req_nfr_01_adr_0028(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Owners change through directory handles without following links; hard-linked
    files and files the account can already read stay as they are."""
    if sys.platform == "win32":
        pytest.skip("owners and modes are POSIX")
    import grp
    import pwd

    data = tmp_path / "data"
    (data / "logs").mkdir(parents=True)
    (data / "code-syncer.db").write_text("")
    (data / "link").symlink_to("/etc")  # changed itself, never followed
    (data / "hard").write_text("")
    os.link(data / "hard", tmp_path / "hard-elsewhere")
    config = tmp_path / "config.yaml"
    config.write_text("")
    config.chmod(0o600)
    public = tmp_path / "ca.pem"
    public.write_text("")
    public.chmod(0o644)
    me = pwd.getpwuid(os.getuid())
    other_gid = next((g.gr_gid for g in grp.getgrall() if g.gr_gid != me.pw_gid), None)
    if other_gid is None:
        pytest.skip("needs a second group")
    target = pwd.struct_passwd(("svc", "x", me.pw_uid + 1, other_gid, "", str(tmp_path), "/bin/sh"))
    monkeypatch.setattr(pwd, "getpwnam", lambda name: target)
    monkeypatch.setattr(os, "getgrouplist", lambda name, gid: [gid])
    chowned: list[tuple[str, dict[str, object]]] = []

    def chown(path: object, uid: int, gid: int, **kwargs: object) -> None:
        chowned.append((str(path), kwargs))

    modes: list[int] = []
    regrouped: list[int] = []
    monkeypatch.setattr(os, "chown", chown)
    monkeypatch.setattr(os, "fchown", lambda fd, u, g: regrouped.append(g))
    monkeypatch.setattr(os, "fchmod", lambda fd, m: modes.append(m))
    give, share = access.posix_plan("svc", [data], [config, public, tmp_path / "missing"])
    assert set(give.paths) == {data, data / "logs", data / "code-syncer.db", data / "link"}
    assert share.paths == [config]
    give.apply()
    share.apply()
    names = {Path(p).name for p, _ in chowned}
    assert {"data", "logs", "code-syncer.db", "link"} <= names
    assert "hard" not in names
    assert all(kw.get("follow_symlinks") is False for _, kw in chowned)
    assert modes == [0o640] and regrouped == [other_gid]
    with pytest.raises(ConfigError):
        monkeypatch.setattr(pwd, "getpwnam", lambda name: (_ for _ in ()).throw(KeyError))
        access.posix_plan("nobody-here", [data], [])


def _windows_tree(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "root"
    for name in ("data", "cache", "logs"):
        (root / name).mkdir(parents=True)
    (root / "config.yaml").write_text("")
    (root / "notes.txt").write_text("")  # not install.ps1's: left alone
    (root / "state").mkdir()  # configured, but not one of install.ps1's names
    (root / "state" / "x.db").write_text("")
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "x.git").mkdir(parents=True)
    db = tmp_path / "db" / "x.db"
    db.parent.mkdir()
    db.write_text("")
    return root, elsewhere, db


def test_windows_repair_plan_req_nfr_01_adr_0028(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only what install.ps1 created is reset; directories elsewhere keep their own
    ACL and only their contents are reset; the state directories get their grants
    back even when the configuration does not name them (design §18.5)."""
    root, elsewhere, db = _windows_tree(tmp_path)
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(access, "_icacls", lambda *args: calls.append(args))
    account = "NT SERVICE\\code-syncer"
    trees = [elsewhere, root / "state", tmp_path / "gone"]
    actions = access.windows_plan(account, root, trees, [db])
    for action in actions:
        action.apply()
    assert (str(root / "data"), "/T", "/reset", "/Q") in calls
    assert (str(root / "config.yaml"), "/reset", "/Q") in calls
    assert not any(str(root / "notes.txt") in c for c in calls)
    assert (str(elsewhere / "x.git"), "/T", "/reset", "/Q") in calls
    assert not any(c[0] == str(elsewhere) and "/reset" in c for c in calls)
    assert (str(root / "state" / "x.db"), "/reset", "/Q") in calls
    assert (str(db), "/reset", "/Q") in calls
    assert (str(db), "/grant", f"{account}:M", "/Q") in calls
    assert (str(root), "/grant", f"{account}:(OI)(CI)RX", "/Q") in calls
    for path in (root / "data", root / "cache", root / "logs", elsewhere):
        assert (str(path), "/grant", f"{account}:(OI)(CI)M", "/Q") in calls
    assert not any(str(tmp_path / "gone") in c for c in calls)
    assert calls.index((str(root / "data"), "/T", "/reset", "/Q")) < calls.index(
        (str(root / "data"), "/grant", f"{account}:(OI)(CI)M", "/Q")
    )


@pytest.mark.skipif(not IS_WINDOWS, reason="junctions")
def test_windows_repair_refuses_links_icacls_would_follow_req_nfr_01_adr_0028(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import _winapi

    root, _, _ = _windows_tree(tmp_path)
    target = tmp_path / "anywhere"
    target.mkdir()
    _winapi.CreateJunction(str(target), str(root / "cache" / "x.git"))  # type: ignore[attr-defined,unused-ignore]
    monkeypatch.setattr(access, "_icacls", lambda *a: pytest.fail("changed ACLs"))
    with pytest.raises(ConfigError, match="links"):
        access.windows_plan("NT SERVICE\\code-syncer", root, [])


def test_repair_refuses_system_directories_req_nfr_01_adr_0028(tmp_path: Path) -> None:
    for path in (Path.home(), Path(tmp_path.anchor)):
        with pytest.raises(ConfigError, match="refusing"):
            access.refuse_system_dir(path)
    access.refuse_system_dir(tmp_path)  # fine


def _repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *extra: str, tty: bool, answer: str = ""
) -> tuple[int, list[str]]:
    config = _config(tmp_path)
    applied: list[str] = []
    plan = [Action("give to svc", [tmp_path / "data"], lambda: applied.append("give"))]
    monkeypatch.setattr(access, "is_privileged", lambda: True)
    monkeypatch.setattr(access, "posix_plan", lambda *a: plan)
    monkeypatch.setattr(access, "windows_plan", lambda *a: plan)
    monkeypatch.setattr(access, "windows_account_exists", lambda name: True)
    stdin = io.StringIO(answer + "\n")
    stdin.isatty = lambda: tty  # type: ignore[method-assign]
    monkeypatch.setattr(sys, "stdin", stdin)
    code = cli.main(["repair-permissions", "--config", str(config), *extra])
    return code, applied


def test_repair_asks_first_req_nfr_01_adr_0028(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _repair(tmp_path, monkeypatch, tty=True, answer="n") == (1, [])
    assert "give to svc" in capsys.readouterr().out


def test_repair_applies_after_yes_req_nfr_01_adr_0028(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _repair(tmp_path, monkeypatch, tty=True, answer="y") == (0, ["give"])


def test_repair_without_a_console_needs_yes_req_nfr_01_adr_0028(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert _repair(tmp_path, monkeypatch, tty=False) == (1, [])
    assert _repair(tmp_path / "again", monkeypatch, "--yes", tty=False) == (0, ["give"])


@pytest.mark.skipif(not IS_WINDOWS, reason="Windows accounts")
def test_repair_refuses_an_unknown_account_before_changing_anything_req_nfr_01_adr_0028(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _config(tmp_path)
    monkeypatch.setattr(access, "is_privileged", lambda: True)
    monkeypatch.setattr(access, "_icacls", lambda *a: pytest.fail("changed ACLs"))
    code = cli.main(
        ["repair-permissions", "--config", str(config), "--user", "no-such-account-x", "--yes"]
    )
    assert code == 2 and "no such account" in capsys.readouterr().err
    assert access.windows_account_exists("NT AUTHORITY\\SYSTEM")


def test_the_repair_hint_quotes_the_config_path_req_nfr_01_adr_0028(tmp_path: Path) -> None:
    hint = access.repair_hint(tmp_path / "Code Syncer" / "config.yaml")
    assert "Code Syncer" in hint and ("'" in hint or '"' in hint)


def test_repair_needs_root_or_an_administrator_req_nfr_01_adr_0028(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(access, "is_privileged", lambda: False)
    config = _config(tmp_path)
    assert cli.main(["repair-permissions", "--config", str(config)]) == 1
    assert "repair-permissions changes owners" in capsys.readouterr().err
