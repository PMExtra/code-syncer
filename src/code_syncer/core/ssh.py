"""SSH addresses, host keys and private keys (design §8.9, ADR-0022).

The Server validates what an administrator or a team saves; the Worker turns a
remote's address and host keys into the files ssh reads.
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import re
import struct
from dataclasses import dataclass
from urllib.parse import urlsplit

from cryptography.exceptions import UnsupportedAlgorithm
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, rsa

DEFAULT_USER = "git"
HOST_KEY_TYPES = frozenset(
    {
        "ssh-ed25519",
        "ssh-rsa",
        "ecdsa-sha2-nistp256",
        "ecdsa-sha2-nistp384",
        "ecdsa-sha2-nistp521",
        "sk-ssh-ed25519@openssh.com",
        "sk-ecdsa-sha2-nistp256@openssh.com",
    }
)
MIN_RSA_BITS = 2048
# A remote user ssh takes as its own -l argument; no option-like leading dash (§8.9).
_USER = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._@+-]*")


class SshError(ValueError):
    """Something saved is not usable for SSH; ``code`` names what (design §8.9)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class SshAddress:
    user: str | None
    host: str
    port: int | None
    path: str  # "" or "/prefix", no trailing slash

    def url(self) -> str:
        user = f"{self.user}@" if self.user else ""
        host = f"[{self.host}]" if ":" in self.host else self.host
        port = f":{self.port}" if self.port else ""
        return f"ssh://{user}{host}{port}{self.path}"

    def known_hosts_pattern(self) -> str:
        """How ssh names this host in known_hosts."""
        if self.port and self.port != 22:
            return f"[{self.host}]:{self.port}"
        return self.host


def parse_address(url: str) -> SshAddress:
    """An ``ssh://`` address; scp-style ``user@host:path`` is refused (ADR-0022)."""
    url = url.strip()
    if not url.startswith("ssh://"):
        if "://" not in url and ":" in url:
            raise SshError(
                "SSH_URL_INVALID",
                "use an ssh:// URL, e.g. ssh://git@host:22/group; "
                "scp-style user@host:path is not accepted",
            )
        raise SshError("SSH_URL_INVALID", "the SSH URL must start with ssh://")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise SshError("SSH_URL_INVALID", f"invalid SSH URL: {exc}") from exc
    if parts.query or parts.fragment or parts.password is not None:
        raise SshError("SSH_URL_INVALID", "the SSH URL must not have a query, fragment or password")
    host = parts.hostname
    if not host or any(c.isspace() for c in url):
        raise SshError("SSH_URL_INVALID", "the SSH URL needs a host and no spaces")
    if "%" in url:
        # git percent-decodes ssh:// URLs: one path, many spellings (design §8.9).
        raise SshError("SSH_URL_INVALID", "the SSH URL must not contain '%'")
    if host.startswith("-"):
        raise SshError("SSH_URL_INVALID", "the SSH URL host must not start with '-'")
    if parts.username and not valid_user(parts.username):
        raise SshError("SSH_URL_INVALID", f"invalid SSH user {parts.username!r}")
    return SshAddress(parts.username or None, host, port, parts.path.rstrip("/"))


def valid_user(user: str) -> bool:
    return _USER.fullmatch(user) is not None


def login_user(credential_username: str, address: SshAddress) -> str:
    """The credential's user, else the address's, else ``git`` (design §8.9)."""
    return credential_username or address.user or DEFAULT_USER


@dataclass(frozen=True)
class HostKey:
    type: str
    fingerprint: str  # "SHA256:…", as ssh-keygen -l prints it


def _blob_type(blob: bytes) -> str:
    if len(blob) < 4:
        raise ValueError("short key")
    (size,) = struct.unpack(">I", blob[:4])
    if size > len(blob) - 4:
        raise ValueError("short key")
    return blob[4 : 4 + size].decode("ascii")


def fingerprint(blob: bytes) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def _key(fields: list[str], line_no: int) -> HostKey:
    key_type, data = fields[0], fields[1]
    if key_type not in HOST_KEY_TYPES:
        raise SshError("SSH_KNOWN_HOSTS_INVALID", f"line {line_no}: unknown key type {key_type}")
    try:
        blob = base64.b64decode(data, validate=True)
        if _blob_type(blob) != key_type:
            raise ValueError("type mismatch")
    except (binascii.Error, ValueError, UnicodeDecodeError) as exc:
        raise SshError("SSH_KNOWN_HOSTS_INVALID", f"line {line_no}: not a {key_type} key") from exc
    return HostKey(key_type, fingerprint(blob))


