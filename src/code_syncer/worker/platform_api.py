"""Platform APIs called from workers (design §6, §11.1, ADR-0012).

Only the worker reaches git servers; the Server never calls these (ADR-0002).
"""

from __future__ import annotations

import ssl
from datetime import date
from typing import Any, ClassVar, Protocol

import httpx

from code_syncer.core.errors import ErrorCode
from code_syncer.core.protocol import TokenInfo


class PlatformError(Exception):
    def __init__(self, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.code, self.message = code, message


class PlatformApi(Protocol):
    kind: ClassVar[str]

    def inspect_token(self, client: httpx.Client, base_url: str, token: str) -> TokenInfo: ...


def tls_context(ca_bundle: str | None) -> ssl.SSLContext:
    """Verify as git does for this server: its own CA bundle replaces the system one."""
    if ca_bundle:
        return ssl.create_default_context(cadata=ca_bundle)
    return ssl.create_default_context()


def http_client(ca_bundle: str | None, timeout: float) -> httpx.Client:
    # Proxies from the environment apply, as they do to git.
    return httpx.Client(
        verify=tls_context(ca_bundle), timeout=timeout, follow_redirects=False, trust_env=True
    )


def _transport_error(exc: httpx.HTTPError) -> PlatformError:
    if isinstance(exc, httpx.TimeoutException):
        return PlatformError(ErrorCode.TIMEOUT, "the platform API did not answer in time")
    cause: BaseException | None = exc
    while cause is not None:
        if isinstance(cause, ssl.SSLError):
            return PlatformError(ErrorCode.TLS_ERROR, f"TLS failure: {cause.reason or cause}")
        cause = cause.__cause__ or cause.__context__
    return PlatformError(ErrorCode.NETWORK_ERROR, f"cannot reach the platform API: {exc}")


class GitLabApi:
    """Formats follow GitLab's documentation; not yet verified against a real GitLab."""

    kind: ClassVar[str] = "gitlab"
    SELF: ClassVar[str] = "/api/v4/personal_access_tokens/self"

    def inspect_token(self, client: httpx.Client, base_url: str, token: str) -> TokenInfo:
        """Personal, project and group access tokens alike (REQ-SRV-05)."""
        try:
            response = client.get(
                base_url.rstrip("/") + self.SELF, headers={"PRIVATE-TOKEN": token}
            )
        except httpx.HTTPError as exc:
            raise _transport_error(exc) from None
        if response.status_code == 401:
            raise PlatformError(ErrorCode.AUTH_FAILED, "GitLab rejected the token (HTTP 401)")
        if response.status_code == 403:
            raise PlatformError(
                ErrorCode.ACCESS_DENIED, "GitLab refused to describe the token (HTTP 403)"
            )
        if response.status_code != 200:
            raise PlatformError(ErrorCode.UNKNOWN_ERROR, _unexpected(response))
        try:
            payload: Any = response.json()
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            raise PlatformError(ErrorCode.UNKNOWN_ERROR, "the answer is not a GitLab API response")
        return _token_info(payload)


def _unexpected(response: httpx.Response) -> str:
    status = response.status_code
    if response.is_redirect:  # not followed: the token must not travel elsewhere
        where = response.headers.get("location", "")[:200]
        return f"HTTP {status} redirect to {where!r}; check the git server's address"
    if status == 404:
        return f"HTTP 404 for {GitLabApi.SELF}; is this GitLab 15.5 or later?"
    if status >= 500:
        return f"GitLab is failing (HTTP {status}); try again later"
    return f"unexpected HTTP {status} from {GitLabApi.SELF}"


def _token_info(payload: dict[str, Any]) -> TokenInfo:
    expires = payload.get("expires_at")
    try:
        expires_at = date.fromisoformat(expires) if isinstance(expires, str) else None
    except ValueError as exc:
        raise PlatformError(
            ErrorCode.UNKNOWN_ERROR, f"unreadable expiry date: {expires!r}"
        ) from exc
    scopes = payload.get("scopes")
    active = payload.get("active", True) is True and payload.get("revoked", False) is not True
    return TokenInfo(
        name=str(payload.get("name") or "")[:200],
        active=active,
        expires_at=expires_at,
        scopes=[str(s)[:50] for s in scopes][:50] if isinstance(scopes, list) else [],
    )


PLATFORM_APIS: dict[str, PlatformApi] = {api.kind: api for api in (GitLabApi(),)}
