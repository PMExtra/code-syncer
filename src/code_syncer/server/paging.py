"""Opaque keyset cursors for list endpoints (design §15)."""

from __future__ import annotations

import base64
import json
from datetime import datetime

from code_syncer.server.errors import unprocessable


def encode_cursor(stamp: datetime, row_id: str) -> str:
    return base64.urlsafe_b64encode(f"{stamp.isoformat()}|{row_id}".encode()).decode()


def decode_cursor(cursor: str) -> tuple[datetime, str]:
    try:
        stamp, row_id = base64.urlsafe_b64decode(cursor.encode()).decode().split("|", 1)
        parsed = datetime.fromisoformat(stamp)
    except ValueError as exc:
        raise unprocessable("invalid cursor") from exc
    if parsed.tzinfo is None:  # the database layer refuses naive times (UTCDateTime)
        raise unprocessable("invalid cursor")
    return parsed, row_id


def encode_keys(*values: str) -> str:
    """Opaque keyset cursor over several string columns."""
    return base64.urlsafe_b64encode(json.dumps(values).encode()).decode()


def decode_keys(cursor: str, count: int) -> list[str]:
    try:
        values = json.loads(base64.urlsafe_b64decode(cursor.encode()))
    except ValueError as exc:
        raise unprocessable("invalid cursor") from exc
    if not isinstance(values, list) or len(values) != count:
        raise unprocessable("invalid cursor")
    return [str(v) for v in values]
