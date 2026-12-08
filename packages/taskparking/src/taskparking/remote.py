"""Client for a hosted TaskParking, used by a laptop's front ([remote]) and relay.

Talks plain JSON over HTTPS with an API token (from `taskparking token create`
on the hosted instance):

  POST {url}/api/rpc              {"method": ..., "params": {...}}  -> {"ok": true, "result": ...}
  GET  {url}/relay/jobs?machine=M&wait=S                           -> {"jobs": [...]}
  POST {url}/relay/jobs/{job_id}  {"ok": bool, "report": ...}

The token only goes to https URLs (or http on localhost, for tests).
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from taskparking.config import Config, require_secret

_MACHINE_CLEAN = re.compile(r"[^A-Za-z0-9._-]+")
LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class RemoteError(RuntimeError):
    def __init__(self, message: str, status: int | None = None, kind: str | None = None):
        super().__init__(message)
        self.status = status
        self.kind = kind


def machine_id(cfg: Config) -> str:
    raw = cfg.remote.machine or socket.gethostname() or "machine"
    m = _MACHINE_CLEAN.sub("-", raw).strip(".-_")[:64]
    return m or "machine"


def check_url(url: str) -> str:
    u = urllib.parse.urlsplit(url)
    if u.scheme == "https" or (u.scheme == "http" and (u.hostname or "") in LOCAL_HOSTS):
        return url.rstrip("/")
    raise RemoteError(f"[remote].url must be https:// (http only for localhost), not {url!r}")


class RemoteClient:
    def __init__(self, url: str, token: str, timeout: float = 60.0):
        self.url = check_url(url)
        if not token:
            raise RemoteError("[remote].token is empty")
        self.token = token
        self.timeout = timeout

    @classmethod
    def from_config(cls, cfg: Config) -> "RemoteClient":
        if not cfg.remote.url:
            raise RemoteError("[remote].url is not set")
        token = require_secret(cfg.remote.token, "[remote].token")
        if not token:
            raise RemoteError("[remote].token is not set (an API token from `taskparking token create`)")
        return cls(cfg.remote.url, token, cfg.remote.timeout_seconds)

    def _request(self, method: str, path: str, body: Any = None, timeout: float | None = None) -> Any:
        data = None if body is None else json.dumps(body, default=str).encode()
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json", "User-Agent": "taskparking"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout) as resp:  # noqa: S310 — checked URL
                raw = resp.read(64 * 1024 * 1024)
        except urllib.error.HTTPError as e:
            raw = e.read(1_000_000) if e.fp else b""
            try:
                err = json.loads(raw)
            except ValueError:
                err = {}
            raise RemoteError(err.get("error") or f"HTTP {e.code} from {self.url}", e.code, err.get("type")) from None
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
            raise RemoteError(f"cannot reach {self.url}: {getattr(e, 'reason', e)}") from None
        try:
            return json.loads(raw) if raw else None
        except ValueError as e:
            raise RemoteError(f"bad JSON from {self.url}") from e

    async def call(self, method: str, **params: Any) -> Any:
        out = await asyncio.to_thread(self._request, "POST", "/api/rpc", {"method": method, "params": params})
        if not isinstance(out, dict) or not out.get("ok"):
            raise RemoteError((out or {}).get("error", "remote call failed"), kind=(out or {}).get("type"))
        return out.get("result")

    async def relay_jobs(self, machine: str, wait_s: float) -> list[dict[str, Any]]:
        q = urllib.parse.urlencode({"machine": machine, "wait": f"{wait_s:g}"})
        out = await asyncio.to_thread(self._request, "GET", f"/relay/jobs?{q}", None, wait_s + 30)
        return list((out or {}).get("jobs") or [])

    async def relay_done(self, job_id: str, ok: bool, report: Any) -> Any:
        path = "/relay/jobs/" + urllib.parse.quote(job_id, safe="")
        return await asyncio.to_thread(self._request, "POST", path, {"ok": ok, "report": report})
