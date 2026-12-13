"""Notification channels of a team or of the platform, and notify settings (design §13)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter
from sqlalchemy import Select, delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from code_syncer.server import audit
from code_syncer.server.deps import AdminAuth, Auth, Ctx, Db, VaultDep
from code_syncer.server.errors import ApiError, not_found, unprocessable
from code_syncer.server.models import (
    NotifyChannel,
    NotifySubscription,
    PlatformSetting,
    SyncJob,
    new_id,
    utcnow,
)
from code_syncer.server.schemas import (
    NotifyChannelIn,
    NotifyChannelOut,
    NotifyChannelUpdate,
    NotifySettings,
    NotifyTestOut,
    Page,
    SubscriptionIn,
    SubscriptionOut,
)
from code_syncer.server.services import notify_channels as channels
from code_syncer.server.services import notify_delivery as delivery
from code_syncer.server.team_scope import Role, TeamContext

if TYPE_CHECKING:
    from code_syncer.server.security import Vault

team_router = APIRouter(prefix="/api/v1/teams/{team}", tags=["notifications"])
admin_router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


@dataclass
class _Scope:
    """Whose channels: a team's (``team_id``), or the platform's (None, ADR-0021)."""

    db: Session
    team_id: str | None
    user_id: str
    ctx: TeamContext | None = None

    @classmethod
    def team(cls, ctx: TeamContext) -> _Scope:
        return cls(ctx.db, ctx.team_id, ctx.user.id, ctx)

    @classmethod
    def platform(cls, auth: Auth, db: Session) -> _Scope:
        return cls(db, None, auth.user.id)

    def channels(self) -> Select[NotifyChannel]:
        owner = (
            NotifyChannel.team_id.is_(None)
            if self.team_id is None
            else NotifyChannel.team_id == self.team_id
        )
        return select(NotifyChannel).where(owner, NotifyChannel.deleted_at.is_(None))

    def channel(self, channel_id: str) -> NotifyChannel:
        row = self.db.scalars(self.channels().where(NotifyChannel.id == channel_id)).first()
        if row is None:
            raise not_found("notify channel")
        return row

    def check(self, subs: list[SubscriptionIn]) -> None:
        events = channels.TEAM_EVENTS if self.team_id is not None else channels.PLATFORM_EVENTS
        for s in subs:
            if not set(s.events) <= set(events):
                kind = "team" if self.team_id is not None else "platform"
                raise unprocessable(f"a {kind} channel takes {', '.join(events)} only")
            if s.job_id is None:
                continue
            if self.ctx is None:
                raise unprocessable("platform subscriptions name no job")
            self.ctx.get(SyncJob, s.job_id, "job")  # live jobs of this team only
            if channels.CREDENTIAL_EVENTS & set(s.events):
                raise unprocessable("credential events go to team-wide subscriptions only")

    def jobs(self, job_ids: set[str]) -> dict[str, SyncJob]:
        if self.ctx is None or not job_ids:
            return {}
        stmt = self.ctx.select(SyncJob, include_deleted=True).where(SyncJob.id.in_(job_ids))
        return {j.id: j for j in self.db.scalars(stmt)}

    def audit(self, action: str, channel_id: str, **views: Any) -> None:
        audit.record(
            self.db,
            action,
            "notify_channel",
            channel_id,
            actor_user_id=self.user_id,
            team_id=self.team_id,
            **views,
        )


def _out(scope: _Scope, rows: list[NotifyChannel]) -> list[NotifyChannelOut]:
    subs = list(
        scope.db.scalars(
            select(NotifySubscription).where(
                NotifySubscription.channel_id.in_([c.id for c in rows])
            )
        )
    )
    jobs = scope.jobs({s.job_id for s in subs if s.job_id})
    out = []
    for c in rows:
        items = []
        for s in subs:
            if s.channel_id != c.id:
                continue
            job = jobs.get(s.job_id) if s.job_id else None
            items.append(
                SubscriptionOut(
                    job_id=s.job_id,
                    job_name=job.name if job else None,
                    job_deleted=job is not None and job.deleted_at is not None,
                    events=list(s.events),
                )
            )
        out.append(
            NotifyChannelOut(
                id=c.id,
                name=c.name,
                kind=c.kind,
                url_hint=c.url_hint,
                has_secret=c.has_secret,
                enabled=c.enabled,
                last_delivery_at=c.last_delivery_at,
                last_delivery_result=c.last_delivery_result,
                created_at=c.created_at,
                subscriptions=items,
            )
        )
    return out


def _audit_view(scope: _Scope, channel: NotifyChannel) -> dict[str, Any]:
    view = _out(scope, [channel])[0]
    return view.model_dump(
        include={"name", "kind", "url_hint", "has_secret", "enabled", "subscriptions"}
    )


def _set_subscriptions(scope: _Scope, channel: NotifyChannel, subs: list[SubscriptionIn]) -> None:
    scope.check(subs)
    scope.db.execute(delete(NotifySubscription).where(NotifySubscription.channel_id == channel.id))
    for s in subs:
        scope.db.add(
            NotifySubscription(channel_id=channel.id, job_id=s.job_id, events=sorted(set(s.events)))
        )


def _check_secret(kind: str, secret: str | None) -> None:
    if secret is not None and kind not in channels.SIGNED_KINDS:
        raise unprocessable(f"{kind} channels take no signing secret; the key is in the URL")


def _flush(db: Session) -> None:
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise ApiError(409, "ALREADY_EXISTS", "channel name already used") from exc


def _list(scope: _Scope) -> Page[NotifyChannelOut]:
    rows = list(scope.db.scalars(scope.channels().order_by(NotifyChannel.name)))
    return Page(items=_out(scope, rows))


def _create(scope: _Scope, body: NotifyChannelIn, vault: Vault) -> NotifyChannelOut:
    _check_secret(body.kind, body.secret)
    scope.check(body.subscriptions)
    url = channels.check_url(scope.db, body.url)
    channel = NotifyChannel(
        id=new_id(), team_id=scope.team_id, name=body.name, kind=body.kind, enabled=body.enabled
    )
    channels.store_config(channel, channels.ChannelConfig(url, body.secret), vault)
    scope.db.add(channel)
    _flush(scope.db)
    _set_subscriptions(scope, channel, body.subscriptions)
    scope.db.flush()
    scope.audit("notify_channel.create", channel.id, after=_audit_view(scope, channel))
    scope.db.commit()
    return _out(scope, [channel])[0]


def _update(
    scope: _Scope, channel_id: str, body: NotifyChannelUpdate, vault: Vault
) -> NotifyChannelOut:
    channel = scope.channel(channel_id)
    before = _audit_view(scope, channel)
    if body.name is not None:
        channel.name = body.name
    if body.enabled is not None:
        channel.enabled = body.enabled
    if body.url is not None or body.secret is not None or body.clear_secret:
        _check_secret(channel.kind, body.secret)
        old = channels.read_config(channel, vault)
        url = channels.check_url(scope.db, body.url) if body.url is not None else old.url
        secret = None if body.clear_secret else (body.secret or old.secret)
        channels.store_config(channel, channels.ChannelConfig(url, secret), vault)
    _flush(scope.db)
    if body.subscriptions is not None:
        _set_subscriptions(scope, channel, body.subscriptions)
        scope.db.flush()
    after = _audit_view(scope, channel)
    if body.url is not None:
        after["url"] = "(changed)"
    if body.secret is not None:
        after["secret"] = "*** (changed)"  # noqa: S105 - masked marker
    scope.audit("notify_channel.update", channel.id, before=before, after=after)
    scope.db.commit()
    return _out(scope, [channel])[0]


def _delete(scope: _Scope, channel_id: str) -> None:
    channel = scope.channel(channel_id)
    before = _audit_view(scope, channel)
    channel.deleted_at = utcnow()  # its pending notifications are dropped (design §13.4)
    scope.audit("notify_channel.delete", channel.id, before=before)
    scope.db.commit()


def _test(scope: _Scope, channel_id: str, vault: Vault) -> NotifyTestOut:
    """Send a test message now, outside the outbox (design §13.4)."""
    channel = scope.channel(channel_id)
    try:
        delivery.send_test(scope.db, channel, vault)
    except delivery.DeliveryError as exc:
        return NotifyTestOut(ok=False, error=str(exc))
    except ApiError as exc:  # e.g. the host is no longer allowed (ADR-0021)
        return NotifyTestOut(ok=False, error=exc.message)
    finally:
        scope.db.rollback()
    return NotifyTestOut(ok=True)


# ---- team channels: viewers read, maintainers change (REQ-NTF-02) ----------------


@team_router.get("/notify-channels")
def list_channels(ctx: Ctx) -> Page[NotifyChannelOut]:
    return _list(_Scope.team(ctx))


@team_router.post("/notify-channels", status_code=201)
def create_channel(body: NotifyChannelIn, ctx: Ctx, vault: VaultDep) -> NotifyChannelOut:
    ctx.require(Role.MAINTAINER)
    return _create(_Scope.team(ctx), body, vault)


@team_router.patch("/notify-channels/{channel_id}")
def update_channel(
    channel_id: str, body: NotifyChannelUpdate, ctx: Ctx, vault: VaultDep
) -> NotifyChannelOut:
    ctx.require(Role.MAINTAINER)
    return _update(_Scope.team(ctx), channel_id, body, vault)


@team_router.delete("/notify-channels/{channel_id}", status_code=204)
def delete_channel(channel_id: str, ctx: Ctx) -> None:
    ctx.require(Role.MAINTAINER)
    _delete(_Scope.team(ctx), channel_id)


@team_router.post("/notify-channels/{channel_id}/test")
def test_channel(channel_id: str, ctx: Ctx, vault: VaultDep) -> NotifyTestOut:
    ctx.require(Role.MAINTAINER)
    return _test(_Scope.team(ctx), channel_id, vault)


# ---- platform channels: platform administrators (ADR-0021) -----------------------


@admin_router.get("/notify-channels")
def list_platform_channels(auth: AdminAuth, db: Db) -> Page[NotifyChannelOut]:
    return _list(_Scope.platform(auth, db))


@admin_router.post("/notify-channels", status_code=201)
def create_platform_channel(
    body: NotifyChannelIn, auth: AdminAuth, db: Db, vault: VaultDep
) -> NotifyChannelOut:
    return _create(_Scope.platform(auth, db), body, vault)


@admin_router.patch("/notify-channels/{channel_id}")
def update_platform_channel(
    channel_id: str, body: NotifyChannelUpdate, auth: AdminAuth, db: Db, vault: VaultDep
) -> NotifyChannelOut:
    return _update(_Scope.platform(auth, db), channel_id, body, vault)


@admin_router.delete("/notify-channels/{channel_id}", status_code=204)
def delete_platform_channel(channel_id: str, auth: AdminAuth, db: Db) -> None:
    _delete(_Scope.platform(auth, db), channel_id)


@admin_router.post("/notify-channels/{channel_id}/test")
def test_platform_channel(
    channel_id: str, auth: AdminAuth, db: Db, vault: VaultDep
) -> NotifyTestOut:
    return _test(_Scope.platform(auth, db), channel_id, vault)


# ---- platform settings (ADR-0021) -------------------------------------------------


@admin_router.get("/notify-settings")
def get_notify_settings(auth: AdminAuth, db: Db) -> NotifySettings:
    return NotifySettings(allowed_hosts=channels.allowed_hosts(db))


@admin_router.put("/notify-settings")
def put_notify_settings(body: NotifySettings, auth: AdminAuth, db: Db) -> NotifySettings:
    hosts = sorted({channels.normalize_host_pattern(h) for h in body.allowed_hosts})
    before = channels.allowed_hosts(db)
    row = db.get(PlatformSetting, channels.ALLOWED_HOSTS_KEY)
    if row is None:
        db.add(PlatformSetting(key=channels.ALLOWED_HOSTS_KEY, value=hosts))
    else:
        row.value = hosts
    if hosts != before:
        audit.record(
            db,
            "platform.notify_settings.update",
            "platform_setting",
            None,
            actor_user_id=auth.user.id,
            before={"allowed_hosts": before},
            after={"allowed_hosts": hosts},
        )
    db.commit()
    return NotifySettings(allowed_hosts=hosts)
