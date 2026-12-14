"""Command line entry points: server, worker, all-in-one, admin, migrate.

Flags are optional overrides of the deployment configuration (design §17):
each one names the setting path it overrides.
"""

from __future__ import annotations

import argparse
import logging
import signal
import sys
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING

from code_syncer import __version__

if TYPE_CHECKING:
    from fastapi import FastAPI

    from code_syncer.config import Config
    from code_syncer.server.config import Settings

log = logging.getLogger("code_syncer.cli")

# argparse dest -> setting path (design §17.4). Flags left unset do not override.
SERVER_FLAGS = {
    "data_dir": "data_dir",
    "host": "server.host",
    "port": "server.port",
    "server_url": "server.url",
    "tls_cert": "server.tls.cert",
    "tls_key": "server.tls.key",
}
WORKER_FLAGS = {
    "server_url": "worker.server_url",
    "cache_dir": "worker.cache_dir",
    "concurrency": "worker.concurrency",
    "tls_verify": "worker.tls.verify",
    "ca_file": "worker.tls.ca_file",
}
ADMIN_FLAGS = {"data_dir": "data_dir"}


def _config(args: argparse.Namespace, flags: dict[str, str]) -> Config:
    from code_syncer.config import load_config

    overrides = {path: getattr(args, dest, None) for dest, path in flags.items()}
    return load_config(args.config, overrides)


def _settings(config: Config) -> Settings:
    from code_syncer.server.config import Settings

    return Settings.from_config(config)


def _serving_settings(config: Config) -> Settings:
    """Settings for server/all-in-one, after the §12.1 start-up checks."""
    from code_syncer.server.net import check_network_config

    settings = _settings(config)
    for warning in check_network_config(
        bind_host=config.server.host,
        server_url=settings.server_url,
        tls_cert=settings.tls_cert,
        tls_key=settings.tls_key,
        trusted_proxies=settings.trusted_proxies,
        hsts_max_age=settings.hsts_max_age,
    ):
        log.warning("%s", warning)
    return settings


# uvicorn's exit status when the server could not start (uvicorn.main.STARTUP_FAILURE).
STARTUP_FAILURE = 3


def _run_uvicorn(
    app: FastAPI,
    config: Config,
    settings: Settings,
    before_exit: Callable[[], None] | None = None,
) -> None:
    """Serve until Ctrl+C or SIGTERM. ``before_exit`` runs first, while still serving:
    the built-in Worker reports its interrupted runs to this server (design §9.3)."""
    import uvicorn

    exiting = threading.Event()

    class Server(uvicorn.Server):
        draining = False

        def handle_exit(self, sig: int, frame: object) -> None:
            if before_exit is None or self.draining or self.should_exit:
                # Again while draining: stop serving now (and once more: force).
                super().handle_exit(sig, frame)  # type: ignore[arg-type]
                return
            # Only flags here: this runs on the event loop's thread, which must keep
            # serving the reports (and may be inside threading code itself).
            self.draining = True
            exiting.set()

    server = Server(
        uvicorn.Config(
            app,
            host=config.server.host,
            port=config.server.port,
            log_level="info",
            # Forwarding headers are handled by ProxyHeadersMiddleware (design §12.1).
            proxy_headers=False,
            forwarded_allow_ips="",
            ssl_certfile=str(settings.tls_cert) if settings.native_tls else None,
            ssl_keyfile=str(settings.tls_key) if settings.native_tls else None,
        )
    )

    def drain(before: Callable[[], None]) -> None:
        exiting.wait()
        try:
            before()
        finally:
            server.should_exit = True  # never force_exit: the shutdown stays graceful

    if before_exit is not None:
        threading.Thread(target=drain, args=(before_exit,), name="drain", daemon=True).start()
    server.run()
    if not server.started:
        sys.exit(STARTUP_FAILURE)


def _print_initial_admin(app: FastAPI) -> None:
    from code_syncer.server.bootstrap import ensure_initial_admin

    with app.state.sessionmaker() as db:
        created = ensure_initial_admin(db)
    if created:
        username, password = created
        print("=" * 64, flush=True)
        print("Initial platform administrator created (change on first login):", flush=True)
        print(f"  username: {username}", flush=True)
        print(f"  password: {password}", flush=True)
        print("=" * 64, flush=True)


