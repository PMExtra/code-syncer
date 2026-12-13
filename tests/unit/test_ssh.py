"""SSH addresses, host keys and private keys (REQ-SRV-01, REQ-SRV-03, ADR-0022)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

from code_syncer.core import ssh

ED25519_PUB = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl"


def _private(key: object, encryption: object | None = None, fmt: str = "openssh") -> str:
    algorithm = encryption or serialization.NoEncryption()
    if fmt == "openssh":
        return key.private_bytes(  # type: ignore[attr-defined, no-any-return]
            serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH, algorithm
        ).decode()
    return key.private_bytes(  # type: ignore[attr-defined, no-any-return]
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, algorithm
    ).decode()


def test_ssh_addresses_req_srv_01() -> None:
    address = ssh.parse_address("ssh://git@gitlab.example.com:2222/group/")
    assert address == ssh.SshAddress("git", "gitlab.example.com", 2222, "/group")
    assert address.url() == "ssh://git@gitlab.example.com:2222/group"
    assert address.known_hosts_pattern() == "[gitlab.example.com]:2222"
    plain = ssh.parse_address("ssh://host.example.com")
    assert (plain.url(), plain.known_hosts_pattern()) == (
        "ssh://host.example.com",
        "host.example.com",
    )
    assert ssh.parse_address("ssh://h:22").known_hosts_pattern() == "h"
    assert ssh.parse_address("ssh://[::1]:2200/x").url() == "ssh://[::1]:2200/x"
    for bad in (
        "git@host:group",  # scp-style: refused, not rewritten (ADR-0022)
        "https://host/x",
        "ssh://",
        "ssh://host/x?y=1",
        "ssh://u:p@host/x",
        "ssh://-oProxyCommand=x/y",
        "ssh://host:99999/x",
        "ssh://h/pre%20fix",  # git would decode it
        "ssh://a;b@h/x",  # a user OpenSSH refuses
    ):
        with pytest.raises(ssh.SshError) as caught:
            ssh.parse_address(bad)
        assert caught.value.code == "SSH_URL_INVALID"
    # The login user: the credential's, the address's, else git.
    assert ssh.login_user("deploy", address) == "deploy"
    assert ssh.login_user("", address) == "git"
    assert ssh.login_user("", ssh.parse_address("ssh://me@h")) == "me"
    assert ssh.login_user("", plain) == "git"
    # Gerrit and Windows logins look like addresses; -l takes them as one argument.
    assert ssh.valid_user("alice@corp.example") and ssh.valid_user("a+b")
    assert not ssh.valid_user("-oProxyCommand=x") and not ssh.valid_user("@a")


def test_host_keys_and_fingerprints_req_srv_01(tmp_path: Path) -> None:
    keys = ssh.parse_known_hosts(f"# comment\n\n{ED25519_PUB} host-a\n")
    (key,) = keys
    assert key.type == "ssh-ed25519"
    pub = tmp_path / "k.pub"
    pub.write_text(ED25519_PUB + "\n")
    shown = subprocess.run(["ssh-keygen", "-lf", str(pub)], capture_output=True, text=True)
    assert key.fingerprint in shown.stdout  # as ssh-keygen prints it
    full = f"[h]:2222,10.0.0.1 {ED25519_PUB}\n*.example.com {ED25519_PUB}"
    assert len(ssh.parse_known_hosts(full)) == 2
    # With the server's address, a full line must name it, as ssh looks it up.
    address = ssh.parse_address("ssh://git@h:2222")
    assert len(ssh.parse_known_hosts(f"[h]:2222,x {ED25519_PUB}", address)) == 1
    assert len(ssh.parse_known_hosts(f"[*]:2222 {ED25519_PUB}", address)) == 1
    for other in (f"h {ED25519_PUB}", f"[h]:2222,![h]:2222 {ED25519_PUB}"):
        with pytest.raises(ssh.SshError):
            ssh.parse_known_hosts(other, address)  # e.g. ssh-keyscan h: port 22
    hashed = tmp_path / "known"
    hashed.write_text(f"[h]:2222 {ED25519_PUB}\n")
    subprocess.run(["ssh-keygen", "-q", "-H", "-f", str(hashed)], check=True, capture_output=True)
    assert hashed.read_text().startswith("|1|")
    assert len(ssh.parse_known_hosts(hashed.read_text(), address)) == 1
    with pytest.raises(ssh.SshError):
        ssh.parse_known_hosts(hashed.read_text(), ssh.parse_address("ssh://h"))
    for bad in (
        "",
        "# only a comment",
        "ssh-ed25519",
        "ssh-dss AAAA",
        "h ssh-rsa !!!",
        f"@cert-authority * {ED25519_PUB}",  # markers are not supported
        f"@revoked {ED25519_PUB}",
    ):
        with pytest.raises(ssh.SshError) as caught:
            ssh.parse_known_hosts(bad)
        assert caught.value.code == "SSH_KNOWN_HOSTS_INVALID"
    # A key of another type than its line says is refused.
    rsa_blob = ED25519_PUB.split()[1]
    with pytest.raises(ssh.SshError):
        ssh.parse_known_hosts(f"ssh-rsa {rsa_blob}")

    # Bare keys are this server's; full lines are kept as they are.
    text = ssh.known_hosts_file(f"{ED25519_PUB} c\n|1|abc|def {ED25519_PUB}", address)
    assert text == f"[h]:2222 {ED25519_PUB}\n|1|abc|def {ED25519_PUB}\n"


def test_private_keys_req_srv_03(tmp_path: Path) -> None:
    for key in (
        ed25519.Ed25519PrivateKey.generate(),
        ec.generate_private_key(ec.SECP256R1()),
        rsa.generate_private_key(65537, 2048),
    ):
        for fmt in ("openssh", "pem"):
            public = ssh.public_key(_private(key, fmt=fmt))
            expected = key.public_key().public_bytes(
                serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
            )
            assert public == expected.decode()
            assert ssh.public_key_fingerprint(public).startswith("SHA256:")
            # CRLF, as read from a Windows file, is normalised: ssh cannot load it.
            crlf = _private(key, fmt=fmt).replace("\n", "\r\n")
            assert ssh.public_key(crlf) == public
            assert "\r" not in ssh.normalize_key(crlf)
    # Passphrase-protected keys, as ssh-keygen writes them: OpenSSH and PEM.
    for extra in ([], ["-m", "PEM", "-t", "rsa", "-b", "2048"]):
        path = tmp_path / f"enc{len(extra)}"
        subprocess.run(
            ["ssh-keygen", "-q", "-t", "ed25519", "-N", "secret", "-f", str(path), *extra],
            check=True,
        )
        with pytest.raises(ssh.SshError) as caught:
            ssh.public_key(path.read_text())
        assert caught.value.code == "SSH_KEY_ENCRYPTED"
    pkcs8 = serialization.BestAvailableEncryption(b"secret")
    with pytest.raises(ssh.SshError) as caught:
        ssh.public_key(_private(ed25519.Ed25519PrivateKey.generate(), pkcs8, "pem"))
    assert caught.value.code == "SSH_KEY_ENCRYPTED"
    weak = rsa.generate_private_key(65537, 1024)  # noqa: S505 - refused, as tested
    for bad in ("not a key", _private(weak)):
        with pytest.raises(ssh.SshError) as caught:
            ssh.public_key(bad)
        assert caught.value.code == "SSH_KEY_INVALID"
