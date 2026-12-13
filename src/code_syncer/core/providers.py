"""Git provider abstraction: platform capabilities beyond plain Git (design §6, ADR-0004).

Pure logic, no IO. The Git transport is the same for every provider; what differs is
declared here as capabilities, which callers check before use.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import ClassVar, Protocol, runtime_checkable

from code_syncer.core.refs import is_valid_ref_name


class Capability(StrEnum):
    WEBHOOK = "webhook"
    TOKEN_INSPECT = "token_inspect"  # noqa: S105 - a capability name
    TOKEN_ROTATE = "token_rotate"  # noqa: S105 - a capability name
    REPO_DISCOVERY = "repo_discovery"
    REPO_CREATE = "repo_create"


@dataclass(frozen=True)
class RefEvent:
    """A ref a webhook says changed. Its sha is deliberately not kept: a sync always
    works from what it fetches (REQ-TRG-03)."""

    ref: str


class PayloadError(ValueError):
    """The request body is not an event of this provider."""


def secret_digest(secret: str) -> str:
    """What is stored instead of a webhook secret."""
    return hashlib.sha256(secret.encode()).hexdigest()


class Provider(Protocol):
    kind: ClassVar[str]
    capabilities: ClassVar[frozenset[Capability]]
    # The token scope that grants the whole platform API; None without an API (ADR-0020).
    api_scope: ClassVar[str | None]


@runtime_checkable
class WebhookCapable(Protocol):
    """Runs on the Server and needs no network access."""

    def verify(self, headers: Mapping[str, str], body: bytes, secret_hash: str) -> bool: ...

    def parse(self, headers: Mapping[str, str], body: bytes) -> list[RefEvent]: ...


class GenericProvider:
    kind: ClassVar[str] = "generic"
    capabilities: ClassVar[frozenset[Capability]] = frozenset()
    api_scope: ClassVar[str | None] = None


class GitLabProvider:
    """GitLab push and tag push webhooks.

    Formats follow GitLab's documentation; not yet verified against a real GitLab.
    """

    kind: ClassVar[str] = "gitlab"
    capabilities: ClassVar[frozenset[Capability]] = frozenset(
        {Capability.WEBHOOK, Capability.TOKEN_INSPECT}  # the API side runs on workers
    )
    api_scope: ClassVar[str | None] = "api"
    EVENTS: ClassVar[dict[str, str]] = {"Push Hook": "push", "Tag Push Hook": "tag_push"}

    def verify(self, headers: Mapping[str, str], body: bytes, secret_hash: str) -> bool:
        token = headers.get("x-gitlab-token", "")
        return bool(token) and hmac.compare_digest(secret_digest(token), secret_hash)

    def parse(self, headers: Mapping[str, str], body: bytes) -> list[RefEvent]:
        kind = self.EVENTS.get(headers.get("x-gitlab-event", ""))
        if kind is None:
            return []  # an event we do not act on
        try:
            payload = json.loads(body)
        except (ValueError, RecursionError) as exc:  # UnicodeDecodeError is a ValueError
            raise PayloadError("body is not JSON") from exc
        if not isinstance(payload, dict) or payload.get("object_kind") != kind:
            raise PayloadError(f"not a GitLab {kind} event")
        ref = payload.get("ref")
        if not isinstance(ref, str) or not is_valid_ref_name(ref):
            raise PayloadError("event has no valid full ref name")
        return [RefEvent(ref)]


PROVIDERS: dict[str, Provider] = {p.kind: p for p in (GenericProvider(), GitLabProvider())}


def provider_capabilities(kind: str) -> frozenset[Capability]:
    provider = PROVIDERS.get(kind)
    return provider.capabilities if provider is not None else frozenset()


def api_capable(kind: str) -> bool:
    """Whether credentials on this platform can have API integration (ADR-0020)."""
    return Capability.TOKEN_INSPECT in provider_capabilities(kind)


def full_api_scope(kind: str) -> str | None:
    provider = PROVIDERS.get(kind)
    return provider.api_scope if provider is not None else None


def webhook_provider(kind: str) -> WebhookCapable | None:
    """The provider of ``kind`` if it can receive webhooks."""
    provider = PROVIDERS.get(kind)
    if provider is None or Capability.WEBHOOK not in provider.capabilities:
        return None
    return provider if isinstance(provider, WebhookCapable) else None
