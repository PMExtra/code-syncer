import os
import shlex
import subprocess
import threading
import time
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519

import code_syncer.worker.git as git_module
from code_syncer.core.protocol import CredentialSpec, RemoteSpec
from code_syncer.worker.git import IS_WINDOWS, Control, GitSession, windows_tool


def _remote(url: str) -> RemoteSpec:
    cred = CredentialSpec(kind="token", username="u", secret="s3cret-value")
    return RemoteSpec(id="r", role="source", name="r", url=url, provider="generic", credential=cred)


def test_adr_0013_plain_http_only_for_http_remotes() -> None:
    control = Control(deadline=time.monotonic() + 60, cancel=threading.Event())
    session = GitSession(control, lambda _: None, [])
    try:
        https = session._config(_remote("https://git.example/x.git"))
        http = session._config(_remote("http://git.example/x.git"))
        neither = session._config(None)
    finally:
        session.close()
    assert "protocol.http.allow=always" in http
    assert "protocol.http.allow=always" not in https
    assert "protocol.http.allow=always" not in neither
    assert "protocol.allow=never" in http and "protocol.https.allow=always" in http


def test_git_trusts_the_directory_it_runs_in_req_nfr_01_adr_0027(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cache created by another account (console, then service) is not refused as
    dubious ownership (design §8.6). Git's own test switch makes every repository look
    owned by someone else, as the sandbox showed for NT SERVICE\\code-syncer."""
    repo = tmp_path / "cache" / "repo.git"
    subprocess.run(["git", "init", "-q", "--bare", str(repo)], check=True)
    monkeypatch.setenv("GIT_TEST_ASSUME_DIFFERENT_OWNER", "1")
    monkeypatch.setattr(
        git_module,
        "PASSTHROUGH_ENV",
        (*git_module.PASSTHROUGH_ENV, "GIT_TEST_ASSUME_DIFFERENT_OWNER"),
    )
    refused = subprocess.run(
        ["git", "rev-parse", "--is-bare-repository"], cwd=repo, capture_output=True, text=True
    )
    assert refused.returncode == 128 and "dubious ownership" in refused.stderr
    control = Control(deadline=time.monotonic() + 60, cancel=threading.Event())
    session = GitSession(control, lambda _: None, [])
    try:
        # A path that is not in its final form: the trusted value must be.
        indirect = tmp_path / "cache" / ".." / "cache" / "repo.git"
        trusted = session.run(["config", "--get-all", "safe.directory"], cwd=indirect)
        bare = session.run(["rev-parse", "--is-bare-repository"], cwd=indirect)
        elsewhere = session.command(["status"])
    finally:
        session.close()
    assert trusted.stdout.strip() == repo.resolve().as_posix()
    assert bare.stdout.strip() == "true"
    assert not any(a.startswith("safe.directory") for a in elsewhere)


def test_slow_command_with_stdin() -> None:
    """Regression: stdin must survive the 0.2 s cancellation polling (fetch --stdin)."""
    control = Control(deadline=time.monotonic() + 30, cancel=threading.Event())
    session = GitSession(control, lambda _: None, [])
    data = "".join(f"+refs/heads/b{i}:refs/x/b{i}\n" for i in range(5000))
    try:
        result = session.run(["-c", "alias.slow=!sleep 0.5; wc -l", "slow"], stdin=data)
    finally:
        session.close()
    assert result.stdout.strip() == "5000"


def test_files_for_ssh_and_git_have_lf_line_ends_and_load_req_srv_03_adr_0025(
    tmp_path: Path,
) -> None:
    """Keys, known_hosts and askpass are written as bytes: on Windows a text-mode write
    gives CRLF, which ssh rejects ("invalid format"). The key must load in ssh-keygen,
    on Windows in Git's own and, with the key's ACL, also in Windows' OpenSSH."""
    key = ed25519.Ed25519PrivateKey.generate()
    pem = key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.OpenSSH,
        serialization.NoEncryption(),
    ).decode()
    host = key.public_key().public_bytes(
        serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
    )
    remote = RemoteSpec(
        id="r",
        role="source",
        name="r",
        url="ssh://git@example.com/x.git",
        provider="generic",
        credential=CredentialSpec(kind="ssh_key", username="git", secret=pem),
        ssh_known_hosts=host.decode(),
    )
    control = Control(deadline=time.monotonic() + 60, cancel=threading.Event())
    (tmp_path / "scratch").mkdir()  # the worker's to make (Scratch), not the session's
    session = GitSession(control, lambda _: None, [], scratch=tmp_path / "scratch")
    try:
        command = session._ssh_command(remote)
        assert session.root.parent == tmp_path / "scratch"
        written = [*session.root.glob("ssh-key-*"), *session.root.glob("known-hosts-*")]
        for path in [*written, session.askpass]:
            assert b"\r" not in path.read_bytes(), path
        key_file = next(session.root.glob("ssh-key-*"))
        assert key_file.as_posix() in command  # ssh on Windows takes C:/... paths
        keygens = ["ssh-keygen"]
        if IS_WINDOWS:
            git_ssh = windows_tool("usr", "bin", "ssh.exe")
            assert git_ssh is not None and shlex.split(command)[0] == git_ssh.as_posix()
            keygens = [str(git_ssh.with_name("ssh-keygen.exe"))]
            system = Path(os.environ.get("SYSTEMROOT", "C:/Windows"), "System32/OpenSSH")
            if (system / "ssh-keygen.exe").is_file():
                keygens.append(str(system / "ssh-keygen.exe"))
        for keygen in keygens:
            done = subprocess.run([keygen, "-y", "-f", str(key_file)], capture_output=True)
            assert done.returncode == 0, (keygen, done.stderr)
    finally:
        session.close()


