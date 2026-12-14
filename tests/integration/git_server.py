"""A real Git HTTPS server for tests: ``git http-backend`` behind Basic auth and TLS."""

from __future__ import annotations

import base64
import datetime as dt
import hashlib
import ipaddress
import json
import os
import ssl
import subprocess
import threading
from collections.abc import Iterable, Iterator
from pathlib import Path
from socketserver import ThreadingMixIn
from typing import Any
from wsgiref.simple_server import WSGIRequestHandler, WSGIServer, make_server

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from code_syncer.worker.executor import CACHE_INIT_OPTIONS

GIT_ENV = {
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    # Fixed dates make commit-tree deterministic: the same chain gives the same
    # shas in every repository, so histories can be shared without fetching.
    "GIT_AUTHOR_DATE": "2026-01-01T00:00:00Z",
    "GIT_COMMITTER_DATE": "2026-01-01T00:00:00Z",
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": os.devnull,
}


def make_tls_material(directory: Path) -> tuple[str, Path, Path]:
    """Return (CA PEM, server cert path, server key path) for 127.0.0.1."""
    now = dt.datetime.now(dt.UTC)
    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "code-syncer test CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                crl_sign=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), False)
        .sign(ca_key, hashes.SHA256())
    )
    key = ec.generate_private_key(ec.SECP256R1())
    cert = (
        x509.CertificateBuilder()
        .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")]))
        .issuer_name(ca_name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=1))
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1")), x509.DNSName("localhost")]
            ),
            critical=False,
        )
        .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), False
        )
        .sign(ca_key, hashes.SHA256())
    )
    cert_path, key_path = directory / "server.pem", directory / "server.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return ca_cert.public_bytes(serialization.Encoding.PEM).decode(), cert_path, key_path


class _ThreadingServer(ThreadingMixIn, WSGIServer):
    daemon_threads = True


def _read_chunked(stream: Any) -> bytes:
    """Decode an HTTP/1.1 chunked request body (wsgiref passes it through raw)."""
    parts: list[bytes] = []
    while True:
        size = int(stream.readline().split(b";")[0].strip(), 16)
        if size == 0:
            while stream.readline() not in (b"\r\n", b"\n", b""):
                pass  # trailers
            return b"".join(parts)
        parts.append(stream.read(size))
        stream.readline()  # CRLF after each chunk


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass


