"""Webhook receiver: POST /hooks/{provider}/{public_id}, outside /api/v1 (design §9.6)."""

from __future__ import annotations

from fastapi import APIRouter, Request
from starlette.concurrency import run_in_threadpool

from code_syncer.server.deps import Db
from code_syncer.server.errors import ApiError
from code_syncer.server.services import webhooks as webhook_service

router = APIRouter(prefix="/hooks", tags=["webhooks"])


async def _read_body(request: Request) -> bytes:
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > webhook_service.MAX_BODY:
        raise ApiError(413, "PAYLOAD_TOO_LARGE", "webhook payload too large")
    body = bytearray()
    async for chunk in request.stream():
        body += chunk
        if len(body) > webhook_service.MAX_BODY:
            raise ApiError(413, "PAYLOAD_TOO_LARGE", "webhook payload too large")
    return bytes(body)


@router.post("/{provider}/{public_id}")
async def receive(provider: str, public_id: str, request: Request, db: Db) -> dict[str, str]:
    """The same answer whether or not the delivery started a run (REQ-TRG-03)."""
    body = await _read_body(request)
    headers = {k.lower(): v for k, v in request.headers.items()}
    source = request.client.host if request.client else ""

    def handle() -> None:
        webhook_service.receive(db, provider, public_id, headers, body, source)
        db.commit()

    await run_in_threadpool(handle)
    return {"status": "ok"}
