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
addresses only (both relaxable for local development, or for an exact origin listed
in `CallbackPolicy.allowed_origins`), the address checked when sending and connected
to directly, no redirects, retries with backoff on network errors, 408/425/429 and
5xx for up to about 15 minutes, never on other 4xx (410 and 413 included). The same
`webhook-id` on every retry; a fresh timestamp and signature each time.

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
import math
import secrets
import socket
import ssl
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import SplitResult, urlsplit

log = logging.getLogger("taskparking_server.callbacks")

TICKET_FINISHED = "ticket.finished"
SECRET_PREFIX = "whsec_"
MAX_BODY = 256 * 1024
# Seconds to wait before each attempt: 5 attempts within about 12 minutes.
RETRY_DELAYS = (0.0, 10.0, 60.0, 180.0, 480.0)
RETRYABLE_4XX = {408, 425, 429}


class CallbackRejected(ValueError):
    """The callback URL or secret can't be used (bad shape, http, private address)."""


class _CallbackBusy(RuntimeError):
    pass


def callback_origin(url: str) -> str:
    """Canonical scheme://host:port for an absolute HTTP(S) origin."""
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname or parts.username or parts.password:
        raise ValueError("callback origin must be an absolute HTTP(S) origin")
    if parts.path not in ("", "/") or parts.query or parts.fragment or parts.port == 0:
        raise ValueError("callback origin must not include a path, query, or fragment")
    host = parts.hostname.rstrip(".").lower()
    port = parts.port or (443 if parts.scheme == "https" else 80)
    rendered = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{rendered}:{port}"


def _request_origin(parts: SplitResult) -> str:
    host = (parts.hostname or "").rstrip(".").lower()
    port = parts.port or (443 if parts.scheme == "https" else 80)
    rendered = f"[{host}]" if ":" in host else host
    return f"{parts.scheme}://{rendered}:{port}"


@dataclass(frozen=True)
class CallbackPolicy:
    """allow_http / allow_private: for local development only (a TaskParking receiver on
    http://127.0.0.1). A hosted server keeps both off, so a caller can't point it at the
    server's own network. allowed_origins lists exact origins that may use HTTP or a
    private address; every other destination keeps the default checks."""

    allow_http: bool = False
    allow_private: bool = False
    allowed_origins: tuple[str, ...] = ()
    timeout_s: float = 10.0
    retry_delays: tuple[float, ...] = RETRY_DELAYS
    max_in_flight: int = 16

    def __post_init__(self) -> None:
        if not math.isfinite(self.timeout_s) or self.timeout_s <= 0 or self.max_in_flight < 1:
            raise ValueError("callback timeout and max_in_flight must be positive")
        if any(not math.isfinite(delay) or delay < 0 for delay in self.retry_delays):
            raise ValueError("callback retry delays must be finite and nonnegative")
        origins = tuple(callback_origin(origin) for origin in self.allowed_origins)
        if len(set(origins)) != len(origins):
            raise ValueError("callback allowed_origins must be unique")
        object.__setattr__(self, "allowed_origins", origins)

    def allows_origin(self, parts: SplitResult) -> bool:
        return _request_origin(parts) in self.allowed_origins


STRICT = CallbackPolicy()
LOCAL_DEV = CallbackPolicy(allow_http=True, allow_private=True)
_DEFAULT_ATTEMPTS = threading.BoundedSemaphore(STRICT.max_in_flight)


# -- Standard Webhooks ------------------------------------------------------------------


def secret_key(secret: str) -> bytes:
    if not isinstance(secret, str) or not secret.startswith(SECRET_PREFIX):
        raise CallbackRejected("callback_secret must be a Standard Webhooks secret: whsec_<base64>")
    try:
        key = base64.b64decode(secret[len(SECRET_PREFIX):], validate=True)
    except (binascii.Error, ValueError):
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
    _callback_parts(url, secret, policy)


