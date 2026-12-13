"""Notification channels of a team, and the platform's notify settings (design §13)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError

from code_syncer.server import audit
from code_syncer.server.deps import AdminAuth, Ctx, Db, VaultDep
from code_syncer.server.errors import ApiError, unprocessable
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

team_router = APIRouter(prefix="/api/v1/teams/{team}", tags=["notifications"])
admin_router = APIRouter(prefix="/api/v1/admin", tags=["admin"])


def _out(ctx: TeamContext, rows: list[NotifyChannel]) -> list[NotifyChannelOut]:
    subs = list(
        ctx.db.scalars(
            select(NotifySubscription).where(
                NotifySubscription.channel_id.in_([c.id for c in rows])
            )
        )
    )
    job_ids = {s.job_id for s in subs if s.job_id}
    jobs = {
        j.id: j
        for j in ctx.db.scalars(
            ctx.select(SyncJob, include_deleted=True).where(SyncJob.id.in_(job_ids))
        )
    }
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


def _audit_view(ctx: TeamContext, channel: NotifyChannel) -> dict[str, Any]:
    view = _out(ctx, [channel])[0]
    return view.model_dump(
        include={"name", "kind", "url_hint", "has_secret", "enabled", "subscriptions"}
    )


def _set_subscriptions(
    ctx: TeamContext, channel: NotifyChannel, subs: list[SubscriptionIn]
) -> None:
    for s in subs:
        if s.job_id is not None:
            ctx.get(SyncJob, s.job_id, "job")  # live jobs of this team only
            if channels.CREDENTIAL_EVENTS & set(s.events):
                raise unprocessable("credential events go to team-wide subscriptions only")
    ctx.db.execute(delete(NotifySubscription).where(NotifySubscription.channel_id == channel.id))
    for s in subs:
        ctx.db.add(
            NotifySubscription(channel_id=channel.id, job_id=s.job_id, events=sorted(set(s.events)))
        )


def _check_secret(kind: str, secret: str | None) -> None:
    if secret is not None and kind not in channels.SIGNED_KINDS:
        raise unprocessable(f"{kind} channels take no signing secret; the key is in the URL")


def _flush(ctx: TeamContext) -> None:
    try:
        ctx.db.flush()
    except IntegrityError as exc:
        ctx.db.rollback()
        raise ApiError(409, "ALREADY_EXISTS", "channel name already used") from exc


@team_router.get("/notify-channels")
def list_channels(ctx: Ctx) -> Page[NotifyChannelOut]:
    rows = list(ctx.db.scalars(ctx.select(NotifyChannel).order_by(NotifyChannel.name)))
    return Page(items=_out(ctx, rows))


@team_router.post("/notify-channels", status_code=201)
def create_channel(body: NotifyChannelIn, ctx: Ctx, vault: VaultDep) -> NotifyChannelOut:
    ctx.require(Role.MAINTAINER)
    _check_secret(body.kind, body.secret)
    url = channels.check_url(ctx.db, body.url)
    channel = NotifyChannel(
        id=new_id(), team_id=ctx.team_id, name=body.name, kind=body.kind, enabled=body.enabled
    )
    channels.store_config(channel, channels.ChannelConfig(url, body.secret), vault)
    ctx.db.add(channel)
    _flush(ctx)
    _set_subscriptions(ctx, channel, body.subscriptions)
    ctx.db.flush()
    audit.record(
        ctx.db,
        "notify_channel.create",
        "notify_channel",
        channel.id,
        actor_user_id=ctx.user.id,
        team_id=ctx.team_id,
        after=_audit_view(ctx, channel),
    )
    ctx.db.commit()
    return _out(ctx, [channel])[0]


@team_router.patch("/notify-channels/{channel_id}")
def update_channel(
    channel_id: str, body: NotifyChannelUpdate, ctx: Ctx, vault: VaultDep
) -> NotifyChannelOut:
    ctx.require(Role.MAINTAINER)
    channel = ctx.get(NotifyChannel, channel_id, "notify channel")
    before = _audit_view(ctx, channel)
    if body.name is not None:
        channel.name = body.name
    if body.enabled is not None:
        channel.enabled = body.enabled
    if body.url is not None or body.secret is not None or body.clear_secret:
        _check_secret(channel.kind, body.secret)
        old = channels.read_config(channel, vault)
        url = channels.check_url(ctx.db, body.url) if body.url is not None else old.url
        secret = None if body.clear_secret else (body.secret or old.secret)
        channels.store_config(channel, channels.ChannelConfig(url, secret), vault)
    _flush(ctx)
    if body.subscriptions is not None:
        _set_subscriptions(ctx, channel, body.subscriptions)
        ctx.db.flush()
    after = _audit_view(ctx, channel)
    if body.url is not None:
        after["url"] = "(changed)"
    if body.secret is not None:
        after["secret"] = "*** (changed)"  # noqa: S105 - masked marker
    audit.record(
        ctx.db,
        "notify_channel.update",
        "notify_channel",
        channel.id,
        actor_user_id=ctx.user.id,
        team_id=ctx.team_id,
        before=before,
        after=after,
    )
    ctx.db.commit()
    return _out(ctx, [channel])[0]


@team_router.delete("/notify-channels/{channel_id}", status_code=204)
def delete_channel(channel_id: str, ctx: Ctx) -> None:
    ctx.require(Role.MAINTAINER)
    channel = ctx.get(NotifyChannel, channel_id, "notify channel")
    before = _audit_view(ctx, channel)
    channel.deleted_at = utcnow()  # its pending notifications are dropped (design §13.4)
    audit.record(
        ctx.db,
        "notify_channel.delete",
        "notify_channel",
        channel.id,
        actor_user_id=ctx.user.id,
        team_id=ctx.team_id,
        before=before,
    )
    ctx.db.commit()


@team_router.post("/notify-channels/{channel_id}/test")
def test_channel(channel_id: str, ctx: Ctx, vault: VaultDep) -> NotifyTestOut:
    """Send a test message now, outside the outbox (design §13.4)."""
    ctx.require(Role.MAINTAINER)
    channel = ctx.get(NotifyChannel, channel_id, "notify channel")
    try:
        delivery.send_test(ctx.db, channel, vault)
    except delivery.DeliveryError as exc:
        return NotifyTestOut(ok=False, error=str(exc))
    except ApiError as exc:  # e.g. the host is no longer allowed (ADR-0021)
        return NotifyTestOut(ok=False, error=exc.message)
    finally:
        ctx.db.rollback()
    return NotifyTestOut(ok=True)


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