def test_windows_tls_and_environment_req_nfr_01_adr_0025(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """On Windows git uses schannel (the Windows certificate store), with revocation
    checked on a best-effort basis; a server's own CA needs schannelUseSSLCAInfo. The
    environment carries SYSTEMROOT, without which git cannot open a connection."""
    monkeypatch.setattr(git_module, "IS_WINDOWS", True)
    monkeypatch.setenv("SYSTEMROOT", "C:\\Windows")
    monkeypatch.setenv("APPDATA", "C:\\Users\\u\\AppData\\Roaming")
    control = Control(deadline=time.monotonic() + 60, cancel=threading.Event())
    session = GitSession(control, lambda _: None, [])
    try:
        plain = session._config(_remote("https://git.example/x.git"))
        with_ca = session._config(
            _remote("https://git.example/x.git").model_copy(update={"ca_bundle": "PEM"})
        )
        env = session._env(_remote("https://git.example/x.git"))
    finally:
        session.close()
    assert "http.sslBackend=schannel" in plain
    assert "http.schannelCheckRevoke=best-effort" in plain
    assert "http.schannelUseSSLCAInfo=true" not in plain
    assert "http.schannelUseSSLCAInfo=true" in with_ca
    assert any(opt.startswith("http.sslCAInfo=") for opt in with_ca)
    assert env["SYSTEMROOT"] == "C:\\Windows"
    assert "APPDATA" not in env  # the host account's profile stays out
    assert env["TEMP"] == env["TMP"] == env["TMPDIR"] == str(session.tmp)
    assert env["HOME"] == env["USERPROFILE"] == str(session.home)


def test_linux_keeps_openssl_defaults_req_nfr_01_adr_0025(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(git_module, "IS_WINDOWS", False)
    monkeypatch.setenv("SYSTEMROOT", "C:\\Windows")
    control = Control(deadline=time.monotonic() + 60, cancel=threading.Event())
    session = GitSession(control, lambda _: None, [])
    try:
        config = session._config(_remote("https://git.example/x.git"))
        env = session._env(_remote("https://git.example/x.git"))
    finally:
        session.close()
    assert not any("sslBackend" in opt or "schannel" in opt for opt in config)
    assert "SYSTEMROOT" not in env and "USERPROFILE" not in env


def test_git_install_dir_is_looked_up_again_after_a_failure_adr_0025(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One slow ``git --exec-path`` must not disable SSH for the worker's lifetime."""
    monkeypatch.setattr(git_module, "_install_dir", [])
    answers: list[object] = [subprocess.TimeoutExpired("git", 30), "C:/G/mingw64/libexec/git-core"]

    def run(*_: object, **__: object) -> subprocess.CompletedProcess[str]:
        answer = answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return subprocess.CompletedProcess([], 0, stdout=f"{answer}\n")

    monkeypatch.setattr(subprocess, "run", run)
    assert git_module.git_install_dir() is None
    assert git_module.git_install_dir() == Path("C:/G")
    assert git_module.git_install_dir() == Path("C:/G")  # found once, kept


def test_a_key_whose_access_cannot_be_restricted_is_removed_adr_0025(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(path: Path) -> None:
        raise subprocess.CalledProcessError(5, "icacls")

    monkeypatch.setattr(git_module, "IS_WINDOWS", True)
    monkeypatch.setattr(git_module, "_restrict_to_owner", refuse)
    monkeypatch.setattr(git_module, "windows_tool", lambda *_: Path("C:/Git/usr/bin/ssh.exe"))
    remote = _remote("ssh://git@example.com/x.git").model_copy(
        update={
            "credential": CredentialSpec(kind="ssh_key", username="git", secret="k"),
            "ssh_known_hosts": "",
        }
    )
    control = Control(deadline=time.monotonic() + 60, cancel=threading.Event())
    session = GitSession(control, lambda _: None, [])
    try:
        with pytest.raises(git_module.GitError) as caught:
            session._ssh_command(remote)
        assert "cannot restrict access to the SSH key" in caught.value.message
        assert not list(session.root.glob("ssh-key-*"))
    finally:
        session.close()


def test_a_session_does_not_recreate_a_removed_scratch_directory_adr_0025(
    tmp_path: Path,
) -> None:
    """The worker's directory lives as long as its lock (Scratch). Made again without
    one, another worker starting up would take it for a crash's leftovers."""
    control = Control(deadline=time.monotonic() + 60, cancel=threading.Event())
    with pytest.raises(FileNotFoundError):
        GitSession(control, lambda _: None, [], scratch=tmp_path / "gone")
    assert not (tmp_path / "gone").exists()
