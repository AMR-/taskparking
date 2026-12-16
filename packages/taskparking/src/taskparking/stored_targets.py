"""Stored delivery destinations: validated inputs and encrypted credentials."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import re
import uuid
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from cryptography.fernet import Fernet, InvalidToken
from taskparking_server.callbacks import CallbackRejected, post_public_https, validate_public_https

from taskparking.config import HostedTargetsConfig
from taskparking.contacts import BUILTIN_METHODS, METHOD_RE

if TYPE_CHECKING:
    from taskparking.wakers.httppost import PostResult

CHATGPT_API = "https://api.chatgpt.com"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
TRIGGER = re.compile(r"[A-Za-z0-9_]{1,256}")
TIMEOUT = 5.0
TYPES = {"power_automate", "chatgpt", "webhook"}


def _cipher() -> Fernet:
    key = os.environ.get("TASKPARKING_SECRETS_KEY")
    if not key:
        raise ValueError("TASKPARKING_SECRETS_KEY must be set to store or use destination secrets")
    try:
        return Fernet(key.encode())
    except ValueError:
        raise ValueError("TASKPARKING_SECRETS_KEY is not a valid Fernet key") from None


def _hosts(cfg: HostedTargetsConfig, kind: str) -> tuple[str, ...]:
    hosts = cfg.allowed_hosts.get(kind, [])
    if not isinstance(hosts, list) or not all(isinstance(h, str) and h.strip() for h in hosts):
        raise ValueError("allowed_hosts must contain lists of host names")
    return tuple(h.strip().lower().rstrip(".") for h in hosts)


async def prepare_target(cfg: HostedTargetsConfig, tenant: str, user_id: str | None,
                         name: str, body: dict[str, Any], now: float,
                         previous: dict[str, Any] | None = None) -> dict[str, Any]:
    kind, typ, spec = (body.get(key) for key in ("kind", "type", "spec"))
    reserved_target = kind == "target" and name in {"notify", "relay", "command", "webhook"}
    if not NAME.fullmatch(name) or reserved_target:
        raise ValueError("invalid or reserved destination name")
    if kind not in ("target", "notify_route") or not isinstance(typ, str) or typ not in TYPES:
        raise ValueError("unknown destination kind or type")
    if kind == "notify_route" and (typ != "webhook" or not METHOD_RE.fullmatch(name) or name in BUILTIN_METHODS):
        raise ValueError("notification routes require a webhook and a non-reserved method name")
    if set(body) - {"kind", "type", "spec", "secret"} or not isinstance(spec, dict):
        raise ValueError("expected kind, type, spec and optional secret")
    fields = {"trigger_id", "conversation", "api_base"} if typ == "chatgpt" else {"url"}
    if set(spec) - fields or any(not isinstance(v, str) or not v or len(v) > 4096 or "${" in v for v in spec.values()):
        raise ValueError("invalid destination spec or unsupported environment reference")
    secret = body.get("secret")
    if "secret" not in body and previous and previous["type"] == typ and previous["kind"] == kind:
        secret = StoredDestination(previous, cfg).private().get("secret")
    if secret is not None and (not isinstance(secret, str) or not secret or len(secret) > 4096
                               or any(ord(c) < 32 or ord(c) == 127 for c in secret)):
        raise ValueError("secret must be a non-empty string or null")
    if typ == "power_automate" and secret is not None:
        raise ValueError("put the capability in the destination URL for this type")
    if typ == "chatgpt" and (not TRIGGER.fullmatch(spec.get("trigger_id", "")) or not secret
                             or not secret.isascii() or " " in secret
                             or spec.get("conversation", "park") not in {"park", "none"}):
        raise ValueError("this target needs trigger_id, a token in secret, and conversation = park or none")
    url = spec.get("api_base", CHATGPT_API) if typ == "chatgpt" else spec.get("url")
    if not url:
        raise ValueError("destination spec needs url")
    from taskparking.wakers.httppost import absolute_http_url

    try:
        parts = absolute_http_url(url)
    except ValueError:
        raise ValueError("invalid destination URL") from None
    if typ == "chatgpt" and "?" in url:
        raise ValueError("api_base cannot contain a query")
    try:
        await asyncio.wait_for(asyncio.to_thread(validate_public_https, url, _hosts(cfg, typ)), TIMEOUT)
    except (CallbackRejected, OSError, TimeoutError):
        raise ValueError("destination must resolve to allowed public HTTPS addresses") from None
    # Treat custom paths and queries as capabilities, even when no explicit secret was supplied.
    safe_spec = dict(spec)
    private = {}
    if parts.path not in ("", "/") or "?" in url:
        key = "api_base" if typ == "chatgpt" else "url"
        private[key] = safe_spec.pop(key)
    if secret is not None:
        private["secret"] = secret
    return {"id": uuid.uuid4().hex, "tenant": tenant, "user_id": user_id, "name": name, "kind": kind,
            "type": typ, "spec_json": json.dumps(safe_spec), "created_at": now,
            "secret_ciphertext": _cipher().encrypt(json.dumps(private).encode()).decode() if private else None}


def public_target(row: dict[str, Any]) -> dict[str, Any]:
    spec = {k: v for k, v in json.loads(row["spec_json"]).items() if k not in {"url", "api_base"}}
    out = {k: row[k] for k in ("id", "tenant", "user_id", "name", "kind", "type", "created_at")}
    return {**out, "spec": spec, "set": row["secret_ciphertext"] is not None}


@dataclass(frozen=True)
class StoredDestination:
    row: dict[str, Any]
    cfg: HostedTargetsConfig

    def private(self) -> dict[str, str]:
        if not self.row["secret_ciphertext"]:
            return {}
        try:
            return json.loads(_cipher().decrypt(self.row["secret_ciphertext"].encode()))
        except InvalidToken:
            raise ValueError("cannot decrypt stored destination; check TASKPARKING_SECRETS_KEY") from None

    def spec(self) -> dict[str, Any]:
        return {**json.loads(self.row["spec_json"]), **self.private()}

    async def post(self, url: str, payload: Any, headers: dict | None = None, *,
                   body: bytes | None = None, **_: Any) -> PostResult:
        from taskparking.wakers.httppost import PostError, PostResult

        data = body if body is not None else json.dumps(payload, default=str).encode()
        try:
            status = await asyncio.wait_for(
                asyncio.to_thread(post_public_https, url, data, {"Content-Type": "application/json",
                                  "User-Agent": "taskparking", **(headers or {})},
                                  allowed_hosts=_hosts(self.cfg, self.row["type"]), timeout=TIMEOUT),
                timeout=TIMEOUT,
            )
        except (CallbackRejected, OSError, TimeoutError, ValueError, http.client.HTTPException):
            raise PostError("stored destination refused or unreachable") from None
        if not 200 <= status < 300:
            raise PostError(f"stored destination returned HTTP {status}", status)
        # Do not expose a receiver response that may echo its authorization or capability URL.
        return PostResult(status, None, 1)
