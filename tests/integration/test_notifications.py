"""Notifications: channels, events, de-duplication, batching and delivery.

REQ-NTF-01 … REQ-NTF-04, design §13, ADR-0021.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
from collections.abc import Iterator, Sequence
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select, update

from code_syncer.core.errors import ErrorCode
from code_syncer.core.outcome import RunStatus
from code_syncer.core.plan import Action, PlanItem
from code_syncer.server.models import NotifyOutbox, NotifyState, Run, SyncJob, utcnow
from code_syncer.server.services import notify_delivery as delivery
from code_syncer.server.services import notify_events
from code_syncer.server.services.notify_channels import ChannelConfig
from code_syncer.server.services.retention import run_cleanup
from tests.integration.conftest import Platform, register_git_server, remote
from tests.integration.git_server import GitHttpServer
from tests.integration.receiver import Receiver, running_receiver

ALL = ["run_failed", "run_recovered", "ref_force_updated", "ref_deleted"]


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    yield from running_receiver()


@pytest.fixture
def p(platform: Platform) -> Platform:
    platform.settings.retry_max_attempts = 0  # every failure is final at once
    platform.settings.notifications = platform.settings.notifications.model_copy(
        update={"batch_seconds": 0}
    )
    return platform


def _job(p: Platform, git: GitHttpServer, *, source: str = "src.git") -> str:
    git.create_repo("dst")
    setup = register_git_server(p, git)
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "j",
            "remotes": [
                remote(setup, "s", "source", source),
                remote(setup, "d", "target", "dst.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*", "non_ff": "force", "prune": True}],
        },
        expect=201,
    )["job"]
    return str(job["id"])


def _sync(p: Platform, job_id: str) -> dict[str, Any]:
    run_id = p.api.post(p.t(f"/jobs/{job_id}/sync"), {}, expect=202)["run_id"]
    assert p.agent.run_once() == 1
    run: dict[str, Any] = p.api.get(p.t(f"/runs/{run_id}"))
    return run


def _channel(p: Platform, url: str, **extra: Any) -> dict[str, Any]:
    body = {
        "name": "ops",
        "kind": "webhook",
        "url": url,
        "subscriptions": [{"events": ALL}],
        **extra,
    }
    out: dict[str, Any] = p.api.post(p.t("/notify-channels"), body, expect=201)
    return out


def _deliver(p: Platform, now_offset: timedelta = timedelta()) -> int:
    return delivery.deliver_due(
        p.app.state.sessionmaker, p.app.state.vault, p.settings, now=utcnow() + now_offset
    )


def _events(r: Receiver) -> list[list[str]]:
    return [[n["event"] for n in json.loads(x.body)["notifications"]] for x in r.requests]


def test_channels_keep_their_address_secret_req_ntf_02(
    p: Platform, git_server: GitHttpServer
) -> None:
    secret_url = "https://hooks.example.com/robot/send?key=sEcReT-key-123"
    out = _channel(p, secret_url, kind="wecom")
    assert out["url_hint"] == "https://hooks.example.com/…"
    # Feishu robots carry their token in the path (design §13.3).
    feishu_url = "https://open.feishu.cn/open-apis/bot/v2/hook/tOkEn-42"
    feishu = _channel(p, feishu_url, kind="feishu", name="fs")
    assert feishu["url_hint"] == "https://open.feishu.cn/…" and "tOkEn" not in json.dumps(feishu)
    p.api.call("DELETE", p.t(f"/notify-channels/{feishu['id']}"), 204)
    assert out["has_secret"] is False and out["subscriptions"][0]["job_id"] is None
    # WeCom keeps its key in the URL: no separate signing secret.
    p.api.post(
        p.t("/notify-channels"),
        {"name": "x", "kind": "wecom", "url": secret_url, "secret": "abc"},
        expect=422,
    )
    for url in ("ftp://example.com/x", "https:///nohost", "file:///etc/passwd"):
        p.api.post(p.t("/notify-channels"), {"name": "y", "kind": "webhook", "url": url}, 422)
    p.api.post(
        p.t("/notify-channels"),
        {
            "name": "z",
            "kind": "webhook",
            "url": secret_url,
            "subscriptions": [{"job_id": "nope", "events": ["run_failed"]}],
        },
        expect=404,
    )
    p.api.post(p.t("/notify-channels"), {"name": "ops", "kind": "webhook", "url": secret_url}, 409)

    changed = p.api.call(
        "PATCH", p.t(f"/notify-channels/{out['id']}"), 200, json={"enabled": False}
    )
    assert changed["enabled"] is False and changed["url_hint"] == out["url_hint"]
    p.api.call("DELETE", p.t(f"/notify-channels/{out['id']}"), 204)
    assert p.api.get(p.t("/notify-channels"))["items"] == []
    assert "sEcReT-key-123" not in "".join(p.api.seen)


def test_allowlist_limits_where_notifications_go_adr_0021(
    p: Platform, receiver: Receiver, git_server: GitHttpServer
) -> None:
    settings = "/api/v1/admin/notify-settings"
    assert p.api.get(settings) == {"allowed_hosts": []}
    channel = _channel(p, receiver.url + "/hook")  # unrestricted so far
    out = p.api.put(settings, {"allowed_hosts": ["*.Example.com", "hooks.internal"]})
    assert out == {"allowed_hosts": ["*.example.com", "hooks.internal"]}
    p.api.put(settings, {"allowed_hosts": ["bad/host"]}, expect=422)

    for url, code in [
        ("https://a.example.com/x", 201),
        ("https://example.com/x", 422),  # subdomains only
        ("http://hooks.internal:8080/x", 201),
        ("https://hooks.internal.evil.com/x", 422),
        (receiver.url, 422),
    ]:
        p.api.post(
            p.t("/notify-channels"), {"name": url, "kind": "webhook", "url": url}, expect=code
        )
    # Sending checks again: the channel saved before the list now fails.
    assert p.api.post(p.t(f"/notify-channels/{channel['id']}/test"))["ok"] is False
    assert receiver.requests == []
    audit = p.api.get("/api/v1/admin/audit-logs")["items"]
    assert any(a["action"] == "platform.notify_settings.update" for a in audit)
    p.api.put(settings, {"allowed_hosts": []})
    assert p.api.post(p.t(f"/notify-channels/{channel['id']}/test"))["ok"] is True
    assert len(receiver.requests) == 1


def test_failures_are_told_once_then_recovery_req_ntf_01_req_ntf_03(
    p: Platform, receiver: Receiver, git_server: GitHttpServer
) -> None:
    job_id = _job(p, git_server)  # the source repository does not exist yet
    _channel(p, receiver.url + "/hook", secret="sign-me")

    assert _sync(p, job_id)["status"] == "failed"
    assert _deliver(p) == 1
    [message] = receiver.requests
    body = json.loads(message.body)
    [note] = body["notifications"]
    assert note["event"] == "run_failed" and note["job"] == "j" and note["link"] is None
    assert "同步失败" in body["text"]
    stamp = message.headers["x-code-syncer-timestamp"]
    expected = hmac.new(b"sign-me", stamp.encode() + b"." + message.body, hashlib.sha256)
    assert message.headers["x-code-syncer-signature"] == f"sha256={expected.hexdigest()}"

    # The same failure again: held back within the quiet period.
    _sync(p, job_id)
    _sync(p, job_id)
    assert _deliver(p) == 0 and len(receiver.requests) == 1
    with p.app.state.sessionmaker() as db:
        state = db.scalar(select(NotifyState))
        assert state is not None and state.suppressed_count == 2
        # After the quiet period it is told again, with what was held back.
        db.execute(update(NotifyState).values(last_sent_at=utcnow() - timedelta(hours=25)))
        db.commit()
    _sync(p, job_id)
    assert _deliver(p) == 1
    assert "又发生 2 次" in json.loads(receiver.requests[-1].body)["text"]

    # Fixed: one recovery, then quiet.
    git_server.create_repo("src")
    git_server.set_refs("src.git", {"refs/heads/main": git_server.commit("src.git", "c1")})
    assert _sync(p, job_id)["status"] == "succeeded"
    _sync(p, job_id)
    assert _deliver(p) == 1
    assert _events(receiver)[-1] == ["run_recovered"]
    with p.app.state.sessionmaker() as db:
        assert db.scalar(select(func.count()).select_from(NotifyState)) == 0


def test_quiet_period_holds_until_24_hours_req_ntf_03(
    p: Platform, receiver: Receiver, git_server: GitHttpServer
) -> None:
    job_id = _job(p, git_server)  # the source repository does not exist yet
    _channel(p, receiver.url)
    assert _sync(p, job_id)["status"] == "failed"
    assert _deliver(p) == 1

    def sent_ago(hours: float) -> None:
        with p.app.state.sessionmaker() as db:
            db.execute(update(NotifyState).values(last_sent_at=utcnow() - timedelta(hours=hours)))
            db.commit()

    def suppressed() -> int:
        with p.app.state.sessionmaker() as db:
            state = db.scalar(select(NotifyState))
            assert state is not None
            return int(state.suppressed_count)

    # 23 hours after the last message the same failure is still held back.
    sent_ago(23)
    _sync(p, job_id)
    assert _deliver(p) == 0 and len(receiver.requests) == 1
    assert suppressed() == 1
    sent_ago(23.9)
    _sync(p, job_id)
    assert _deliver(p) == 0 and len(receiver.requests) == 1
    assert suppressed() == 2

    # Once the 24-hour quiet period has passed it is told again.
    sent_ago(24.1)
    _sync(p, job_id)
    assert _deliver(p) == 1 and len(receiver.requests) == 2
    assert _events(receiver)[-1] == ["run_failed"]
    assert "又发生 2 次" in json.loads(receiver.requests[-1].body)["text"]
    assert suppressed() == 0


def test_channel_added_during_a_fault_hears_of_it_next_time_req_ntf_03(
    p: Platform, receiver: Receiver, git_server: GitHttpServer
) -> None:
    """A notice that reached no channel does not start the quiet period (design §13.2)."""
    job_id = _job(p, git_server)  # the source repository does not exist yet
    assert _sync(p, job_id)["status"] == "failed"  # no channel yet: nobody is told
    with p.app.state.sessionmaker() as db:
        assert db.scalar(select(func.count()).select_from(NotifyOutbox)) == 0
        state = db.scalar(select(NotifyState))
        assert state is not None and state.last_sent_at == notify_events.NEVER
    _channel(p, receiver.url)
    assert _sync(p, job_id)["status"] == "failed"  # the same failure again
    assert _deliver(p) == 1 and _events(receiver) == [["run_failed"]]
    assert "又发生" not in json.loads(receiver.requests[-1].body)["text"]
    _sync(p, job_id)  # now told: the quiet period holds it back
    assert _deliver(p) == 0 and len(receiver.requests) == 1


def test_forced_updates_and_deletions_are_told_req_ntf_01(
    p: Platform, receiver: Receiver, git_server: GitHttpServer
) -> None:
    git_server.create_repo("src")
    c1 = git_server.commit("src.git", "c1")
    c2 = git_server.commit("src.git", "c2", c1)
    git_server.set_refs("src.git", {"refs/heads/main": c2, "refs/heads/a": c1})
    job_id = _job(p, git_server)
    assert _sync(p, job_id)["status"] == "succeeded"  # creations: not told
    _channel(p, receiver.url)

    other = git_server.commit("src.git", "other", c1)  # main rewritten, a gone
    git_server.set_ref("src.git", "refs/heads/main", other)
    git_server.git("src.git", "update-ref", "-d", "refs/heads/a")
    assert _sync(p, job_id)["status"] == "succeeded"
    assert _deliver(p) == 1  # both in one message
    [[forced, deleted]] = [json.loads(r.body)["notifications"] for r in receiver.requests]
    assert (forced["event"], deleted["event"]) == ("ref_force_updated", "ref_deleted")
    assert forced["lines"] == ["d：refs/heads/main"] and deleted["lines"] == ["d：refs/heads/a"]


def test_batching_and_subscriptions_req_ntf_03(
    p: Platform, receiver: Receiver, git_server: GitHttpServer
) -> None:
    p.settings.notifications = p.settings.notifications.model_copy(update={"batch_seconds": 60})
    job_id = _job(p, git_server)
    _channel(p, receiver.url)
    _channel(
        p,
        receiver.url + "/other-job",
        name="other",
        subscriptions=[{"job_id": job_id, "events": ["run_recovered"]}],
    )
    _sync(p, job_id)
    with p.app.state.sessionmaker() as db:
        db.execute(update(NotifyState).values(detail=None))  # as if an earlier fault
        db.commit()
    _sync(p, job_id)  # a different fault: told at once
    assert _deliver(p) == 0  # still gathering
    assert _deliver(p, timedelta(seconds=61)) == 1
    assert _events(receiver) == [["run_failed", "run_failed"]]
    assert [r.path for r in receiver.requests] == ["/"]  # not subscribed to failures


def test_failed_deliveries_retry_then_give_up_req_ntf_04(
    p: Platform, receiver: Receiver, git_server: GitHttpServer
) -> None:
    job_id = _job(p, git_server)
    channel = _channel(p, receiver.url, kind="dingtalk", secret="ding")
    receiver.status = 500
    _sync(p, job_id)
    offset = timedelta()
    assert delivery.MAX_ATTEMPTS == 6  # the first and 5 retries (design §13.4)
    for attempt in range(1, delivery.MAX_ATTEMPTS + 1):
        assert _deliver(p, offset) == 0
        assert len(receiver.requests) == attempt
        offset += timedelta(minutes=2 ** (attempt - 1))
        assert _deliver(p, offset - timedelta(seconds=1)) == 0  # not before its time
    assert _deliver(p, offset + timedelta(hours=1)) == 0
    assert len(receiver.requests) == delivery.MAX_ATTEMPTS
    with p.app.state.sessionmaker() as db:
        row = db.scalar(select(NotifyOutbox))
        assert row is not None and row.status == "dropped" and row.last_error == "HTTP 500"
    shown = p.api.get(p.t("/notify-channels"))["items"][0]
    assert shown["id"] == channel["id"] and "dropped" in shown["last_delivery_result"]
    # DingTalk signs in the query; the robot's error code counts as a failure too.
    assert "timestamp=" in receiver.requests[0].path and "sign=" in receiver.requests[0].path
    receiver.status, receiver.reply = 200, b'{"errcode": 310000, "errmsg": "sign not match"}'
    assert p.api.post(p.t(f"/notify-channels/{channel['id']}/test")) == {
        "ok": False,
        "error": "robot error 310000: sign not match",
    }


def test_redirects_are_not_followed_adr_0021(
    p: Platform, receiver: Receiver, git_server: GitHttpServer
) -> None:
    channel = _channel(p, receiver.url)
    receiver.status = 302
    out = p.api.post(p.t(f"/notify-channels/{channel['id']}/test"))
    assert out == {"ok": False, "error": "HTTP 302"}


def test_disabled_channels_drop_what_waits_req_ntf_03(
    p: Platform, receiver: Receiver, git_server: GitHttpServer
) -> None:
    job_id = _job(p, git_server)
    channel = _channel(p, receiver.url)
    _sync(p, job_id)
    p.api.call("PATCH", p.t(f"/notify-channels/{channel['id']}"), 200, json={"enabled": False})
    assert _deliver(p) == 0 and receiver.requests == []
    with p.app.state.sessionmaker() as db:
        assert db.scalar(select(NotifyOutbox.status)) == "dropped"
    # A disabled channel gets nothing new either.
    with p.app.state.sessionmaker() as db:
        db.execute(delete(NotifyState))  # so the next failure would be told
        db.commit()
    _sync(p, job_id)
    with p.app.state.sessionmaker() as db:
        assert db.scalar(select(func.count()).select_from(NotifyOutbox)) == 1


def test_robot_formats_req_ntf_02() -> None:
    config = ChannelConfig("https://open.feishu.cn/hook/x", "fs")
    note = {"event": "run_failed", "job": "j", "lines": ["x"], "link": "https://s/t/a/runs/1"}
    feishu = json.loads(delivery.render("feishu", config, [note]).body)
    assert feishu["msg_type"] == "text" and "sign" in feishu and "timestamp" in feishu
    assert feishu["content"]["text"] == "【同步失败：j】\nx\nhttps://s/t/a/runs/1"
    wecom = json.loads(delivery.render("wecom", ChannelConfig("https://w/x"), [note]).body)
    assert wecom == {"msgtype": "text", "text": {"content": feishu["content"]["text"]}}
    # Too much for one WeCom message: cut, and the rest counted.
    many = [{**note, "lines": ["y" * 500]} for _ in range(20)]
    text = json.loads(delivery.render("wecom", ChannelConfig("https://w/x"), many).body)
    assert len(text["text"]["content"].encode()) <= delivery.TEXT_LIMITS["wecom"]
    assert "条通知未显示" in text["text"]["content"]
    assert delivery.TEXT_LIMITS["wecom"] <= 2048  # WeCom refuses more (errcode 40058)
    # One notification longer than the limit on its own: cut, and said so.
    huge = json.loads(
        delivery.render(
            "wecom", ChannelConfig("https://w/x"), [many[0] | {"lines": ["长" * 3000]}, note]
        ).body
    )
    content = huge["text"]["content"]
    assert len(content.encode()) <= delivery.TEXT_LIMITS["wecom"]
    assert delivery.CUT_NOTE in content and "另有 1 条通知未显示" in content


def test_old_notifications_are_cleaned_up_req_aud_07(
    p: Platform, receiver: Receiver, git_server: GitHttpServer
) -> None:
    job_id = _job(p, git_server)
    _channel(p, receiver.url)
    _sync(p, job_id)
    assert _deliver(p) == 1
    with p.app.state.sessionmaker() as db:
        run_cleanup(db, p.settings, now=utcnow() + timedelta(days=6))
        assert db.scalar(select(func.count()).select_from(NotifyOutbox)) == 1
        run_cleanup(db, p.settings, now=utcnow() + timedelta(days=8))
        assert db.scalar(select(func.count()).select_from(NotifyOutbox)) == 0


def _outbox(p: Platform) -> list[tuple[str, str, int]]:
    with p.app.state.sessionmaker() as db:
        rows = db.execute(
            select(NotifyOutbox.event, NotifyOutbox.status, NotifyOutbox.attempts).order_by(
                NotifyOutbox.created_at, NotifyOutbox.id
            )
        ).all()
        return [tuple(r) for r in rows]


def _replay(
    p: Platform,
    run_id: str,
    status: RunStatus,
    *,
    failed: Sequence[str] = (),
    scope: list[str] | None = None,
    retrying: bool = False,
    dry_run: bool = False,
) -> None:
    """The events of an ended run, as if it had ended that way (design §13.1).

    ``failed`` names source refs that failed; a failure without any is one of the
    whole run.
    """
    with p.app.state.sessionmaker() as db:
        run = db.get(Run, run_id)
        assert run is not None
        job = db.get(SyncJob, run.job_id)
        assert job is not None
        run.scope, run.dry_run = scope, dry_run
        items = []
        for ref in failed:
            item = PlanItem("d", "r", ref, "1" * 40, ref, None, "1" * 40, Action.CREATE)
            item.fail(ErrorCode.ACCESS_DENIED)
            items.append(item)
        whole = status is not RunStatus.SUCCEEDED and not failed
        error = ErrorCode.REPO_NOT_FOUND if whole else None
        notify_events.run_events(
            db, run, job, items, status, error, "", p.settings, retrying=retrying
        )
        db.commit()


def _held_back(p: Platform) -> int:
    with p.app.state.sessionmaker() as db:
        state = db.scalar(select(NotifyState))
        assert state is not None
        return int(state.suppressed_count)


def test_retries_scoped_and_dry_runs_req_ntf_03(
    p: Platform, receiver: Receiver, git_server: GitHttpServer
) -> None:
    job_id = _job(p, git_server)
    _channel(p, receiver.url)
    run_id = str(_sync(p, job_id)["id"])
    assert _outbox(p) == [("run_failed", "pending", 0)]
    with p.app.state.sessionmaker() as db:
        db.execute(delete(NotifyOutbox))
        db.execute(delete(NotifyState))
        db.commit()
    a, b, c = "refs/heads/a", "refs/heads/b", "refs/heads/c"

    # A failure a retry follows is not told; nor a dry run's.
    _replay(p, run_id, RunStatus.PARTIAL, failed=[a], retrying=True)
    _replay(p, run_id, RunStatus.PARTIAL, failed=[a], dry_run=True)
    # The retry succeeding: nothing was told, so there is nothing to recover.
    _replay(p, run_id, RunStatus.SUCCEEDED, scope=[a])
    assert _outbox(p) == []

    _replay(p, run_id, RunStatus.PARTIAL, failed=[a, b])  # retries over: told
    # Runs limited to some refs update only the refs they checked (design §13.1).
    _replay(p, run_id, RunStatus.SUCCEEDED, scope=[c])  # a and b still failing
    _replay(p, run_id, RunStatus.PARTIAL, failed=[a], scope=[a])  # the same fault
    _replay(p, run_id, RunStatus.SUCCEEDED, scope=[a])  # b still failing
    _replay(p, run_id, RunStatus.PARTIAL, failed=[a, b])  # a fails again: already told
    assert _outbox(p) == [("run_failed", "pending", 0)] and _held_back(p) == 2
    # A failure not told before is a new fault, told at once.
    _replay(p, run_id, RunStatus.PARTIAL, failed=[c], scope=[c])
    assert [e for e, _, _ in _outbox(p)] == ["run_failed"] * 2
    # Fixed one push at a time: recovered after the last, though never a full run.
    _replay(p, run_id, RunStatus.SUCCEEDED, scope=[c])
    _replay(p, run_id, RunStatus.SUCCEEDED, scope=[a])
    assert len(_outbox(p)) == 2
    _replay(p, run_id, RunStatus.SUCCEEDED, scope=[b])
    assert [e for e, _, _ in _outbox(p)][-1] == "run_recovered"

    # A failure of a target itself (no source ref) is checked by any run that gets
    # through; a fault of the whole run (e.g. the source unreachable) likewise.
    _replay(p, run_id, RunStatus.PARTIAL, failed=[""])
    _replay(p, run_id, RunStatus.SUCCEEDED, scope=[a])
    _replay(p, run_id, RunStatus.FAILED)
    _replay(p, run_id, RunStatus.SUCCEEDED, scope=[a])
    events = [e for e, _, _ in _outbox(p)][-4:]
    assert events == ["run_failed", "run_recovered"] * 2

    # An unreachable target fails each of its refs too; back again, they all go.
    _replay(p, run_id, RunStatus.PARTIAL, failed=["", a, b])
    _replay(p, run_id, RunStatus.SUCCEEDED, scope=[c])
    assert [e for e, _, _ in _outbox(p)][-2:] == ["run_failed", "run_recovered"]

    # What passed in a run that is then retried counts: the retry checks only b.
    _replay(p, run_id, RunStatus.PARTIAL, failed=[a])  # told
    _replay(p, run_id, RunStatus.PARTIAL, failed=[b], retrying=True)  # a passed
    _replay(p, run_id, RunStatus.SUCCEEDED, scope=[b])
    assert [e for e, _, _ in _outbox(p)][-2:] == ["run_failed", "run_recovered"]


def test_each_notification_counts_its_own_attempts_req_ntf_04(
    p: Platform, receiver: Receiver, git_server: GitHttpServer
) -> None:
    job_id = _job(p, git_server)
    _channel(p, receiver.url)
    _sync(p, job_id)
    with p.app.state.sessionmaker() as db:
        last = delivery.MAX_ATTEMPTS - 1
        db.execute(update(NotifyOutbox).values(attempts=last))
        db.execute(delete(NotifyState))
        db.commit()
    _sync(p, job_id)  # a new notification joins the batch on its last try
    receiver.status = 500
    assert _deliver(p) == 0
    assert _outbox(p) == [("run_failed", "dropped", last), ("run_failed", "pending", 1)]
    shown = p.api.get(p.t("/notify-channels"))["items"][0]["last_delivery_result"]
    assert shown == "failed, 1 dropped, retrying the rest: HTTP 500"


def test_deleted_channels_drop_what_waits_req_ntf_03(
    p: Platform, receiver: Receiver, git_server: GitHttpServer
) -> None:
    job_id = _job(p, git_server)
    channel = _channel(p, receiver.url)
    _sync(p, job_id)
    p.api.call("DELETE", p.t(f"/notify-channels/{channel['id']}"), 204)
    assert _deliver(p) == 0 and receiver.requests == []
    assert _outbox(p) == [("run_failed", "dropped", 0)]


def test_robot_keys_stay_out_of_logs_adr_0021(
    p: Platform, receiver: Receiver, caplog: pytest.LogCaptureFixture
) -> None:
    channel = _channel(p, receiver.url + "/cgi-bin/webhook/send?key=SeCrEt-KeY", kind="wecom")
    with caplog.at_level(logging.INFO):  # as the Server logs (cli.main)
        assert p.api.post(p.t(f"/notify-channels/{channel['id']}/test"))["ok"] is True
    assert receiver.requests[0].path == "/cgi-bin/webhook/send?key=SeCrEt-KeY"
    assert "SeCrEt" not in caplog.text


def test_bad_addresses_are_refused_or_fail_cleanly_adr_0021(p: Platform) -> None:
    for url in [
        "http://h:99999/",
        "http://evil.com／.x/",
        "http://xn--/",
        "http:///x",
        "http://a b/",
    ]:
        p.api.call(
            "POST", p.t("/notify-channels"), 422, json={"name": "x", "kind": "webhook", "url": url}
        )
    # The host checked is the one connected to: international names in IDNA form.
    p.api.put(
        "/api/v1/admin/notify-settings", {"allowed_hosts": ["XN--FIQS8S.example.", "faß.example"]}
    )
    assert p.api.get("/api/v1/admin/notify-settings") == {
        "allowed_hosts": ["xn--fa-hia.example", "xn--fiqs8s.example"]  # IDNA 2008, as httpx
    }
    _channel(p, "https://faß.example/hook", name="eszett")
    out = _channel(p, "https://中国.example/hook")
    assert out["url_hint"] == "https://xn--fiqs8s.example/…"
    # Whatever the client cannot send is a failed delivery, not a crash.
    message = delivery.Message(url="http://a/\x01", body=b"{}", headers={})
    with pytest.raises(delivery.DeliveryError, match="InvalidURL"):
        delivery.send("webhook", message)


def test_a_slow_receiver_is_cut_off_adr_0021(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    import threading
    import time

    server = socket.socket()
    server.bind(("127.0.0.1", 0))
    server.listen()
    stop = threading.Event()

    def trickle() -> None:  # headers one byte at a time, never finished
        conn, _ = server.accept()
        with conn:
            conn.recv(65536)
            for byte in b"HTTP/1.1 200 OK\r\nX-Slow: " + b"y" * 1000:
                if stop.wait(0.2):
                    return
                conn.sendall(bytes([byte]))

    threading.Thread(target=trickle, daemon=True).start()
    monkeypatch.setattr(delivery, "TIMEOUT_SECONDS", 1.0)
    port = server.getsockname()[1]
    started = time.monotonic()
    try:
        with pytest.raises(delivery.DeliveryError, match="timed out"):
            delivery.send("webhook", delivery.Message(f"http://127.0.0.1:{port}/", b"{}", {}))
        assert time.monotonic() - started < 3
    finally:
        stop.set()
        server.close()
