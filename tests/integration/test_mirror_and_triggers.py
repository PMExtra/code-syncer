"""Mirror mode end to end and job trigger settings (REQ-RULE-01, REQ-TRG-02, REQ-TRG-04,
design §7.4, §9.5)."""

from __future__ import annotations

from typing import Any

from tests.integration.conftest import Platform, SyncSetup, register_git_server, remote
from tests.integration.git_server import GitHttpServer


def _mirror_job(setup: SyncSetup, **overrides: Any) -> dict[str, Any]:
    job: dict[str, Any] = {
        "name": "mirror",
        "mode": "mirror",
        "remotes": [
            remote(setup, "source", "source", "src.git"),
            remote(setup, "copy", "target", "dst.git"),
        ],
    }
    job.update(overrides)
    return job


def test_req_rule_01_mirror_mode_makes_the_namespaces_identical(
    platform: Platform, git_server: GitHttpServer
) -> None:
    """Force-updates diverged refs, prunes extra ones, leaves other namespaces alone."""
    p, git = platform, git_server
    for name in ("src", "dst"):
        git.create_repo(name)
    c1 = git.commit("src.git", "c1")
    c2 = git.commit("src.git", "c2", c1)
    git.set_ref("src.git", "refs/heads/main", c2)
    git.set_ref("src.git", "refs/heads/dev", c1)
    v1 = git.tag("src.git", "v1", c1)
    git.set_ref("src.git", "refs/notes/commits", c1)  # outside the namespaces

    other = git.commit("dst.git", "diverged")
    git.set_ref("dst.git", "refs/heads/main", other)  # diverged: force-updated
    git.set_ref("dst.git", "refs/heads/stale", other)  # not in source: pruned
    old_tag = git.tag("dst.git", "old", other)  # not in source: pruned
    git.set_ref("dst.git", "refs/keep/this", other)  # outside the namespaces: kept

    setup = register_git_server(p, git)
    job = p.api.post(p.t("/jobs"), _mirror_job(setup), expect=201)["job"]
    assert job["mirror_namespaces"] == ["refs/heads/", "refs/tags/"]
    assert job["rules"] == []
    run_id = p.api.post(p.t(f"/jobs/{job['id']}/sync"), {}, expect=202)["run_id"]
    assert p.agent.run_once() == 1
    assert p.api.get(p.t(f"/runs/{run_id}"))["status"] == "succeeded"

    refs = git.refs("dst.git")
    assert refs["refs/heads/main"] == c2
    assert refs["refs/heads/dev"] == c1
    assert refs["refs/tags/v1"] == v1
    assert "refs/heads/stale" not in refs and "refs/tags/old" not in refs
    assert refs["refs/keep/this"] == other
    assert "refs/notes/commits" not in refs
    assert old_tag

    items = p.api.get(p.t(f"/runs/{run_id}/results"))["items"]
    actions = {r["target_ref"]: (r["action"], r["rule_key"]) for r in items}
    assert actions == {
        "refs/heads/main": ("force_update", "mirror:refs/heads/"),
        "refs/heads/dev": ("create", "mirror:refs/heads/"),
        "refs/heads/stale": ("delete", "mirror:refs/heads/"),
        "refs/tags/v1": ("create", "mirror:refs/tags/"),
        "refs/tags/old": ("delete", "mirror:refs/tags/"),
    }


def test_mirror_namespaces_and_rules_are_validated(
    platform: Platform, git_server: GitHttpServer
) -> None:
    p = platform
    setup = register_git_server(p, git_server)
    for overrides in (
        {"mirror_namespaces": ["refs/heads/", "refs/heads/release/"]},
        {"mirror_namespaces": ["heads/"]},
        {"rules": [{"source_pattern": "refs/heads/*"}]},
    ):
        p.api.post(p.t("/jobs"), _mirror_job(setup, **overrides), expect=422)
    job = p.api.post(
        p.t("/jobs"), _mirror_job(setup, mirror_namespaces=["refs/heads/"]), expect=201
    )["job"]
    assert job["mirror_namespaces"] == ["refs/heads/"]


def test_trigger_settings_default_validate_and_version(
    platform: Platform, git_server: GitHttpServer
) -> None:
    """REQ-TRG-02/04: polling every 5 minutes and daily reconcile by default; both can be
    turned off; they are part of the job's configuration revisions."""
    p = platform
    setup = register_git_server(p, git_server)
    saved = p.api.post(p.t("/jobs"), _mirror_job(setup), expect=201)["job"]
    assert (saved["poll_interval_seconds"], saved["reconcile_interval_seconds"]) == (300, 86400)

    for bad in (
        {"poll_interval_seconds": 59},
        {"reconcile_interval_seconds": 3599},
        {"poll_interval_seconds": 0},
    ):
        p.api.post(p.t("/jobs"), _mirror_job(setup, name="bad", **bad), expect=422)

    body = _mirror_job(setup, poll_interval_seconds=None, reconcile_interval_seconds=7200)
    r = p.api.client.put(
        p.t(f"/jobs/{saved['id']}"),
        json=body,
        headers={"X-CSRF-Token": p.api.csrf, "If-Match": f'"{saved["version"]}"'},
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["revision_created"] and out["job"]["current_revision"] == 2
    assert (out["job"]["poll_interval_seconds"], out["job"]["reconcile_interval_seconds"]) == (
        None,
        7200,
    )
    snapshot = p.api.get(p.t(f"/jobs/{saved['id']}/revisions/2"))["snapshot"]
    assert (snapshot["poll_interval_seconds"], snapshot["reconcile_interval_seconds"]) == (
        None,
        7200,
    )
