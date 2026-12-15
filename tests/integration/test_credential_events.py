"""Credential events: invalid credentials and expiry reminders.

REQ-SRV-06, REQ-NTF-01, REQ-NTF-03, design §11.2, §13.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import func, select

from code_syncer.server.models import Credential, NotifyState, utcnow
from code_syncer.server.services import credential_events
from code_syncer.server.services import notify_delivery as delivery
from tests.integration.conftest import GIT_USER, TOKEN, Platform, register_git_server, remote
from tests.integration.git_server import GitHttpServer
from tests.integration.receiver import Receiver, running_receiver
from tests.integration.test_inspections import (
    GITLAB_TOKEN,
    Servers,
    inspect,
    make_servers,
    run,
)

CREDENTIAL_EVENTS = ["credential_invalid", "credential_expiring"]


@pytest.fixture
def receiver() -> Iterator[Receiver]:
    yield from running_receiver()


@pytest.fixture
def servers(platform: Platform, git_server: GitHttpServer) -> Servers:
    platform.settings.notifications = platform.settings.notifications.model_copy(
        update={"batch_seconds": 0}
    )
    return make_servers(platform, git_server)


def _credential(p: Platform, servers: Servers, expect: int = 201, **extra: Any) -> Any:
    body = {
        "name": "c",
        "git_server_id": servers.id["generic"],
        "username": GIT_USER,
        "secret": TOKEN,
        **extra,
    }
    return p.api.post(p.t("/credentials"), body, expect=expect)


def _patch(p: Platform, cred_id: str, body: dict[str, Any], expect: int = 200) -> Any:
    return p.api.call("PATCH", p.t(f"/credentials/{cred_id}"), expect, json=body)


def _channel(p: Platform, receiver: Receiver, job_id: str | None = None) -> Any:
    body = {
        "name": "ops",
        "kind": "webhook",
        "url": receiver.url,
        "subscriptions": [{"job_id": job_id, "events": CREDENTIAL_EVENTS}],
    }
    return p.api.post(p.t("/notify-channels"), body, expect=201)


def _check(p: Platform, now: datetime) -> int:
    with p.app.state.sessionmaker() as db:
        return credential_events.check_expiring(db, p.settings, now=now)


def _sent(p: Platform, receiver: Receiver) -> list[dict[str, Any]]:
    delivery.deliver_due(p.app.state.sessionmaker, p.app.state.vault, p.settings)
    return [n for r in receiver.requests for n in json.loads(r.body)["notifications"]]


def _states(p: Platform) -> int:
    """Fault states of credentials (the job's own failures aside)."""
    with p.app.state.sessionmaker() as db:
        count = select(func.count()).where(NotifyState.subject_type == "credential")
        return int(db.scalar(count) or 0)


def test_reminder_settings_req_srv_06_ux_cred_11(p_servers: tuple[Platform, Servers]) -> None:
    p, servers = p_servers
    expiry = "2027-01-01T00:00:00Z"
    # Without API integration an expiry is kept only for a reminder, which needs one.
    _credential(p, servers, 422, expires_at=expiry)
    _credential(p, servers, 422, expiry_reminder_enabled=True)
    _credential(p, servers, 422, expiry_reminder_enabled=True, expires_at=expiry, reminder_days=0)
    _credential(p, servers, 422, expiry_reminder_enabled=True, expires_at=expiry, reminder_days=91)
    plain = _credential(p, servers)
    assert (plain["expiry_reminder_enabled"], plain["expires_at"], plain["reminder_days"]) == (
        False,
        None,
        15,
    )
    cred = _credential(
        p, servers, name="d", expiry_reminder_enabled=True, expires_at=expiry, reminder_days=30
    )
    assert cred["expires_at"].startswith("2027-01-01") and cred["reminder_days"] == 30
    _patch(p, cred["id"], {"expires_at": None}, expect=422)
    out = _patch(p, cred["id"], {"reminder_days": 7, "expires_at": "2027-02-01T00:00:00Z"})
    assert out["reminder_days"] == 7 and out["expires_at"].startswith("2027-02-01")
    out = _patch(p, cred["id"], {"expiry_reminder_enabled": False})  # the date goes too
    assert out["expiry_reminder_enabled"] is False and out["expires_at"] is None
    _patch(p, plain["id"], {"expires_at": expiry}, expect=422)

    # With API integration the reminder follows the switch and the inspected expiry.
    api = servers.api_credential()
    shown = next(c for c in p.api.get(p.t("/credentials"))["items"] if c["id"] == api)
    assert shown["expiry_reminder_enabled"] is True and shown["expires_at"] is not None
    _patch(p, api, {"expiry_reminder_enabled": False}, expect=422)
    assert _patch(p, api, {"reminder_days": 20})["reminder_days"] == 20


def test_expiry_reminders_req_srv_06_req_ntf_01(
    p_servers: tuple[Platform, Servers], receiver: Receiver
) -> None:
    p, servers = p_servers
    _channel(p, receiver)
    now = utcnow()
    soon = (now + timedelta(days=10)).replace(microsecond=0)
    cred = _credential(
        p, servers, expiry_reminder_enabled=True, expires_at=soon.isoformat(), reminder_days=15
    )
    _credential(  # not yet due
        p,
        servers,
        name="later",
        expiry_reminder_enabled=True,
        expires_at=(now + timedelta(days=40)).isoformat(),
    )
    assert _check(p, now) == 1
    [note] = _sent(p, receiver)
    assert note["event"] == "credential_expiring" and note["credential"] == "c"
    assert note["credential_id"] == cred["id"] and note["git_server"] == "generic"
    assert any("还剩 9 天" in line or "还剩 10 天" in line for line in note["lines"])

    # Once per quiet period, until renewed.
    assert _check(p, now + timedelta(hours=1)) == 0
    assert _check(p, now + timedelta(hours=25)) == 1
    past = _check(p, soon + timedelta(days=2))  # expired by now: said so
    assert past == 1 and "已于" in _sent(p, receiver)[-1]["lines"][1]
    _patch(p, cred["id"], {"expires_at": (now + timedelta(days=100)).isoformat()})
    assert _check(p, now + timedelta(hours=26)) == 0
    assert _states(p) == 0  # renewed: the reminder's state is gone, without a notice
    assert len(_sent(p, receiver)) == 3

    # A deleted credential and one without a reminder are not checked.
    _patch(p, cred["id"], {"expires_at": soon.isoformat()})
    p.api.call("DELETE", p.t(f"/credentials/{cred['id']}"), 204)
    assert _check(p, now) == 0


def test_invalid_credentials_are_told_once_per_secret_req_ntf_01_req_ntf_03(
    p_servers: tuple[Platform, Servers], receiver: Receiver, git_server: GitHttpServer
) -> None:
    p, servers = p_servers
    _channel(p, receiver)
    cred = servers.credential("gitlab")
    git_server.api_tokens.clear()  # the token stops working

    def test_connection() -> None:
        task = inspect(p, {"credential_id": cred, "api": True})
        assert run(p, task["id"])["error_code"] == "AUTH_FAILED"

    test_connection()
    test_connection()  # the same secret again: held back
    notes = _sent(p, receiver)
    assert [n["event"] for n in notes] == ["credential_invalid"]
    assert notes[0]["credential"].startswith("gitlab-token") and notes[0]["link"] is None
    # A new secret that fails too is told at once.
    _patch(p, cred, {"secret": "another-token-value"})
    assert _states(p) == 0
    test_connection()
    assert [n["event"] for n in _sent(p, receiver)] == ["credential_invalid"] * 2
    # Valid again: the state goes, without a notice.
    git_server.api_tokens["another-token-value"] = dict(GITLAB_TOKEN)
    task = inspect(p, {"credential_id": cred, "api": True})
    assert run(p, task["id"])["status"] == "succeeded"
    assert _states(p) == 0 and len(_sent(p, receiver)) == 2


def test_invalid_credential_told_to_a_channel_added_later_req_ntf_03(
    p_servers: tuple[Platform, Servers], receiver: Receiver, git_server: GitHttpServer
) -> None:
    """No channel heard of the failure: no quiet period (design §13.2)."""
    p, servers = p_servers
    cred = servers.credential("gitlab")
    git_server.api_tokens.clear()  # the token stops working

    def test_connection() -> None:
        task = inspect(p, {"credential_id": cred, "api": True})
        assert run(p, task["id"])["error_code"] == "AUTH_FAILED"

    test_connection()  # no channel yet
    _channel(p, receiver)
    test_connection()  # the same secret: told now
    assert [n["event"] for n in _sent(p, receiver)] == ["credential_invalid"]
    test_connection()  # and then held back
    assert len(_sent(p, receiver)) == 1


def test_credential_events_go_to_team_wide_subscriptions_req_ntf_03(
    p_servers: tuple[Platform, Servers], receiver: Receiver, git_server: GitHttpServer
) -> None:
    p, servers = p_servers
    git_server.create_repo("dst")
    cred = servers.credential("generic")
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "j",
            "remotes": [
                _remote(servers, cred, "s", "source", "src.git"),
                _remote(servers, cred, "d", "target", "dst.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*"}],
        },
        expect=201,
    )["job"]
    body = {
        "name": "per-job",
        "kind": "webhook",
        "url": receiver.url,
        "subscriptions": [{"job_id": job["id"], "events": ["credential_invalid"]}],
    }
    out = p.api.post(p.t("/notify-channels"), body, expect=422)
    assert "team-wide" in out["message"]


