"""Small stdlib HTTP POST helper with retries, shared by the HTTP wakers and notifications."""

from __future__ import annotations

import asyncio
import json
import re
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any
from urllib.parse import SplitResult, urlsplit

RETRY_STATUS = {408, 425, 429, 500, 502, 503, 504}
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


def absolute_http_url(url: str) -> SplitResult:
    if not isinstance(url, str) or re.search(r"[\s\\\x00-\x1f\x7f]", url) or "#" in url:
        raise ValueError("expected an absolute HTTP(S) URL without userinfo or a fragment")
    parts = urlsplit(url)
    if (parts.scheme not in {"http", "https"} or not parts.hostname or parts.username is not None
            or parts.netloc.endswith(":") or parts.port == 0
            or not re.fullmatch(r"[a-zA-Z0-9._:-]+", parts.hostname)
            or (parts.netloc.startswith("[") and not re.fullmatch(r"\[[^\]]+\](?::[0-9]+)?", parts.netloc))):
        raise ValueError("expected an absolute HTTP(S) URL without userinfo or a fragment")
    return parts


def https_base_url(url: str, *, allow_path: bool = False) -> str:
    parts = absolute_http_url(url)
    if ((parts.scheme != "https" and parts.hostname not in LOCAL_HOSTS)
            or "?" in url or (not allow_path and parts.path not in ("", "/"))):
        raise ValueError("expected an HTTPS base URL without a query (HTTP only on loopback)")
    return url.rstrip("/")


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def http_error_302(self, req, fp, code, msg, headers):
        raise urllib.error.HTTPError(req.full_url, code, msg, headers, fp)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def open_without_redirects(req: urllib.request.Request, timeout: float):
    if urlsplit(req.full_url).hostname in LOCAL_HOSTS:
        # A local-development credential must not go through an environment-configured HTTP proxy.
        opener = urllib.request.build_opener(NoRedirect(), urllib.request.ProxyHandler({}))
    else:
        opener = urllib.request.build_opener(NoRedirect())
    return opener.open(req, timeout=timeout)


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
        with open_without_redirects(req, timeout) as resp:
            return resp.status, resp.read(1_000_000)
    except urllib.error.HTTPError as e:
        with e:
            return e.code, e.read(100_000) if e.fp and not 300 <= e.code < 400 else b""


def _parse(raw: bytes) -> Any:
    if not raw:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return raw.decode("utf-8", "replace")[:2000]


def post_json_sync(url: str, payload: Any, headers: dict[str, str] | None = None, timeout: float = 20.0,
                   retries: int = 3, backoff_s: float = 2.0, body: bytes | None = None) -> PostResult:
    """POST JSON without redirects. Retry connection errors and RETRY_STATUS with exponential backoff.
    Raises PostError on a final failure (including any non-2xx)."""
    try:
        absolute_http_url(url)
    except ValueError:
        raise PostError("invalid POST URL") from None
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
