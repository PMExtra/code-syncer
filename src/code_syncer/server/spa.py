"""Serving the built Web interface (design §15.1, ADR-0009).

``npm run build`` in ``web/`` writes into ``static/`` next to this module. Without a
build the routes below are not installed and those paths answer 404.
"""

from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import FileResponse
from starlette.middleware.gzip import GZipMiddleware
from starlette.responses import Response
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from code_syncer.server.errors import not_found

STATIC_DIR = Path(__file__).parent / "static"
GZIP_MIN = 1024  # bytes; smaller files gain too little (design §15.1)
# Paths that belong to the API and protocols: never answered with the interface.
RESERVED = ("api", "worker", "hooks", "healthz", "assets")
CSP = "; ".join(
    (
        "default-src 'self'",
        "script-src 'self'",
        "style-src 'self' 'unsafe-inline'",  # Element Plus sets inline styles
        "img-src 'self' data:",
        "font-src 'self' data:",
        "connect-src 'self'",
        "object-src 'none'",
        "base-uri 'self'",
        "form-action 'self'",
        "frame-ancestors 'none'",
    )
)
PAGE_HEADERS = {
    "Content-Security-Policy": CSP,
    "Cache-Control": "no-cache",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


class _HashedAssets(StaticFiles):
    """Built files carry a content hash in their names: cache them for good."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        response = await super().get_response(path, scope)
        if response.status_code == 200:
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
            response.headers["X-Content-Type-Options"] = "nosniff"
        return response


def install(app: FastAPI, static_dir: Path = STATIC_DIR) -> bool:
    """Serve the interface if it has been built; returns whether it was."""
    index = static_dir / "index.html"
    if not index.is_file():
        return False
    assets = static_dir / "assets"
    if assets.is_dir():
        # Only the built files are compressed: API responses may hold a CSRF token next
        # to content an attacker can influence, which compression would let them guess
        # (BREACH).
        files = GZipMiddleware(_HashedAssets(directory=assets), minimum_size=GZIP_MIN)
        app.mount("/assets", files, name="assets")

    @app.api_route("/{path:path}", methods=["GET", "HEAD"], include_in_schema=False)
    def page(path: str) -> FileResponse:
        if path.split("/", 1)[0] in RESERVED:
            raise not_found()  # an unknown API path stays a JSON 404
        return FileResponse(index, media_type="text/html", headers=PAGE_HEADERS)

    return True
