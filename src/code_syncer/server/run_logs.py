"""Run logs stored as gzip files under the data dir (design §14.3)."""

from __future__ import annotations

import gzip
from datetime import datetime
from pathlib import Path


class RunLogStore:
    def __init__(self, root: Path) -> None:
        self.root = root

    def relative_path(self, run_id: str, created_at: datetime) -> str:
        return f"{created_at:%Y}/{created_at:%m}/{run_id}.log.gz"

    def append(self, relative: str, text: str) -> int:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        data = text.encode()
        # Concatenated gzip members are a valid gzip stream.
        with gzip.open(path, "ab") as fh:
            fh.write(data)
        return len(data)

    def read(self, relative: str | None) -> str:
        if not relative:
            return ""
        path = self.root / relative
        if not path.exists():
            return ""
        with gzip.open(path, "rb") as fh:
            return fh.read().decode(errors="replace")
