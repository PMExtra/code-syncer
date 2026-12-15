"""Shared fixtures. Set TEST_DATABASE_URL to run database tests on PostgreSQL.

Example: TEST_DATABASE_URL=postgresql+psycopg://test:test@127.0.0.1:55432/postgres
Each test gets its own freshly created database, dropped afterwards.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from argon2 import PasswordHasher
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from code_syncer.server import security

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL", "")
# Performance tests run only when asked for (design §16): CODE_SYNCER_PERF=1.
collect_ignore_glob = [] if os.environ.get("CODE_SYNCER_PERF") else ["perf/*"]


# Argon2id at its lowest cost: with the production parameters hashing takes up about half
# of the run time (design §16.1). Tests marked production_password_hash keep them.
CHEAP_HASHER = PasswordHasher(time_cost=1, memory_cost=8, parallelism=1)


@pytest.fixture(autouse=True)
def cheap_password_hash(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    if request.node.get_closest_marker("production_password_hash") is None:
        monkeypatch.setattr(security, "_hasher", CHEAP_HASHER)


@pytest.fixture
def database_url(tmp_path: Path) -> Iterator[str]:
    if not TEST_DATABASE_URL:
        yield f"sqlite:///{tmp_path / 'data' / 'code-syncer.db'}"
        return
    admin_url = make_url(TEST_DATABASE_URL)
    name = f"t_{uuid.uuid4().hex[:16]}"
    admin = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn:
            conn.execute(text(f'CREATE DATABASE "{name}"'))
        yield admin_url.set(database=name).render_as_string(hide_password=False)
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    finally:
        admin.dispose()
