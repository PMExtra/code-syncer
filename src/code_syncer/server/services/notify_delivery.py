"""Sending notifications: batching per channel, message formats, retries.

Design §13.4, ADR-0021. Runs in its own thread (``Notifier``) so that a slow receiver
never holds up lease reaping or scheduling. No database transaction stays open while
a request is on the wire.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode

import httpx
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session, sessionmaker

from code_syncer.server.models import NotifyChannel, NotifyOutbox, utcnow
from code_syncer.server.services.notify_channels import ChannelConfig, check_url, read_config
from code_syncer.server.services.notify_events import title

if TYPE_CHECKING:
    from code_syncer.server.config import Settings
    from code_syncer.server.security import Vault

log = logging.getLogger(__name__)

TIMEOUT_SECONDS = 10.0
RESPONSE_LIMIT = 64 * 1024
MAX_ATTEMPTS = 6  # the first and 5 retries, waits of 1, 2, 4, 8, 16 minutes; then dropped
BATCH_LIMIT = 50  # notifications merged into one message at most
# Message size limits of the robots, in UTF-8 bytes, with some room to spare
# (WeCom takes at most 2048).
TEXT_LIMITS = {"wecom": 2000, "dingtalk": 18000, "feishu": 18000, "webhook": 60000}
CUT_NOTE = "……（内容过长，已截断）"

# Request logs of the HTTP client carry the full URL, which may hold a robot's key
# (ADR-0021): never at INFO.
logging.getLogger("httpx").setLevel(logging.WARNING)


class DeliveryError(Exception):
    pass


@dataclass(frozen=True)
class Message:
    url: str
    body: bytes
    headers: dict[str, str]


# ---- message formats ---------------------------------------------------------------


def text_of(payloads: list[dict[str, Any]], limit: int) -> str:
    """The notifications as plain text; what does not fit is counted at the end."""
    parts: list[str] = []
    size = 0
    for n, payload in enumerate(payloads):
        lines = [f"【{title(payload)}】", *payload.get("lines", [])]
        if payload.get("link"):
            lines.append(str(payload["link"]))
        part = "\n".join(lines)
        rest = len(payloads) - n
        if size + len(part.encode()) + 64 > limit:
            if not parts:  # a single notification longer than the limit
                parts.append(_cut(part, limit - 128) + "\n" + CUT_NOTE)
                rest -= 1
            if rest:
                parts.append(f"……另有 {rest} 条通知未显示")
            break
        parts.append(part)
        size += len(part.encode()) + 2
    return _cut("\n\n".join(parts), limit)


def _cut(text: str, limit: int) -> str:
    """At most ``limit`` UTF-8 bytes, not splitting a character."""
    return text.encode()[:limit].decode(errors="ignore")


def render(kind: str, config: ChannelConfig, payloads: list[dict[str, Any]]) -> Message:
    text = text_of(payloads, TEXT_LIMITS.get(kind, 4000))
    now = time.time()
    url, headers = config.url, {"Content-Type": "application/json"}
    if kind == "wecom":
        body: dict[str, Any] = {"msgtype": "text", "text": {"content": text}}
    elif kind == "dingtalk":
        body = {"msgtype": "text", "text": {"content": text}}
        if config.secret:
            stamp = str(int(now * 1000))
            sign = _b64_hmac(config.secret.encode(), f"{stamp}\n{config.secret}".encode())
            joiner = "&" if "?" in url else "?"
            url = f"{url}{joiner}{urlencode({'timestamp': stamp, 'sign': sign})}"
    elif kind == "feishu":
        body = {"msg_type": "text", "content": {"text": text}}
        if config.secret:
            stamp = str(int(now))
            body["timestamp"] = stamp
            body["sign"] = _b64_hmac(f"{stamp}\n{config.secret}".encode(), b"")
    else:
        body = {"source": "code-syncer", "text": text, "notifications": payloads}
    raw = json.dumps(body, ensure_ascii=False).encode()
    if kind == "webhook" and config.secret:
        stamp = str(int(now))
        digest = hmac.new(config.secret.encode(), stamp.encode() + b"." + raw, hashlib.sha256)
        headers["X-Code-Syncer-Timestamp"] = stamp
        headers["X-Code-Syncer-Signature"] = f"sha256={digest.hexdigest()}"
    return Message(url=url, body=raw, headers=headers)


def _b64_hmac(key: bytes, msg: bytes) -> str:
    return base64.b64encode(hmac.new(key, msg, hashlib.sha256).digest()).decode()


# ---- sending ---------------------------------------------------------------------


def send(kind: str, message: Message) -> None:
    """Raises ``DeliveryError`` with a short reason unless the receiver took it."""
    try:
        status, data = asyncio.run(_post(message))
    except (TimeoutError, httpx.TimeoutException) as exc:
        raise DeliveryError("timed out") from exc
    except Exception as exc:  # e.g. a host that cannot be encoded: no retry would help
        raise DeliveryError(f"{type(exc).__name__}: {exc}"[:300]) from exc
    if not 200 <= status < 300:
        raise DeliveryError(f"HTTP {status}")  # redirects included: never followed
    if kind == "webhook":
        return
    try:
        reply = json.loads(data[:RESPONSE_LIMIT])
    except ValueError as exc:
        raise DeliveryError("the robot's reply is not JSON") from exc
    if not isinstance(reply, dict):
        raise DeliveryError("the robot's reply is not a JSON object")
    # WeCom and DingTalk answer errcode, Feishu code (StatusCode in older versions).
    code = reply.get("errcode", reply.get("code", reply.get("StatusCode", 0)))
    if code != 0:
        detail = reply.get("errmsg") or reply.get("msg")
        raise DeliveryError(f"robot error {code}: {detail}"[:300])


async def _post(message: Message) -> tuple[int, bytes]:
    """One request with a deadline for all of it: connect, send, headers and body.

    Per-operation timeouts alone would let a receiver that trickles bytes hold the
    notifier for hours (ADR-0021).
    """
    async with asyncio.timeout(TIMEOUT_SECONDS):
        # trust_env: HTTP(S)_PROXY and NO_PROXY apply (REQ-NTF-04).
        async with (
            httpx.AsyncClient(
                timeout=TIMEOUT_SECONDS, follow_redirects=False, trust_env=True
            ) as client,
            client.stream("POST", message.url, content=message.body, headers=message.headers) as r,
        ):
            data = b""
            async for chunk in r.aiter_bytes():
                data += chunk
                if len(data) >= RESPONSE_LIMIT:
                    break
            return r.status_code, data


def send_test(db: Session, channel: NotifyChannel, vault: Vault) -> None:
    """A test message right now, outside the outbox (design §13.4)."""
    config = read_config(channel, vault)
    check_url(db, config.url)
    payload = {
        "event": "test",
        "job": channel.name,
        "lines": ["这是一条来自 Code Syncer 的测试消息。"],
    }
    send(channel.kind, render(channel.kind, config, [payload]))


# ---- the outbox ------------------------------------------------------------------


def deliver_due(
    factory: sessionmaker[Session],
    vault: Vault,
    settings: Settings,
    now: datetime | None = None,
) -> int:
    """Send every channel's batch whose wait is over; returns how many messages went."""
    now = now or utcnow()
    window = timedelta(seconds=settings.notifications.batch_seconds)
    due = (NotifyOutbox.next_attempt_at.is_(None)) | (NotifyOutbox.next_attempt_at <= now)
    with factory() as db:
        heads = db.execute(
            select(NotifyOutbox.channel_id, func.min(NotifyOutbox.created_at))
            .where(NotifyOutbox.status == "pending", due)
            .group_by(NotifyOutbox.channel_id)
        ).all()
    sent = 0
    for channel_id, oldest in heads:
        if oldest > now - window:
            continue  # still gathering (REQ-NTF-03)
        try:
            sent += _deliver_channel(factory, vault, channel_id, now)
        except Exception:
            log.exception("notification delivery to channel %s failed", channel_id)
    return sent


