"""The migrations build exactly the schema the models declare (design §7)."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import insert, select, update

from code_syncer.server.db import make_engine
from code_syncer.server.migrate import alembic_config, upgrade
from code_syncer.server.models import (
    Base,
    Credential,
    GitServer,
    JobRemote,
    Run,
    RunTrigger,
    SyncJob,
    Team,
    Zone,
    utcnow,
)


def test_migrations_match_the_models(database_url: str, tmp_path: Path) -> None:
    (tmp_path / "data").mkdir(exist_ok=True)  # the SQLite file lives there
    engine = make_engine(database_url)
    try:
        upgrade(engine)
        with engine.connect() as connection:
            diff = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    finally:
        engine.dispose()
    assert diff == []


def test_0004_starts_the_schedules_of_existing_jobs(database_url: str, tmp_path: Path) -> None:
    """Jobs saved before polling existed are probed at once and reconciled an interval
    after the upgrade, as if they had just been saved (design §9.5)."""
    (tmp_path / "data").mkdir(exist_ok=True)
    engine = make_engine(database_url)
    cfg = alembic_config(str(engine.url))
    try:
        with engine.begin() as connection:
            cfg.attributes["connection"] = connection
            command.upgrade(cfg, "0003")
            connection.execute(insert(Team).values(id="t", slug="t", name="T"))
            for job_id, poll, reconcile, deleted in (
                ("both", 300, 7200, None),
                ("neither", None, None, None),
                ("gone", 300, 7200, utcnow()),
            ):
                connection.execute(
                    insert(SyncJob).values(
                        id=job_id,
                        team_id="t",
                        name=job_id,
                        poll_interval=poll,
                        reconcile_interval=reconcile,
                        deleted_at=deleted,
                    )
                )
        before = utcnow()
        upgrade(engine)
        with engine.connect() as connection:
            rows = {
                r.id: r
                for r in connection.execute(
                    select(SyncJob.id, SyncJob.next_probe_at, SyncJob.next_reconcile_at)
                )
            }
    finally:
        engine.dispose()
    both = rows["both"]
    assert before <= both.next_probe_at <= utcnow()
    assert both.next_reconcile_at - both.next_probe_at == timedelta(seconds=7200)
    for job_id in ("neither", "gone"):
        assert (rows[job_id].next_probe_at, rows[job_id].next_reconcile_at) == (None, None)


def test_0007_upgrades_and_downgrades_with_runs_req_aud_07(
    database_url: str, tmp_path: Path
) -> None:
    """Existing runs and their triggers survive the retention migration both ways."""
    (tmp_path / "data").mkdir(exist_ok=True)
    engine = make_engine(database_url)
    cfg = alembic_config(str(engine.url))
    try:
        with engine.begin() as connection:
            cfg.attributes["connection"] = connection
            command.upgrade(cfg, "0006")
            connection.execute(insert(Team).values(id="t", slug="t", name="T"))
            connection.execute(insert(SyncJob).values(id="j", team_id="t", name="j"))
            connection.execute(insert(Run).values(id="r", job_id="j", team_id="t"))
            connection.execute(insert(RunTrigger).values(id="g", run_id="r", type="manual"))
        upgrade(engine)
        with engine.begin() as connection:
            connection.execute(update(Run).values(log_size=2**40))  # beyond 32 bits
            assert connection.scalar(select(Run.log_size)) == 2**40
            connection.execute(update(Run).values(log_size=1))
        with engine.begin() as connection:
            cfg.attributes["connection"] = connection
            command.downgrade(cfg, "0006")
        with engine.connect() as connection:
            assert connection.scalar(select(RunTrigger.run_id)) == "r"
    finally:
        engine.dispose()


def test_0008_round_trip_with_a_credential_in_use_adr_0020(
    database_url: str, tmp_path: Path
) -> None:
    """Credentials that job remotes point to survive 0008 down and up again."""
    (tmp_path / "data").mkdir(exist_ok=True)
    engine = make_engine(database_url)
    cfg = alembic_config(str(engine.url))
    try:
        upgrade(engine)
        with engine.begin() as connection:
            connection.execute(insert(Team).values(id="t", slug="t", name="T"))
            connection.execute(insert(Zone).values(id="z", name="z"))
            connection.execute(
                insert(GitServer).values(id="s", name="s", provider="gitlab", zone_id="z")
            )
            connection.execute(
                insert(Credential).values(
                    id="c",
                    team_id="t",
                    git_server_id="s",
                    name="c",
                    kind="token",
                    secret_ciphertext=b"x",
                    key_version=1,
                    api_enabled=True,
                )
            )
            connection.execute(insert(SyncJob).values(id="j", team_id="t", name="j"))
            connection.execute(
                insert(JobRemote).values(
                    id="r",
                    job_id="j",
                    role="source",
                    name="r",
                    git_server_id="s",
                    repo_path="a.git",
                    credential_id="c",
                )
            )
        with engine.begin() as connection:
            cfg.attributes["connection"] = connection
            command.downgrade(cfg, "0007")
        upgrade(engine)
        with engine.connect() as connection:
            # Back with the switch off, as every credential starts (design §11.1).
            assert connection.scalar(select(Credential.api_enabled)) is False
            assert connection.scalar(select(JobRemote.credential_id)) == "c"
    finally:
        engine.dispose()
