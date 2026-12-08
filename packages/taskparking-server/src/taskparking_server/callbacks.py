"""Ticket callbacks in the MCP Events webhook format (convention level 3, v1.2).

When a ticket finishes, the server POSTs one `ticket.finished` event to the caller's
`callback_url`:

    {"eventId": "<ticket_id>", "name": "ticket.finished", "timestamp": "<ISO 8601>",
     "data": <the check_ticket response>, "cursor": null}

With a `callback_secret` (a Standard Webhooks `whsec_` secret the caller made), the POST
carries `webhook-id`, `webhook-timestamp` and `webhook-signature` exactly as an Events
webhook delivery does (SEP-3415), plus `X-MCP-Subscription-Id: ticket:<ticket_id>`.
Without one it is sent unsigned. It differs from an `events/subscribe` delivery only in
how it was registered (arguments to the start tool, over the caller's own signed-in
connection) and in being one-shot.

Delivery rules follow the Events webhook profile: `https` only and globally routable
addresses only (both relaxable for local development), the address checked when
sending and connected to directly, no redirects, retries with backoff on network
errors, 408/425/429 and 5xx for up to about 15 minutes, never on other 4xx (410 and
413 included). The same `webhook-id` on every retry; a fresh timestamp and signature
each time.

Stdlib only. Any server can use `send_ticket_callback` with its own storage.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import secrets
import socket
import ssl
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

log = logging.getLogger("taskparking_server.callbacks")

TICKET_FINISHED = "ticket.finished"
SECRET_PREFIX = "whsec_"
MAX_BODY = 256 * 1024
# Seconds to wait before each attempt: 5 attempts within about 12 minutes.
RETRY_DELAYS = (0.0, 10.0, 60.0, 180.0, 480.0)
RETRYABLE_4XX = {408, 425, 429}


class CallbackRejected(ValueError):
    """The callback URL or secret can't be used (bad shape, http, private address)."""


@dataclass(frozen=True)
class CallbackPolicy:
    """allow_http / allow_private: for local development only (a TaskParking receiver on
    http://127.0.0.1). A hosted server keeps both off, so a caller can't point it at the
    server's own network."""

    allow_http: bool = False
    allow_private: bool = False
    timeout_s: float = 10.0
    retry_delays: tuple[float, ...] = RETRY_DELAYS


STRICT = CallbackPolicy()
LOCAL_DEV = CallbackPolicy(allow_http=True, allow_private=True)


# -- Standard Webhooks ------------------------------------------------------------------


def secret_key(secret: str) -> bytes:
    if not isinstance(secret, str) or not secret.startswith(SECRET_PREFIX):
        raise CallbackRejected("callback_secret must be a Standard Webhooks secret: whsec_<base64>")
    try:
        key = base64.b64decode(secret[len(SECRET_PREFIX):], validate=True)
    except binascii.Error:
        raise CallbackRejected("callback_secret must be whsec_ followed by base64") from None
    if not 24 <= len(key) <= 64:
        raise CallbackRejected("callback_secret must encode 24 to 64 bytes")
    return key