def _callback_parts(url: str, secret: str | None, policy: CallbackPolicy) -> SplitResult:
    try:
        if (not isinstance(url, str) or not url.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in url)
                or "\\" in url or "#" in url):
            raise ValueError
        parts = urlsplit(url)
        if (parts.scheme not in ("https", "http") or not parts.hostname or parts.port == 0
                or parts.netloc.endswith(":") or "%" in parts.netloc):
            raise ValueError
    except ValueError:
        raise CallbackRejected("callback_url must be an absolute HTTP(S) URL with a valid host and port") from None
    allowed = policy.allows_origin(parts)
    if parts.scheme == "http" and not policy.allow_http and not allowed:
        raise CallbackRejected("callback_url must use https")
    if parts.username is not None or parts.password is not None:
        raise CallbackRejected("callback_url must not contain credentials")
    if secret is not None:
        secret_key(secret)
    try:
        ipaddress.ip_address(parts.hostname)
    except ValueError:
        return parts  # a name: checked when sending, after it resolves
    if not policy.allow_private and not allowed and not _public_ip(parts.hostname):
        raise CallbackRejected("callback_url points at a private or local address")
    return parts


def _public_ip(addr: str) -> bool:
    ip = ipaddress.ip_address(addr.split("%", 1)[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return ip.is_global and not (
        ip.is_multicast or ip.is_reserved or getattr(ip, "is_site_local", False)
        or getattr(ip, "sixtofour", None) or str(ip) == "168.63.129.16"
    )


def _resolve(host: str, port: int, policy: CallbackPolicy, *, strict_dns: bool = False,
             allow_private: bool = False) -> str:
    """One address to connect to, refusing non-global ones (checked at send time, so DNS
    rebinding between start and finish doesn't help)."""
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    addresses = [info[4][0] for info in infos]
    if strict_dns and any(not _public_ip(addr) for addr in addresses):
        raise CallbackRejected("destination has a non-public DNS address")
    for addr in addresses:
        if policy.allow_private or allow_private or _public_ip(addr):
            return addr
    raise CallbackRejected(f"{host} resolves only to private or local addresses")


def _public_parts(url: str, allowed_hosts: tuple[str, ...]):
    try:
        if not url.isascii() or any(ord(c) <= 32 or ord(c) == 127 for c in url) or "\\" in url:
            raise ValueError
        parts = urlsplit(url)
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                or parts.password is not None or "#" in url or "%" in parts.netloc or parts.port == 0):
            raise ValueError
    except ValueError:
        raise CallbackRejected("destination must be an absolute HTTPS URL without credentials or a fragment") from None
    host = parts.hostname
    if allowed_hosts and host.rstrip(".") not in allowed_hosts:
        raise CallbackRejected("destination host is not allowed")
    return parts


def validate_public_https(url: str, allowed_hosts: tuple[str, ...] = ()) -> None:
    """Validate a stored destination, including every resolved address."""
    parts = _public_parts(url, allowed_hosts)
    _resolve(parts.hostname, parts.port or 443, STRICT, strict_dns=True)


def post_public_https(url: str, body: bytes, headers: dict[str, str], *,
                      allowed_hosts: tuple[str, ...] = (), timeout: float = 5.0) -> int:
    """POST once, pinning the checked DNS answer and retaining the original TLS name."""
    return _post_once(url, body, headers, CallbackPolicy(timeout_s=timeout),
                      public_hosts=allowed_hosts)


def _post_once(url: str | SplitResult, body: bytes, headers: dict[str, str], policy: CallbackPolicy, *,
               public_hosts: tuple[str, ...] | None = None, deadline: float | None = None) -> int:
    """POST to the validated address with the original Host and TLS server name. No redirects."""
    # Reuse the returned address directly rather than doing a second DNS lookup.
    if isinstance(url, SplitResult):
        parts = url
    else:
        parts = urlsplit(url) if public_hosts is None else _public_parts(url, public_hosts)
    host = parts.hostname or ""
    https = parts.scheme == "https"
    port = parts.port or (443 if https else 80)
    addr = _resolve(host, port, policy, strict_dns=public_hosts is not None,
                    allow_private=public_hosts is None and policy.allows_origin(parts))

    def remaining() -> float:
        if deadline is None:
            return policy.timeout_s
        budget = deadline - time.monotonic()
        if budget <= 0:
            raise TimeoutError("callback attempt timed out")
        return budget

    budget = remaining()
    family = socket.AF_INET6 if ":" in addr else socket.AF_INET
    sock = socket.socket(family, socket.SOCK_STREAM)
    timer = None

    def abort() -> None:
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    try:
        sock.settimeout(budget)
        if deadline is not None:
            timer = threading.Timer(budget, abort)
            timer.daemon = True
            timer.start()
        sock.connect((addr, port))
        if https:
            context = ssl.create_default_context()
            if deadline is None:
                sock = context.wrap_socket(sock, server_hostname=host.rstrip("."))
            else:
                sock = context.wrap_socket(sock, server_hostname=host.rstrip("."), do_handshake_on_connect=False)
                sock.settimeout(remaining())
                sock.do_handshake()
        if public_hosts is not None and timer is None:
            timer = threading.Timer(policy.timeout_s, abort)
            timer.daemon = True
            timer.start()
        if deadline is not None:
            sock.settimeout(remaining())
        conn = http.client.HTTPConnection(host, port, timeout=remaining())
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
        if deadline is not None:
            resp.close()  # delivery only needs the response status
        return resp.status
    finally:
        if timer is not None:
            timer.cancel()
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
                               policy: CallbackPolicy = STRICT, *,
                               webhook_id: str | None = None,
                               _attempts: threading.BoundedSemaphore | None = None) -> dict[str, Any]:
    """POST the ticket.finished event, retrying as the module docstring says.
    Outbox workers can pass a stable webhook_id to reuse across invocations."""
    try:
        parts = _callback_parts(url, secret, policy)
    except CallbackRejected as e:
        return {"delivered": False, "status": None, "attempts": 0, "error": str(e)}
    try:
        body = json.dumps(ticket_finished_event(check_response, finished_at), default=str, allow_nan=False).encode()
    except (TypeError, ValueError, OverflowError, OSError):
        return {"delivered": False, "status": None, "attempts": 0, "error": "invalid ticket event payload"}
    if len(body) > MAX_BODY:
        return {"delivered": False, "status": None, "attempts": 0,
                "error": f"event is larger than {MAX_BODY} bytes; the caller should use check_ticket"}
    message_id = webhook_id if webhook_id is not None else "msg_" + secrets.token_hex(16)
    subscription_id = "ticket:" + str(check_response.get("ticket_id", ""))
    status: int | None = None
    error = ""
    attempts = 0
    for delay in policy.retry_delays:
        if delay:
            await asyncio.sleep(delay)
        attempts += 1
        try:
            status = await _post_async(parts, body, _headers(secret, message_id, body, subscription_id),
                                       policy, _attempts or _DEFAULT_ATTEMPTS)
        except CallbackRejected as e:
            return {"delivered": False, "status": None, "attempts": attempts, "error": str(e)}
        except _CallbackBusy:
            return {"delivered": False, "status": None, "attempts": attempts, "retryable": True,
                    "error": "callback delivery is at capacity"}
        except (OSError, http.client.HTTPException) as e:
            status, error = None, f"callback connection failed ({type(e).__name__})"
            continue
        if 200 <= status < 300:
            return {"delivered": True, "status": status, "attempts": attempts}
        if status not in RETRYABLE_4XX and not 500 <= status < 600:
            return {"delivered": False, "status": status, "attempts": attempts,
                    "error": f"receiver answered {status}; not retried"}
        error = f"receiver answered {status}"
    log.warning("callback to %s gave up after %d attempts: %s", parts.hostname, attempts, error)
    return {"delivered": False, "status": status, "attempts": attempts, "error": error,
            "retryable": bool(attempts)}


async def _post_async(parts: SplitResult, body: bytes, headers: dict[str, str],
                      policy: CallbackPolicy, slots: threading.BoundedSemaphore) -> int:
    if not slots.acquire(blocking=False):
        raise _CallbackBusy("callback delivery is at capacity; use check_ticket")
    deadline = time.monotonic() + policy.timeout_s

    def post() -> int:
        try:
            return _post_once(parts, body, headers, policy, deadline=deadline)
        finally:
            # DNS may outlive the deadline; hold its slot until the worker
            # actually returns, so timeouts never expand the worker budget.
            slots.release()

    try:
        worker = asyncio.get_running_loop().run_in_executor(None, post)
    except BaseException:
        slots.release()
        raise
    worker.add_done_callback(lambda future: None if future.cancelled() else future.exception())
    return await asyncio.wait_for(asyncio.shield(worker), policy.timeout_s)