def _remote(servers: Servers, cred: str, name: str, role: str, path: str) -> dict[str, Any]:
    return {
        "name": name,
        "role": role,
        "git_server_id": servers.id["generic"],
        "credential_id": cred,
        "repo_path": path,
    }


@pytest.fixture
def p_servers(platform: Platform, servers: Servers) -> tuple[Platform, Servers]:
    return platform, servers


def test_reminder_with_the_api_switch_req_srv_06_adr_0020(
    p_servers: tuple[Platform, Servers], git_server: GitHttpServer
) -> None:
    p, servers = p_servers
    # The dialog's create request: the reminder is not the user's to set here.
    git_server.api_tokens[TOKEN] = {**GITLAB_TOKEN, "expires_at": None}  # never expires
    task = inspect(p, {"git_server_id": servers.id["gitlab"], "secret": TOKEN, "api": True})
    assert run(p, task["id"])["status"] == "succeeded"
    cred = _credential(
        p,
        servers,
        git_server_id=servers.id["gitlab"],
        api_enabled=True,
        inspection_id=task["id"],
        reminder_days=20,
    )
    _credential(  # it follows the switch: not to be turned off on its own
        p,
        servers,
        422,
        name="off",
        git_server_id=servers.id["gitlab"],
        api_enabled=True,
        inspection_id=task["id"],
        expiry_reminder_enabled=False,
    )
    assert (cred["expiry_reminder_enabled"], cred["expires_at"]) == (True, None)
    # The server loses its API: no expiry to remind of, so no reminder either.
    p.api.call(
        "PATCH",
        f"/api/v1/admin/git-servers/{servers.id['gitlab']}",
        200,
        json={"provider": "generic"},
    )
    out = next(c for c in p.api.get(p.t("/credentials"))["items"] if c["id"] == cred["id"])
    assert (out["api_enabled"], out["expiry_reminder_enabled"]) == (False, False)
    assert _patch(p, cred["id"], {"name": "renamed"})["name"] == "renamed"


