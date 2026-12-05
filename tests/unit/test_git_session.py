import threading
import time

from code_syncer.core.protocol import CredentialSpec, RemoteSpec
from code_syncer.worker.git import Control, GitSession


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
