from __future__ import annotations

from alembic import context

from code_syncer.server.models import Base

config = context.config
target_metadata = Base.metadata


def run_migrations() -> None:
    connection = config.attributes.get("connection")
    if connection is None:  # see code_syncer.server.migrate
        raise RuntimeError(
            "no connection: set config.attributes['connection'] to an open connection, "
            "as code_syncer.server.migrate.upgrade does"
        )
    _run(connection)


def _run(connection: object) -> None:
    context.configure(
        connection=connection,  # type: ignore[arg-type]
        target_metadata=target_metadata,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


run_migrations()
