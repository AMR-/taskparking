"""Test waker: appends one JSON line per wake to a file (or an in-memory list)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from taskparking.wakers.base import WakeContext, Waker


class FakeWaker(Waker):
    name = "fake"

    def __init__(self, path: str | Path | None = None, fail: bool = False):
        self.path = Path(path) if path else None
        self.calls: list[dict[str, Any]] = []
        self.fail = fail

    async def fire(self, ctx: WakeContext) -> dict[str, Any]:
        rec = {"parked_id": ctx.parked.id, "outcome": ctx.outcome, "prompt": ctx.prompt}
        self.calls.append(rec)
        if self.path:
            with self.path.open("a") as f:
                f.write(json.dumps(rec) + "\n")
        if self.fail:
            raise RuntimeError("fake waker configured to fail")
        return {"waker": "fake", "count": len(self.calls)}