def _deliver_channel(
    factory: sessionmaker[Session],
    vault: Vault,
    channel_id: str,
    now: datetime,
) -> int:
    with factory() as db:
        channel = db.get(NotifyChannel, channel_id)
        rows = list(
            db.scalars(
                select(NotifyOutbox)
                .where(
                    NotifyOutbox.channel_id == channel_id,
                    NotifyOutbox.status == "pending",
                    (NotifyOutbox.next_attempt_at.is_(None))
                    | (NotifyOutbox.next_attempt_at <= now),
                )
                .order_by(NotifyOutbox.created_at, NotifyOutbox.id)
                .limit(BATCH_LIMIT)
            )
        )
        ids = [r.id for r in rows]
        if not rows:
            return 0
        if channel is None or channel.deleted_at is not None or not channel.enabled:
            _finish(db, ids, "dropped", now, "channel disabled or deleted")
            db.commit()
            return 0
        payloads = [r.payload for r in rows]
        # Each notification counts its own attempts: one joining a batch that is being
        # retried does not inherit the others' (design §13.4).
        attempts = {r.id: r.attempts + 1 for r in rows}
        try:
            config = read_config(channel, vault)
            check_url(db, config.url)  # the allowlist may have changed (ADR-0021)
            message = render(channel.kind, config, payloads)
            failure = None
        except Exception as exc:
            message, failure = None, getattr(exc, "message", None) or str(exc)
        kind = channel.kind
        db.rollback()  # nothing held open while the request is on the wire
    if message is not None:
        try:
            send(kind, message)
        except DeliveryError as exc:
            failure = str(exc)
    with factory() as db:
        if failure is None:
            _finish(db, ids, "sent", now, None)
            result = f"ok: {len(ids)} notification(s)"
        else:
            dropped = [i for i, n in attempts.items() if n >= MAX_ATTEMPTS]
            _finish(db, dropped, "dropped", now, failure)
            for n in sorted({n for n in attempts.values() if n < MAX_ATTEMPTS}):
                retry = [i for i, m in attempts.items() if m == n]
                db.execute(
                    update(NotifyOutbox)
                    .where(NotifyOutbox.id.in_(retry))
                    .values(
                        attempts=n,
                        next_attempt_at=now + timedelta(minutes=2 ** (n - 1)),
                        last_error=failure,
                    )
                )
            result = f"failed, retrying: {failure}"
            if dropped:
                result = f"failed, {len(dropped)} dropped, retrying the rest: {failure}"
            if len(dropped) == len(ids):
                result = f"failed, dropped after {MAX_ATTEMPTS} attempts: {failure}"
        db.execute(
            update(NotifyChannel)
            .where(NotifyChannel.id == channel_id)
            .values(last_delivery_at=now, last_delivery_result=result[:1000])
        )
        db.commit()
    return 1 if failure is None else 0


def _finish(db: Session, ids: list[str], status: str, now: datetime, error: str | None) -> None:
    values: dict[str, Any] = {"status": status, "last_error": error}
    if status == "sent":
        values["sent_at"] = now
    db.execute(update(NotifyOutbox).where(NotifyOutbox.id.in_(ids)).values(**values))


class Notifier:
    """The Server's notification thread (design §13.4)."""

    def __init__(
        self,
        factory: sessionmaker[Session],
        vault: Vault,
        settings: Settings,
    ) -> None:
        self._factory = factory
        self._vault = vault
        self._settings = settings
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="notifier", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join(timeout=15)

    def _run(self) -> None:
        while not self._stop.wait(self._settings.notify_interval_seconds):
            try:
                deliver_due(self._factory, self._vault, self._settings)
            except Exception:
                log.exception("notification round failed")
