from pathlib import Path

from sqlalchemy import text

from code_syncer.server.db import make_engine, make_sessionmaker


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
