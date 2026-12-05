"""Optimistic concurrency for job saves (design §15) and plain HTTP servers (ADR-0013)."""

from __future__ import annotations

import gzip
from typing import Any

import pytest
from sqlalchemy import select, update

from code_syncer.server.errors import ApiError
from code_syncer.server.models import SyncJob, Team, User
from code_syncer.server.schemas import JobIn
from code_syncer.server.services.jobs import save_job
from code_syncer.server.team_scope import Role, TeamContext
from tests.integration.conftest import Platform, SyncSetup, register_git_server, remote
from tests.integration.git_server import GitHttpServer


def _job(setup: SyncSetup, name: str = "j") -> dict[str, Any]:
    return {
        "name": name,
        "remotes": [
            remote(setup, "s", "source", "src.git"),
            remote(setup, "d", "target", "dst.git"),
        ],
        "rules": [{"source_pattern": "refs/heads/*"}],
    }


def _resubmit(job: dict[str, Any], **changes: Any) -> dict[str, Any]:
    """The job document as a client edits it: ids keep remotes and rules."""
    body = {
        "name": job["name"],
        "remotes": [
            {
                k: r[k]
                for k in (
                    "id",
                    "name",
                    "role",
                    "git_server_id",
                    "repo_path",
                    "credential_id",
                    "enabled",
                )
            }
            for r in job["remotes"]
        ],
        "rules": [
            {
                "id": r["id"],
                "source_pattern": r["source_pattern"],
                "target_pattern": r["target_pattern"],
                "excludes": r["excludes"],
                "non_ff": r["non_ff"],
                "prune": r["prune"],
                "targets": r["targets"],
            }
            for r in job["rules"]
        ],
    }
    body.update(changes)
    return body


def _if_match(version: int | str) -> dict[str, str]:
    return {"If-Match": f'"{version}"'}


def test_job_save_requires_current_version(platform: Platform, git_server: GitHttpServer) -> None:
    p = platform
    setup = register_git_server(p, git_server)
    created = p.api.client.post(
        p.t("/jobs"), json=_job(setup), headers={"X-CSRF-Token": p.api.csrf}
    )
    assert created.status_code == 201 and created.headers["ETag"] == '"1"'
    job = created.json()["job"]
    url = p.t(f"/jobs/{job['id']}")
    assert job["version"] == 1
    assert p.api.client.get(url).headers["ETag"] == '"1"'

    # PUT without If-Match is refused: 428.
    r = p.api.put(url, _job(setup), expect=428)
    assert r["error_code"] == "PRECONDITION_REQUIRED"
    p.api.put(url, _job(setup), expect=428, headers={"If-Match": "*"})

    # An unchanged save keeps the version, so it never makes other editors stale.
    same = p.api.put(url, _resubmit(job), headers=_if_match(1))
    assert same["job"]["version"] == 1 and not same["revision_created"]

    # Renaming changes the job but not its executable config: new version, no revision.
    renamed = p.api.put(url, _resubmit(job, name="renamed"), headers=_if_match(1))
    assert renamed["job"]["version"] == 2 and not renamed["revision_created"]

    # A second editor still holding version 1 is rejected and nothing changes.
    stale = p.api.put(url, _resubmit(job, name="lost update"), expect=412, headers=_if_match(1))
    assert stale["error_code"] == "VERSION_CONFLICT"
    assert stale["details"]["current_version"] == 2
    assert p.api.get(url)["name"] == "renamed"

    p.api.call("DELETE", url, 412, headers=_if_match(1))
    p.api.call("DELETE", url, 204, headers=_if_match(2))
    p.api.get(url, expect=404)


def test_adr_0013_plain_http_server(platform: Platform, plain_git_server: GitHttpServer) -> None:
    p, git = platform, plain_git_server
    zone = p.api.post("/api/v1/admin/zones", {"name": "lab"}, expect=201)
    bad = {"name": "x", "provider": "generic", "zone_id": zone["id"]}
    p.api.post("/api/v1/admin/git-servers", {**bad, "http_url": "ftp://h/"}, expect=422)
    p.api.post(
        "/api/v1/admin/git-servers",
        {**bad, "http_url": git.url, "ca_bundle": git.ca_pem},
        expect=422,
    )
    setup = register_git_server(p, git)

    git.create_repo("src")
    git.create_repo("dst")
    git.set_ref("src.git", "refs/heads/main", git.commit("src.git", "c1"))
    job = p.api.post(p.t("/jobs"), _job(setup), expect=201)["job"]
    run_id = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
    assert p.agent.run_once() == 1

    assert p.api.get(p.t(f"/runs/{run_id}"))["status"] == "succeeded"
    assert git.refs("dst.git") == git.refs("src.git")
    assert any(user == "syncer" for _, user in git.requests)  # credentials were used
    log = "".join(
        gzip.decompress(f.read_bytes()).decode() for f in p.settings.log_dir.rglob("*.log.gz")
    )
    assert "uses plain HTTP" in log
    # Run bookkeeping (health, fingerprint) does not bump the job version.
    assert p.api.get(p.t(f"/jobs/{job['id']}"))["version"] == 1


def test_concurrent_save_loses_atomically(platform: Platform, git_server: GitHttpServer) -> None:
    """Both editors pass the early check; the compare-and-set lets only one win."""
    p = platform
    setup = register_git_server(p, git_server)
    job = p.api.post(p.t("/jobs"), _job(setup), expect=201)["job"]
    factory = p.app.state.sessionmaker
    with factory() as slow:
        row = slow.get(SyncJob, job["id"])
        assert row is not None and row.version == 1  # editor A read version 1
        with factory() as fast:  # editor B saves first
            fast.execute(update(SyncJob).where(SyncJob.id == job["id"]).values(version=2))
            fast.commit()
        team = slow.scalars(select(Team).where(Team.slug == p.team)).one()
        user = slow.scalars(select(User).where(User.username == "admin")).one()
        ctx = TeamContext(db=slow, team=team, user=user, role=Role.OWNER)
        with pytest.raises(ApiError) as exc:
            save_job(ctx, row, JobIn.model_validate(_resubmit(job, name="A")), 1)
        slow.rollback()
    assert exc.value.status == 412 and exc.value.details["current_version"] == 2
    assert p.api.get(p.t(f"/jobs/{job['id']}"))["name"] == "j"