def sign(secret: str, message_id: str, timestamp: int, body: bytes) -> str:
    digest = hmac.new(secret_key(secret), f"{message_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(digest).decode()


def ticket_finished_event(check_response: dict[str, Any], finished_at: float) -> dict[str, Any]:
    ticket_id = str(check_response.get("ticket_id", ""))
    ts = datetime.fromtimestamp(finished_at, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    return {"eventId": ticket_id, "name": TICKET_FINISHED, "timestamp": ts, "data": check_response, "cursor": None}


# -- addresses -------------------------------------------------------------------------


def check_callback(url: str | None, secret: str | None, policy: CallbackPolicy) -> None:
    """Checks a start tool runs before accepting callback arguments (no network)."""
    if url is None:
        if secret is not None:
            raise CallbackRejected("callback_secret needs a callback_url")
        return
    parts = urlsplit(url)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise CallbackRejected("callback_url must be an absolute https URL")
    if parts.scheme == "http" and not policy.allow_http:
        raise CallbackRejected("callback_url must use https")
    if parts.username or parts.password:
        raise CallbackRejected("callback_url must not contain credentials")
    if secret is not None:
        secret_key(secret)
    try:
        ip = ipaddress.ip_address(parts.hostname)
    except ValueError:
        return  # a name: checked when sending, after it resolves
    if not policy.allow_private and not ip.is_global:
        raise CallbackRejected("callback_url points at a private or local address")


def _resolve(host: str, port: int, policy: CallbackPolicy) -> str:
    """One address to connect to, refusing non-global ones (checked at send time, so DNS
    rebinding between start and finish doesn't help)."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    for info in infos:
        addr = info[4][0]
        if policy.allow_private or ipaddress.ip_address(addr.split("%", 1)[0]).is_global:
            return addr
    raise CallbackRejected(f"{host} resolves only to private or local addresses")


def _post_once(url: str, body: bytes, headers: dict[str, str], policy: CallbackPolicy) -> int:
    """POST to the validated address with the original Host and TLS server name. No redirects."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    https = parts.scheme == "https"
    port = parts.port or (443 if https else 80)
    addr = _resolve(host, port, policy)
    sock = socket.create_connection((addr, port), timeout=policy.timeout_s)
    try:
        if https:
            sock = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        conn = http.client.HTTPConnection(host, port, timeout=policy.timeout_s)
        conn.sock = sock
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        host_header = host if parts.port is None else f"{host}:{parts.port}"
        if ":" in host and not host.startswith("["):
            host_header = f"[{host}]" if parts.port is None else f"[{host}]:{parts.port}"
        conn.request("POST", path, body=body, headers={**headers, "Host": host_header,
                                                       "Content-Length": str(len(body))})
        resp = conn.getresponse()
        resp.read(64 * 1024)
        return resp.status
    finally:
        sock.close()


# -- sending ---------------------------------------------------------------------------


def _headers(secret: str | None, message_id: str, body: bytes, subscription_id: str) -> dict[str, str]:
    headers = {"Content-Type": "application/json", "User-Agent": "taskparking-server"}
    if secret:
        ts = int(time.time())
        headers.update({"webhook-id": message_id, "webhook-timestamp": str(ts),
                        "webhook-signature": sign(secret, message_id, ts, body),
                        "X-MCP-Subscription-Id": subscription_id})
    return headers


async def send_ticket_callback(url: str, secret: str | None, check_response: dict[str, Any], finished_at: float,
                               policy: CallbackPolicy = STRICT) -> dict[str, Any]:
    """POST the ticket.finished event, retrying as the module docstring says.
    Returns {"delivered": bool, "status": int|None, "attempts": n, "error"?}. Never raises."""
    try:
        check_callback(url, secret, policy)
    except CallbackRejected as e:
        return {"delivered": False, "status": None, "attempts": 0, "error": str(e)}
    body = json.dumps(ticket_finished_event(check_response, finished_at), default=str).encode()
    if len(body) > MAX_BODY:
        return {"delivered": False, "status": None, "attempts": 0,
                "error": f"event is larger than {MAX_BODY} bytes; the caller should use check_ticket"}
    message_id = "msg_" + secrets.token_hex(16)  # reused across retries so the receiver can drop repeats
    subscription_id = "ticket:" + str(check_response.get("ticket_id", ""))
    status: int | None = None
    error = ""
    attempts = 0
    for delay in policy.retry_delays:
        if delay:
            await asyncio.sleep(delay)
        attempts += 1
        try:
            status = await asyncio.to_thread(_post_once, url, body, _headers(secret, message_id, body, subscription_id),
                                             policy)
        except CallbackRejected as e:
            return {"delivered": False, "status": None, "attempts": attempts, "error": str(e)}
        except (OSError, http.client.HTTPException) as e:
            status, error = None, f"{type(e).__name__}: {e}"
            continue
        if 200 <= status < 300:
            return {"delivered": True, "status": status, "attempts": attempts}
        if 400 <= status < 500 and status not in RETRYABLE_4XX:
            return {"delivered": False, "status": status, "attempts": attempts,
                    "error": f"receiver answered {status}; not retried"}
        error = f"receiver answered {status}"
    log.warning("callback to %s gave up after %d attempts: %s", urlsplit(url).hostname, attempts, error)
    return {"delivered": False, "status": status, "attempts": attempts, "error": error}
