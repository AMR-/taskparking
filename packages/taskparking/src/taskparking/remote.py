"""Client for a hosted TaskParking, used by a laptop's front ([remote]) and relay.

Talks plain JSON over HTTPS with an API token (from `taskparking token create`
on the hosted instance):

  POST {url}/api/rpc              {"method": ..., "params": {...}}  -> {"ok": true, "result": ...}
  GET  {url}/relay/jobs?machine=M&wait=S                           -> {"jobs": [...]}
  POST {url}/relay/jobs/{job_id}  {"ok": bool, "report": ...}

The token goes only to the configured HTTPS origin (or HTTP loopback for local development).
Redirects are never followed.
"""

from __future__ import annotations

import asyncio
import http.client
import json
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from taskparking.config import Config, MissingSecret, require_secret
from taskparking.wakers.httppost import https_base_url, open_without_redirects

_MACHINE_CLEAN = re.compile(r"[^A-Za-z0-9._-]+")
MAX_RESPONSE_BYTES = 64 * 1024 * 1024
MAX_ERROR_BYTES = 1_000_000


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
    try:
        return https_base_url(url)
    except ValueError:
        raise RemoteError("[remote].url must be an HTTPS origin (HTTP only on loopback)") from None


def _error_fields(body: Any) -> tuple[str | None, str | None]:
    if not isinstance(body, dict):
        return None, None
    error, kind = body.get("error"), body.get("type")
    return error if isinstance(error, str) else None, kind if isinstance(kind, str) else None


class RemoteClient:
    def __init__(self, url: str, token: str, timeout: float = 60.0):
        self.url = check_url(url)
        if not token or not token.isascii() or any(not 33 <= ord(c) <= 126 for c in token):
            raise RemoteError("[remote].token must be a non-empty bearer token without whitespace")
        self.token = token
        self.timeout = timeout

    @classmethod
    def from_config(cls, cfg: Config) -> "RemoteClient":
        if not cfg.remote.url:
            raise RemoteError("[remote].url is not set")
        try:
            token = require_secret(cfg.remote.token, "[remote].token")
        except MissingSecret as e:
            raise RemoteError(str(e)) from None
        if not token:
            raise RemoteError("[remote].token is not set (an API token from `taskparking token create`)")
        return cls(cfg.remote.url, token, cfg.remote.timeout_seconds)

    def _request(self, method: str, path: str, body: Any = None, timeout: float | None = None) -> Any:
        try:
            data = None if body is None else json.dumps(body, default=str, allow_nan=False).encode()
        except (ValueError, RecursionError):
            raise RemoteError("request must be finite JSON") from None
        headers = {"Authorization": f"Bearer {self.token}", "Accept": "application/json", "User-Agent": "taskparking"}
        if data is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)
        try:
            with open_without_redirects(req, timeout or self.timeout) as resp:
                status = resp.status
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as e:
            with e:
                if 300 <= e.code < 400:
                    raise RemoteError(f"HTTP {e.code} from {self.url}: redirect refused", e.code) from None
                try:
                    raw = e.read(MAX_ERROR_BYTES + 1) if e.fp else b""
                    err = json.loads(raw) if raw and len(raw) <= MAX_ERROR_BYTES else None
                except (ValueError, RecursionError, OSError, http.client.HTTPException):
                    err = None
            message, kind = _error_fields(err)
            raise RemoteError(message or f"HTTP {e.code} from {self.url}", e.code, kind) from None
        except (OSError, http.client.HTTPException) as e:
            raise RemoteError(f"cannot reach {self.url}: {getattr(e, 'reason', e)}") from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise RemoteError(f"response from {self.url} is too large", status)
        try:
            return json.loads(raw) if raw else None
        except (ValueError, RecursionError):
            raise RemoteError(f"bad JSON from {self.url}", status) from None

    async def call(self, method: str, **params: Any) -> Any:
        out = await asyncio.to_thread(self._request, "POST", "/api/rpc", {"method": method, "params": params})
        if not isinstance(out, dict) or out.get("ok") is not True:
            message, kind = _error_fields(out)
            raise RemoteError(message or "remote call failed", kind=kind)
        return out.get("result")

    async def relay_jobs(self, machine: str, wait_s: float) -> list[dict[str, Any]]:
        q = urllib.parse.urlencode({"machine": machine, "wait": f"{wait_s:g}"})
        out = await asyncio.to_thread(self._request, "GET", f"/relay/jobs?{q}", None, wait_s + 30)
        jobs = out.get("jobs") if isinstance(out, dict) else None
        if not isinstance(jobs, list) or not all(isinstance(job, dict) for job in jobs):
            raise RemoteError("invalid relay jobs response")
        return jobs

    async def relay_done(self, job_id: str, ok: bool, report: Any) -> Any:
        path = "/relay/jobs/" + urllib.parse.quote(job_id, safe="")
        return await asyncio.to_thread(self._request, "POST", path, {"ok": ok, "report": report})