def test_runs_that_fail_to_authenticate_tell_req_ntf_01(
    platform: Platform, git_server: GitHttpServer, receiver: Receiver
) -> None:
    p = platform
    p.settings.retry_max_attempts = 0
    p.settings.notifications = p.settings.notifications.model_copy(update={"batch_seconds": 0})
    git_server.create_repo("src")
    git_server.create_repo("dst")
    setup = register_git_server(p, git_server, secret="not-the-right-token")
    job = p.api.post(
        p.t("/jobs"),
        {
            "name": "j",
            "remotes": [
                remote(setup, "s", "source", "src.git"),
                remote(setup, "d", "target", "dst.git"),
            ],
            "rules": [{"source_pattern": "refs/heads/*"}],
        },
        expect=201,
    )["job"]
    _channel(p, receiver)
    p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)
    assert p.agent.run_once() == 1
    notes = _sent(p, receiver)
    assert [n["event"] for n in notes] == ["credential_invalid"]
    assert notes[0]["credential_id"] == setup.credential_id
    # A deleted credential is not told of; a state left over goes with the next check.
    assert _states(p) == 1
    with p.app.state.sessionmaker() as db:
        cred = db.get(Credential, setup.credential_id)
        assert cred is not None
        cred.deleted_at = utcnow()
        credential_events.invalid(db, cred, p.settings)
        db.commit()
    assert len(_sent(p, receiver)) == 1
    assert _check(p, utcnow()) == 0 and _states(p) == 0
