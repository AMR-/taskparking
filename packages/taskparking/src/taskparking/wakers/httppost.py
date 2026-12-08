"""Small stdlib HTTP POST helper with retries, shared by the HTTP wakers and notifications."""

from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any

RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}


class PostError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, body: Any = None):
        super().__init__(message)
        self.status = status
        self.body = body


@dataclass
class PostResult:
    status: int
    body: Any  # parsed JSON, the raw text, or None
    attempts: int


def _post_once(url: str, data: bytes, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 — URLs come from local config only
            return resp.status, resp.read(1_000_000)
    except urllib.error.HTTPError as e:
        return e.code, e.read(100_000) if e.fp else b""


def _parse(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace")[:2000]


def post_json_sync(url: str, payload: Any, headers: dict[str, str] | None = None, timeout: float = 20.0,
                   retries: int = 3, backoff_s: float = 2.0, body: bytes | None = None) -> PostResult:
    """POST JSON. Retries connection errors and 408/425/429/5xx with exponential backoff.
    Raises PostError on a final failure (including any non-2xx)."""
    data = body if body is not None else json.dumps(payload, default=str).encode()
    hdrs = {"Content-Type": "application/json", "User-Agent": "taskparking", **(headers or {})}
    attempts = max(1, int(retries))
    last: PostError | None = None
    for n in range(1, attempts + 1):
        try:
            status, raw = _post_once(url, data, hdrs, timeout)
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            last = PostError(f"POST failed: {type(e).__name__}: {getattr(e, 'reason', e)}")
        else:
            if 200 <= status < 300:
                return PostResult(status, _parse(raw), n)
            last = PostError(f"HTTP {status}", status, _parse(raw))
            if status not in RETRY_STATUS:
                raise last
        if n < attempts:
            time.sleep(backoff_s * (2 ** (n - 1)))
    assert last is not None
    raise last


async def post_json(url: str, payload: Any, headers: dict[str, str] | None = None, timeout: float = 20.0,
                    retries: int = 3, backoff_s: float = 2.0, body: bytes | None = None) -> PostResult:
    return await asyncio.to_thread(post_json_sync, url, payload, headers, timeout, retries, backoff_s, body)