class GitHttpServer:
    def __init__(self, root: Path, users: dict[str, str], *, tls: bool = True) -> None:
        self.root = root / "repos"
        self.root.mkdir(parents=True)
        self.users = users
        self.requests: list[tuple[str, str | None]] = []  # (path, user)
        self.chunked_requests = 0
        # A stand-in for GitLab's token self-inspection API (design §11.1): token ->
        # its description. ``api_status`` forces another answer, e.g. 403 or 404.
        self.api_tokens: dict[str, dict[str, Any]] = {}
        self.api_status: int | None = None
        # Git LFS (design §8.5): objects per repository, repositories without LFS, and
        # objects whose upload the server refuses.
        self.lfs_root = root / "lfs"
        self.lfs_disabled: set[str] = set()
        self.lfs_refused: set[str] = set()
        # False: transfer actions carry no credentials, so git-lfs asks for them itself.
        self.lfs_action_auth = True
        self.ca_pem, cert, key = make_tls_material(root)
        self._httpd = make_server(
            "127.0.0.1", 0, self._app, server_class=_ThreadingServer, handler_class=_QuietHandler
        )
        scheme = "http"
        if tls:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(cert, key)
            self._httpd.socket = context.wrap_socket(self._httpd.socket, server_side=True)
            scheme = "https"
        self.url = f"{scheme}://127.0.0.1:{self._httpd.server_port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()

    # -- WSGI --

    def _user(self, environ: dict[str, Any]) -> str | None:
        scheme, _, value = environ.get("HTTP_AUTHORIZATION", "").partition(" ")
        if scheme.lower() != "basic":
            return None
        try:
            user, _, password = base64.b64decode(value).decode().partition(":")
        except ValueError:
            return None
        return user if self.users.get(user) == password else None

    def _token_api(self, environ: dict[str, Any], start_response: Any) -> Iterable[bytes]:
        token = environ.get("HTTP_PRIVATE_TOKEN", "")
        self.requests.append((environ.get("PATH_INFO", ""), None))
        reasons = {
            200: "OK",
            302: "Found",
            401: "Unauthorized",
            403: "Forbidden",
            404: "Not Found",
            502: "Bad Gateway",
        }
        status = self.api_status or (200 if token in self.api_tokens else 401)
        body: Any = (
            self.api_tokens[token] if status == 200 else {"message": f"{status} {reasons[status]}"}
        )
        headers = [("Content-Type", "application/json")]
        if status == 302:
            headers.append(("Location", "https://elsewhere.invalid/api/v4/x"))
        start_response(f"{status} {reasons[status]}", headers)
        return [json.dumps(body).encode()]

    def lfs_object(self, repo: str, oid: str) -> Path:
        return self.lfs_root / repo / oid

    def _lfs(
        self, environ: dict[str, Any], start_response: Any, path: str, body: bytes
    ) -> Iterable[bytes]:
        """A minimal LFS server: the batch API and basic transfers (Git LFS API v1)."""
        method = environ["REQUEST_METHOD"]
        if path.startswith("/lfs-objects/"):
            repo, _, oid = path[len("/lfs-objects/") :].rpartition("/")
            target = self.lfs_object(repo, oid)
            if method == "PUT":
                if hashlib.sha256(body).hexdigest() != oid:
                    start_response("422 Unprocessable Entity", [])
                    return [b"oid mismatch"]
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(body)
                start_response("200 OK", [])
                return [b""]
            if not target.exists():
                start_response("404 Not Found", [])
                return [b""]
            start_response("200 OK", [("Content-Type", "application/octet-stream")])
            return [target.read_bytes()]
        repo = path[1 : -len("/info/lfs/objects/batch")]
        kind = "application/vnd.git-lfs+json"
        if method != "POST" or not path.endswith("/info/lfs/objects/batch"):
            start_response("404 Not Found", [("Content-Type", kind)])
            return [json.dumps({"message": "not found"}).encode()]
        if repo in self.lfs_disabled:
            start_response("404 Not Found", [("Content-Type", kind)])
            return [json.dumps({"message": "LFS is not enabled"}).encode()]
        request = json.loads(body)
        header = {"Authorization": environ["HTTP_AUTHORIZATION"]} if self.lfs_action_auth else {}
        objects = []
        for obj in request["objects"]:
            oid, here = obj["oid"], self.lfs_object(repo, obj["oid"]).exists()
            href = f"{self.url}/lfs-objects/{repo}/{oid}"
            answer: dict[str, Any] = {"oid": oid, "size": obj["size"]}
            if self.lfs_action_auth:
                answer["authenticated"] = True
            if request["operation"] == "download":
                if here:
                    answer["actions"] = {"download": {"href": href, "header": header}}
                else:
                    answer["error"] = {"code": 404, "message": "object does not exist"}
            elif oid in self.lfs_refused:
                answer["error"] = {"code": 422, "message": "object refused"}
            elif not here:
                answer["actions"] = {"upload": {"href": href, "header": header}}
            objects.append(answer)
        start_response("200 OK", [("Content-Type", kind)])
        return [json.dumps({"transfer": "basic", "objects": objects}).encode()]

    def _app(self, environ: dict[str, Any], start_response: Any) -> Iterable[bytes]:
        if environ.get("PATH_INFO") == "/api/v4/personal_access_tokens/self":
            return self._token_api(environ, start_response)
        user = self._user(environ)
        self.requests.append((environ.get("PATH_INFO", ""), user))
        if user is None:
            start_response(
                "401 Unauthorized",
                [("WWW-Authenticate", 'Basic realm="git"'), ("Content-Type", "text/plain")],
            )
            return [b"auth required"]
        if environ.get("HTTP_TRANSFER_ENCODING", "").lower() == "chunked":
            body = _read_chunked(environ["wsgi.input"])  # git uses it above http.postBuffer
            self.chunked_requests += 1
        else:
            length = int(environ.get("CONTENT_LENGTH") or 0)
            body = environ["wsgi.input"].read(length) if length else b""
        path = environ.get("PATH_INFO", "")
        if "/info/lfs/" in path or path.startswith("/lfs-objects/"):
            return self._lfs(environ, start_response, path, body)
        env = {
            "PATH": os.environ["PATH"],
            "GIT_PROJECT_ROOT": str(self.root),
            "GIT_HTTP_EXPORT_ALL": "1",
            "REQUEST_METHOD": environ["REQUEST_METHOD"],
            "PATH_INFO": environ.get("PATH_INFO", ""),
            "QUERY_STRING": environ.get("QUERY_STRING", ""),
            "CONTENT_TYPE": environ.get("CONTENT_TYPE", ""),
            "CONTENT_LENGTH": str(len(body)),
            "REMOTE_USER": user,
            "REMOTE_ADDR": "127.0.0.1",
            **GIT_ENV,
        }
        for header, var in (
            ("HTTP_CONTENT_ENCODING", "HTTP_CONTENT_ENCODING"),
            ("HTTP_GIT_PROTOCOL", "GIT_PROTOCOL"),
        ):
            if header in environ:
                env[var] = environ[header]
        out = subprocess.run(
            ["git", "http-backend"], input=body, env=env, capture_output=True, check=False
        ).stdout
        head, _, payload = out.partition(b"\r\n\r\n")
        status, headers = "200 OK", []
        for line in head.decode().split("\r\n"):
            name, _, value = line.partition(":")
            if name.lower() == "status":
                status = value.strip()
            elif name:
                headers.append((name, value.strip()))
        start_response(status, headers)
        return [payload]

    # -- repository helpers (local plumbing, no network) --

    def git(self, repo: str, *args: str, stdin: str | None = None) -> str:
        # Bytes, not text mode: on Windows text mode writes \r\n, which plumbing such
        # as ``update-ref --stdin`` rejects.
        done = subprocess.run(
            ["git", "-C", str(self.root / repo), *args],
            input=None if stdin is None else stdin.encode(),
            capture_output=True,
            env={**os.environ, **GIT_ENV},
        )
        out = done.stdout.decode("utf-8", "surrogateescape")
        if done.returncode != 0:
            err = done.stderr.decode("utf-8", "replace")
            raise subprocess.CalledProcessError(done.returncode, done.args, out, err)
        return out.strip()

    def create_repo(self, name: str) -> str:
        path = self.root / f"{name}.git"
        subprocess.run(
            # As the worker's caches on Windows: NTFS folds case (ADR-0025).
            ["git", "init", "--bare", "--quiet", *CACHE_INIT_OPTIONS, str(path)],
            check=True,
            env={**os.environ, **GIT_ENV},
        )
        return f"{name}.git"

    def commit(self, repo: str, message: str, parent: str | None = None) -> str:
        tree = self.git(repo, "hash-object", "-t", "tree", "-w", "--stdin", stdin="")
        args = ["commit-tree", tree, "-m", message]
        if parent:
            args += ["-p", parent]
        return self.git(repo, *args)

    def commit_with_blob(
        self, repo: str, message: str, size: int, parent: str | None = None
    ) -> str:
        """Commit holding one incompressible blob of ``size`` bytes."""
        blob = (
            subprocess.run(
                ["git", "-C", str(self.root / repo), "hash-object", "-w", "--stdin"],
                input=os.urandom(size),
                capture_output=True,
                check=True,
            )
            .stdout.decode()
            .strip()
        )
        tree = self.git(repo, "mktree", stdin=f"100644 blob {blob}\tdata.bin\n")
        args = ["commit-tree", tree, "-m", message]
        if parent:
            args += ["-p", parent]
        return self.git(repo, *args)

    def commit_with_lfs(
        self,
        repo: str,
        message: str,
        files: dict[str, bytes],
        parent: str | None = None,
        plain: dict[str, str] | None = None,
    ) -> str:
        """Commit LFS pointers for ``files`` (objects go to this server's LFS store) and
        ``plain`` files as they are."""
        entries = []
        for name, text in sorted((plain or {}).items()):
            blob = self.git(repo, "hash-object", "-w", "--stdin", stdin=text)
            entries.append(f"100644 blob {blob}\t{name}\n")
        for name, data in sorted(files.items()):
            oid = hashlib.sha256(data).hexdigest()
            stored = self.lfs_object(repo, oid)
            stored.parent.mkdir(parents=True, exist_ok=True)
            stored.write_bytes(data)
            pointer = (
                f"version https://git-lfs.github.com/spec/v1\noid sha256:{oid}\nsize {len(data)}\n"
            )
            blob = self.git(repo, "hash-object", "-w", "--stdin", stdin=pointer)
            entries.append(f"100644 blob {blob}\t{name}\n")
        tree = self.git(repo, "mktree", stdin="".join(entries))
        args = ["commit-tree", tree, "-m", message]
        if parent:
            args += ["-p", parent]
        return self.git(repo, *args)

    def set_refs(self, repo: str, refs: dict[str, str]) -> None:
        """Create or move many refs in one transaction."""
        self.git(
            repo,
            "update-ref",
            "--stdin",
            stdin="".join(f"update {ref} {sha}\n" for ref, sha in refs.items()),
        )

    def set_ref(self, repo: str, ref: str, sha: str) -> None:
        self.git(repo, "update-ref", ref, sha)

    def tag(self, repo: str, name: str, sha: str) -> str:
        self.git(repo, "tag", "-a", name, sha, "-m", name)
        return self.git(repo, "rev-parse", f"refs/tags/{name}")

    def refs(self, repo: str) -> dict[str, str]:
        out = self.git(repo, "for-each-ref", "--format=%(objectname) %(refname)")
        return {ref: sha for sha, _, ref in (line.partition(" ") for line in out.splitlines())}


def running_server(
    root: Path, users: dict[str, str], *, tls: bool = True
) -> Iterator[GitHttpServer]:
    server = GitHttpServer(root, users, tls=tls)
    server.start()
    try:
        yield server
    finally:
        server.stop()
