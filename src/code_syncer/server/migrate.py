"""Run Alembic migrations programmatically (no alembic.ini needed at runtime).

The configuration names no database: migrations always run on a connection the caller
opened, so the password never goes into Alembic's configuration (``str(engine.url)``
would hide it anyway, leaving a URL that cannot connect).
"""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import Engine

MIGRATIONS_DIR = Path(__file__).parent / "migrations"


def alembic_config() -> Config:
    cfg = Config()
    # Options go through configparser interpolation, where % is special.
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR).replace("%", "%%"))
    return cfg


def upgrade(engine: Engine) -> None:
    cfg = alembic_config()
    with engine.begin() as connection:
        cfg.attributes["connection"] = connection
        command.upgrade(cfg, "head")
