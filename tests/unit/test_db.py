from pathlib import Path

from sqlalchemy import text

from code_syncer.server.db import make_engine, make_sessionmaker
from code_syncer.server.migrate import alembic_config, upgrade


def test_sqlite_savepoint_does_not_commit_on_release(tmp_path: Path) -> None:
    """A read followed by begin_nested() must still roll back with the session."""
    engine = make_engine(f"sqlite:///{tmp_path / 't.db'}")
    factory = make_sessionmaker(engine)
    with factory() as db:
        db.execute(text("CREATE TABLE t (x INTEGER)"))
        db.commit()
    with factory() as db:
        db.execute(text("SELECT count(*) FROM t")).scalar()
        with db.begin_nested():
            db.execute(text("INSERT INTO t VALUES (1)"))
        db.rollback()
    with factory() as db:
        assert db.execute(text("SELECT count(*) FROM t")).scalar() == 0
        with db.begin_nested():
            db.execute(text("INSERT INTO t VALUES (2)"))
        db.commit()
    with factory() as db:
        assert db.execute(text("SELECT x FROM t")).scalars().all() == [2]
    engine.dispose()


def test_migrations_run_where_the_database_path_needs_percent_encoding_req_nfr_01(
    tmp_path: Path,
) -> None:
    """SQLite URLs percent-encode the file path, as with every Windows path (C%3A%5C...);
    Alembic must still be able to read the URL back (REQ-NFR-01)."""
    data = tmp_path / "100% data"
    data.mkdir()
    engine = make_engine(f"sqlite:///{data / 'code-syncer.db'}")
    assert "%" in str(engine.url)
    try:
        assert alembic_config(str(engine.url)).get_main_option("sqlalchemy.url") == str(engine.url)
        upgrade(engine)
        with engine.connect() as connection:
            assert connection.execute(text("SELECT version_num FROM alembic_version")).scalar()
    finally:
        engine.dispose()