def _entries(text: str) -> list[tuple[int, list[str]]]:
    out = []
    for no, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if line and not line.startswith("#"):
            out.append((no, line.split()))
    return out


def _matches(hosts: str, pattern: str) -> bool:
    """Whether a known_hosts host list names ``pattern`` as ssh would look it up."""
    if hosts.startswith("|1|"):
        try:
            _, _, salt, digest = hosts.split("|")
            mac = hmac.new(base64.b64decode(salt), pattern.encode(), hashlib.sha1).digest()
            return hmac.compare_digest(mac, base64.b64decode(digest))
        except ValueError, binascii.Error:
            return False
    names = hosts.split(",")
    if any(n.startswith("!") and _glob(n[1:], pattern) for n in names):
        return False
    return any(not n.startswith("!") and _glob(n, pattern) for n in names)


def _glob(glob: str, name: str) -> bool:
    """ssh's host patterns: ``*`` and ``?`` only; brackets are literal."""
    regex = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in glob.lower())
    return re.fullmatch(regex, name.lower()) is not None


def parse_known_hosts(text: str, address: SshAddress | None = None) -> list[HostKey]:
    """Host keys: ``type base64`` lines, or full known_hosts lines (design §8.9).

    With ``address``, a full line must name that server, or ssh would never use it.
    """
    keys = []
    for no, fields in _entries(text):
        if fields[0].startswith("@"):
            raise SshError(
                "SSH_KNOWN_HOSTS_INVALID", f"line {no}: {fields[0]} lines are not supported"
            )
        if len(fields) >= 2 and fields[0] in HOST_KEY_TYPES:
            keys.append(_key(fields, no))
        elif len(fields) >= 3:
            if address is not None and not _matches(fields[0], address.known_hosts_pattern()):
                raise SshError(
                    "SSH_KNOWN_HOSTS_INVALID",
                    f"line {no}: not for {address.known_hosts_pattern()}; "
                    "give just 'type key' to use it for this server",
                )
            keys.append(_key(fields[1:], no))
        else:
            raise SshError("SSH_KNOWN_HOSTS_INVALID", f"line {no}: expected 'type key'")
    if not keys:
        raise SshError("SSH_KNOWN_HOSTS_INVALID", "no host keys given")
    return keys


def known_hosts_file(text: str, address: SshAddress) -> str:
    """The file ssh reads: bare ``type key`` lines are this server's."""
    lines = []
    pattern = address.known_hosts_pattern()
    for _, fields in _entries(text):
        if fields[0] in HOST_KEY_TYPES:
            lines.append(" ".join([pattern, *fields[:2]]))
        else:
            lines.append(" ".join(fields))
    return "\n".join(lines) + "\n"


def normalize_key(private_text: str) -> str:
    """LF line endings and a final newline: ssh cannot load a CRLF key (§8.9)."""
    return private_text.replace("\r\n", "\n").replace("\r", "\n").strip() + "\n"


def public_key(private_text: str) -> str:
    """The OpenSSH public key of a private key, which must be usable (ADR-0022)."""
    data = normalize_key(private_text).encode()
    key: object
    try:
        if b"BEGIN OPENSSH PRIVATE KEY" in data:
            key = serialization.load_ssh_private_key(data, password=None)
        else:
            key = serialization.load_pem_private_key(data, password=None)
    except TypeError as exc:  # cryptography: a password is needed
        raise SshError(
            "SSH_KEY_ENCRYPTED",
            "the private key is protected by a passphrase; remove it first "
            "(ssh-keygen -p -N '' -f key)",
        ) from exc
    except (ValueError, UnicodeDecodeError, UnsupportedAlgorithm) as exc:
        raise SshError("SSH_KEY_INVALID", "not an OpenSSH or PEM private key") from exc
    if isinstance(key, rsa.RSAPrivateKey):
        if key.key_size < MIN_RSA_BITS:
            raise SshError("SSH_KEY_INVALID", f"RSA keys need at least {MIN_RSA_BITS} bits")
    elif not isinstance(key, ed25519.Ed25519PrivateKey | ec.EllipticCurvePrivateKey):
        raise SshError("SSH_KEY_INVALID", "only Ed25519, ECDSA and RSA keys are supported")
    try:
        public = key.public_key().public_bytes(
            serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH
        )
    except ValueError as exc:  # e.g. an elliptic curve OpenSSH does not know
        raise SshError("SSH_KEY_INVALID", f"unsupported key: {exc}") from exc
    return public.decode()


def public_key_fingerprint(public: str) -> str:
    return fingerprint(base64.b64decode(public.split()[1]))