def cmd_server(args: argparse.Namespace) -> int:
    from code_syncer.server.app import create_app

    config = _config(args, SERVER_FLAGS)
    settings = _serving_settings(config)
    app = create_app(settings)
    _print_initial_admin(app)
    _run_uvicorn(app, config, settings)
    return 0


def _builtin_worker_host(bind_host: str) -> str:
    """Address of this machine the built-in worker dials (design §10.1).

    A wildcard bind is reached through loopback. A specific address is dialled as is:
    the server listens nowhere else, and traffic to an own address stays on the host.
    """
    host = bind_host.strip("[]")
    if host in ("", "0.0.0.0"):  # noqa: S104 - recognising the wildcard, not binding to it
        return "127.0.0.1"
    if host == "::":
        return "[::1]"
    return f"[{host}]" if ":" in host else host


def _require_git() -> None:
    """A worker without a usable git fails every run: refuse to start instead."""
    from code_syncer.core.net import ConfigError
    from code_syncer.worker.git import git_version_problem

    problem = git_version_problem()
    if problem is not None:
        raise ConfigError(problem)


def cmd_all_in_one(args: argparse.Namespace) -> int:
    from code_syncer.server.app import create_app
    from code_syncer.server.bootstrap import ensure_builtin_worker
    from code_syncer.worker.agent import STOP_REPORT_SECONDS, WorkerAgent
    from code_syncer.worker.client import WorkerClient
    from code_syncer.worker.tls import MODE_LOOPBACK_HTTP, TlsSetup, builtin_pinned

    config = _config(args, SERVER_FLAGS)
    _require_git()
    settings = _serving_settings(config)
    app = create_app(settings)
    _print_initial_admin(app)
    with app.state.sessionmaker() as db:
        token = ensure_builtin_worker(db)

    host = _builtin_worker_host(config.server.host)
    if settings.tls_cert is not None and settings.native_tls:
        tls = builtin_pinned(settings.tls_cert.read_text())
        base_url = f"https://{host}:{config.server.port}"
    else:
        tls = TlsSetup(verify=True, mode=MODE_LOOPBACK_HTTP)
        base_url = f"http://{host}:{config.server.port}"
    client = WorkerClient(base_url, token, verify=tls.verify, tls_mode=tls.mode, local=True)
    agent = WorkerAgent(client, settings.data_dir / "cache")
    stop = threading.Event()
    worker_thread = threading.Thread(
        target=agent.run_forever, args=(stop,), name="worker", daemon=True
    )
    worker_thread.start()

    def stop_worker() -> None:
        log.info("stopping the built-in worker")
        stop.set()
        # Its runs end and report within STOP_REPORT_SECONDS (design §9.3).
        worker_thread.join(timeout=STOP_REPORT_SECONDS + 5)
        if worker_thread.is_alive():
            log.warning("the built-in worker did not stop in time")
        else:
            log.info("built-in worker stopped")

    try:
        _run_uvicorn(app, config, settings, before_exit=stop_worker)
    finally:
        stop.set()
        worker_thread.join(timeout=10)
    return 0


def cmd_worker(args: argparse.Namespace) -> int:
    from code_syncer.config import read_secret
    from code_syncer.core.net import ConfigError
    from code_syncer.worker.agent import WorkerAgent
    from code_syncer.worker.client import WorkerClient
    from code_syncer.worker.tls import worker_tls

    _require_git()
    worker = _config(args, WORKER_FLAGS).worker
    if not worker.server_url:
        raise ConfigError("worker.server_url is required (--server-url)")
    token = read_secret(worker.token, worker.token_file, "worker.token")
    if not token:
        raise ConfigError("worker.token or worker.token_file is required")
    tls = worker_tls(
        worker.server_url, worker.tls.verify, worker.tls.ca_file, worker.tls.insecure_ack
    )
    agent = WorkerAgent(
        WorkerClient(worker.server_url, token, verify=tls.verify, tls_mode=tls.mode),
        worker.cache_dir.resolve(),
        max_concurrency=worker.concurrency,
    )
    stop = threading.Event()
    try:
        agent.run_forever(stop)
    except KeyboardInterrupt:
        stop.set()
    return 0


