"""FastAPI application factory."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, Response

from code_syncer import __version__
from code_syncer.server import migrate, spa
from code_syncer.server.api import admin, auth, hooks, notify, team, worker
from code_syncer.server.background import BackgroundLoop
from code_syncer.server.config import Settings
from code_syncer.server.db import make_engine, make_sessionmaker
from code_syncer.server.errors import install_error_handlers
from code_syncer.server.net import CanonicalRedirectMiddleware, ProxyHeadersMiddleware
from code_syncer.server.run_logs import RunLogStore
from code_syncer.server.security import Vault
from code_syncer.server.services.notify_delivery import Notifier


def create_app(
    settings: Settings, *, run_migrations: bool = True, static_dir: Path = spa.STATIC_DIR
) -> FastAPI:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    engine = make_engine(settings.database_url)
    if run_migrations:
        migrate.upgrade(engine)
    factory = make_sessionmaker(engine)
    loop = BackgroundLoop(factory, settings)
    vault = Vault({settings.key_version: settings.master_key}, settings.key_version)
    notifier = Notifier(factory, vault, settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        if settings.run_background:
            loop.start()
            notifier.start()
        try:
            yield
        finally:
            if settings.run_background:
                notifier.stop()
                loop.stop()
            engine.dispose()

    app = FastAPI(title="Code Syncer", version=__version__, lifespan=lifespan)
    app.state.settings = settings
    app.state.engine = engine
    app.state.sessionmaker = factory
    app.state.vault = vault
    app.state.run_logs = RunLogStore(settings.log_dir, settings.log_max_bytes)
    app.state.background = loop

    @app.middleware("http")
    async def request_id(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        request.state.request_id = request.headers.get("X-Request-Id") or uuid.uuid4().hex
        response = await call_next(request)
        response.headers["X-Request-Id"] = request.state.request_id
        return response

    @app.get("/healthz", tags=["ops"])
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    # Added last = outermost: restore the proxied origin, then canonicalize (design §12.1).
    app.add_middleware(
        CanonicalRedirectMiddleware,
        server_url=settings.server_url,
        hsts_max_age=settings.hsts_max_age,
    )
    app.add_middleware(ProxyHeadersMiddleware, trusted=settings.trusted_proxies)

    install_error_handlers(app)
    routers = (auth.router, admin.router, team.router, notify.team_router, notify.admin_router)
    for router in (*routers, worker.router, hooks.router):
        app.include_router(router)
    spa.install(app, static_dir)  # last: its catch-all route must not shadow the API
    return app