def cmd_reset_password(args: argparse.Namespace) -> int:
    from code_syncer.server import migrate
    from code_syncer.server.bootstrap import reset_password
    from code_syncer.server.db import make_engine, make_sessionmaker

    settings = _settings(_config(args, ADMIN_FLAGS))
    engine = make_engine(settings.database_url)
    migrate.upgrade(engine)
    with make_sessionmaker(engine)() as db:
        try:
            password = reset_password(db, args.username)
        except LookupError as exc:
            print(str(exc), file=sys.stderr)
            return 1
    print(f"New password for {args.username} (change on next login): {password}")
    return 0


def cmd_migrate(args: argparse.Namespace) -> int:
    from code_syncer.server import migrate
    from code_syncer.server.db import make_engine

    settings = _settings(_config(args, ADMIN_FLAGS))
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    migrate.upgrade(make_engine(settings.database_url))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="code-syncer")
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--config", default=None, help="YAML config file; default: $CODE_SYNCER_CONFIG"
        )

    def data_dir(p: argparse.ArgumentParser) -> None:
        p.add_argument("--data-dir", default=None, help="data_dir")

    def server_args(p: argparse.ArgumentParser) -> None:
        common(p)
        data_dir(p)
        p.add_argument("--host", default=None, help="server.host (default 127.0.0.1)")
        p.add_argument("--port", type=int, default=None, help="server.port (default 8080)")
        p.add_argument("--server-url", default=None, help="server.url: public URL")
        p.add_argument("--tls-cert", default=None, help="server.tls.cert: PEM certificate chain")
        p.add_argument("--tls-key", default=None, help="server.tls.key: PEM private key")

    p = sub.add_parser("server", help="run the Server (API, scheduler)")
    server_args(p)
    p.set_defaults(func=cmd_server)

    p = sub.add_parser("all-in-one", help="run Server and a built-in Worker in one process")
    server_args(p)
    p.set_defaults(func=cmd_all_in_one)

    p = sub.add_parser("worker", help="run a Worker (token: worker.token / worker.token_file)")
    common(p)
    p.add_argument("--server-url", default=None, help="worker.server_url")
    p.add_argument("--cache-dir", default=None, help="worker.cache_dir (default ./cache)")
    p.add_argument("--concurrency", type=int, default=None, help="worker.concurrency (default 4)")
    p.add_argument(
        "--tls-verify",
        choices=["ca", "none"],
        default=None,
        help="worker.tls.verify (default ca; none also needs worker.tls.insecure_ack)",
    )
    p.add_argument("--ca-file", default=None, help="worker.tls.ca_file: CA bundle to trust")
    p.set_defaults(func=cmd_worker)

    p = sub.add_parser("migrate", help="apply database migrations")
    common(p)
    data_dir(p)
    p.set_defaults(func=cmd_migrate)

    admin = sub.add_parser("admin", help="administrative commands")
    admin_sub = admin.add_subparsers(dest="admin_command", required=True)
    p = admin_sub.add_parser("reset-password", help="reset a user's password")
    p.add_argument("username")
    common(p)
    data_dir(p)
    p.set_defaults(func=cmd_reset_password)
    return parser


def main(argv: list[str] | None = None) -> int:
    from code_syncer.core.net import ConfigError

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    args = build_parser().parse_args(argv)
    service = args.command in SERVICES
    # systemctl stop and docker stop send SIGTERM: a service stops as on Ctrl+C, so a
    # Worker ends its runs and reports them (design §9.3) instead of dying on the spot.
    # Ctrl+Break on Windows likewise (ADR-0026); uvicorn takes it over while serving
    # but raises it again after its shutdown, which would otherwise end the process.
    if service and threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _terminate)
        if sys.platform == "win32":
            signal.signal(signal.SIGBREAK, _terminate)
    try:
        return int(args.func(args))
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        # Stopping a service is its normal end; an interrupted command has failed.
        return 0 if service else 130


SERVICES = ("server", "worker", "all-in-one")


def _terminate(signum: int, frame: object) -> None:
    raise KeyboardInterrupt


if __name__ == "__main__":
    raise SystemExit(main())
