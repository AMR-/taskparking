"""Inbound webhook receiver: completes `webhook` parks from an HTTP POST.

Routes
  POST /webhook/<token>   body = JSON result (any JSON; empty body = null)
                          ?outcome=failed  marks the park failed instead of done
                          A body shaped like a ticket check response
                          ({"status": "done"|"failed", "result"|"error"}) is unwrapped.
                          Events-format deliveries (Standard Webhooks headers, see below) too.
  GET  /healthz           200 {"ok": true}
  GET  /.well-known/mcp-webhook-receiver.json   {"receivers": ["/webhook/"]} (MCP Events, SEP-3415)

Security model
  - The token is a per-park 24-byte random capability (it is the only thing
    that identifies the park). Treat webhook URLs like passwords.
  - If [webhook_receiver].secret is set, every unsigned-by-park POST must also carry
    X-TaskParking-Signature: sha256=<hex HMAC-SHA256 of the raw body>.
    Same scheme as the outbound webhook waker.
  - Events format: each webhook park also has its own `whsec_` secret. A POST with
    Standard Webhooks headers (webhook-id, webhook-timestamp, webhook-signature) must
    verify against it (and be under 5 minutes old). Bodies are an MCP Events
    EventOccurrence {eventId, name, timestamp, data, cursor?} or a control envelope
    {"type": "verification" | "gap" | "terminated", ...}. A `ticket.finished` event's
    data is a ticket check response and is unwrapped like one. A verification
    challenge is echoed; gap is acknowledged; terminated fails the park. Signed
    deliveries to a park that is already closed get 410 (the sender stops retrying).
    With require_signature, unsigned POSTs are refused for parks that have a secret.
  - A park completes once; replays get 409. Expired/cancelled parks get 409.
  - Bodies over max_body_bytes get 413. Only HTTP/1.1 POST/GET, no keep-alive.
  - The body is stored as the park's result and shown to the resumed agent
    labelled UNTRUSTED, like any upstream result.

Deliberately stdlib-only (asyncio streams): no extra dependency, and the
daemon's event loop owns it.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Mapping
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qs, urlsplit

from taskparking import stdwebhooks
from taskparking.config import WebhookReceiverConfig, require_secret
from taskparking.wakers.webhook import verify

log = logging.getLogger("taskparking.webhook_receiver")

# deliver(token, payload, failed) -> {"parked_id", "completed"}; raises KeyError for unknown token
Deliver = Callable[[str, Any, bool], Awaitable[dict[str, Any]]]
# status(token) -> park status string or None
Status = Callable[[str], str | None]
# park_secret(token) -> the park's whsec_ secret, or None
ParkSecret = Callable[[str], str | None]

_REASONS = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found", 405: "Method Not Allowed",
            409: "Conflict", 410: "Gone", 411: "Length Required", 413: "Payload Too Large",
            500: "Internal Server Error"}

# MCP Events (SEP-3415) receiver document: the paths under this origin that accept deliveries.
WELL_KNOWN_PATH = "/.well-known/mcp-webhook-receiver.json"
WELL_KNOWN_BODY = {"receivers": ["/webhook/"]}


class WebhookReceiver:
    def __init__(self, cfg: WebhookReceiverConfig, deliver: Deliver, status: Status,
                 park_secret: ParkSecret | None = None):
        self.cfg = cfg
        self.deliver = deliver
        self.status = status
        self.park_secret = park_secret
        self._server: asyncio.AbstractServer | None = None
        self.port: int | None = None

    @property
    def base_url(self) -> str:
        if self.cfg.public_url:
            return self.cfg.public_url.rstrip("/")
        return f"http://{self.cfg.host}:{self.port or self.cfg.port}"

    def url_for(self, token: str) -> str:
        return f"{self.base_url}/webhook/{token}"

    async def start(self) -> None:
        require_secret(self.cfg.secret, "[webhook_receiver]")  # fail at startup, not per request
        self._server = await asyncio.start_server(self._handle, host=self.cfg.host, port=self.cfg.port)
        self.port = self._server.sockets[0].getsockname()[1]
        log.info("webhook receiver listening on %s:%s (public: %s)", self.cfg.host, self.port, self.base_url)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    # -- HTTP -----------------------------------------------------------------

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            code, body = await asyncio.wait_for(self._route(reader), timeout=30)
        except asyncio.TimeoutError:
            code, body = 400, {"error": "request timed out"}
        except Exception as e:  # noqa: BLE001
            log.exception("webhook receiver error")
            code, body = 500, {"error": f"{type(e).__name__}"}
        payload = json.dumps(body).encode()
        head = (
            f"HTTP/1.1 {code} {_REASONS.get(code, 'Error')}\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(payload)}\r\n"
            "Connection: close\r\n\r\n"
        ).encode()
        try:
            writer.write(head + payload)
            await writer.drain()
        finally:
            writer.close()

    async def _route(self, reader: asyncio.StreamReader) -> tuple[int, dict[str, Any]]:
        request_line = (await reader.readline()).decode("latin-1").strip()
        if not request_line:
            return 400, {"error": "empty request"}
        try:
            method, target, _version = request_line.split(" ", 2)
        except ValueError:
            return 400, {"error": "malformed request line"}
        headers: dict[str, str] = {}
        while True:
            line = (await reader.readline()).decode("latin-1")
            if line in ("\r\n", "\n", ""):
                break
            k, _, v = line.partition(":")
            headers[k.strip().lower()] = v.strip()
            if len(headers) > 100:
                return 400, {"error": "too many headers"}

        url = urlsplit(target)
        path = url.path.rstrip("/")

        if path == "/healthz":
            return (200, {"ok": True}) if method in ("GET", "HEAD") else (405, {"error": "use GET"})
        if path == WELL_KNOWN_PATH:
            return (200, WELL_KNOWN_BODY) if method in ("GET", "HEAD") else (405, {"error": "use GET"})

        if not path.startswith("/webhook/"):
            return 404, {"error": "not found"}
        if method != "POST":
            return 405, {"error": "use POST"}
        token = path[len("/webhook/"):]
        if not token or "/" in token:
            return 404, {"error": "not found"}

        if headers.get("transfer-encoding", "").lower() == "chunked":
            return 411, {"error": "chunked bodies not supported; send Content-Length"}
        try:
            length = int(headers.get("content-length", "0"))
        except ValueError:
            return 400, {"error": "bad Content-Length"}
        if length > self.cfg.max_body_bytes:
            return 413, {"error": f"body larger than {self.cfg.max_body_bytes} bytes"}
        raw = await reader.readexactly(length) if length else b""
        return await process_delivery(self.cfg.secret, self.deliver, self.status, token, raw,
                                      headers.get("x-taskparking-signature"), url.query, headers=headers,
                                      park_secret=self.park_secret,
                                      require_signature=self.cfg.require_signature)


# Keys a ticket-convention body may carry (docs/SERVER_CONVENTION.md); `continuation` is v1.1.
CONVENTION_KEYS = {"status", "result", "error", "ticket_id", "continuation", "tool"}


async def process_delivery(secret_ref: str | None, deliver: Deliver, status: Status, token: str, raw: bytes,
                           signature: str | None, query: str, headers: Mapping[str, str] | None = None,
                           park_secret: ParkSecret | None = None,
                           require_signature: bool = False) -> tuple[int, dict[str, Any]]:
    """Everything after the HTTP framing: signature, token state, body parsing, completion.
    Shared by this stdlib receiver and the hosted HTTP server."""
    headers = headers or {}
    if stdwebhooks.is_signed(headers):
        return await _process_signed(deliver, status, park_secret, token, raw, headers)
    try:
        secret = require_secret(secret_ref, "[webhook_receiver]")
    except Exception as e:  # noqa: BLE001 — env changed under us; never accept unsigned
        log.error("%s", e)
        return 500, {"error": "receiver misconfigured: signing secret unavailable"}
    if secret and not verify(secret, raw, signature):
        return 401, {"error": "missing or invalid X-TaskParking-Signature"}

    st = status(token)
    if st is None:
        return 404, {"error": "unknown token"}
    if require_signature and park_secret is not None and park_secret(token):
        return 401, {"error": "this park only accepts signed deliveries (Standard Webhooks headers)"}
    if st != "waiting":
        return 409, {"error": f"park is {st}; webhook already delivered or park closed"}

    if raw:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return 400, {"error": "body must be JSON"}
    else:
        payload = None
    failed = parse_qs(query).get("outcome", [""])[0].lower() == "failed"
    if _is_occurrence(payload):
        payload, failed = _from_occurrence(payload, failed)
    else:
        payload, failed = _unwrap_ticket(payload, failed)
    return await _complete(deliver, token, payload, failed)


def _unwrap_ticket(payload: Any, failed: bool, known: bool = False) -> tuple[Any, bool]:
    """A body in the ticket convention's shape (docs/SERVER_CONVENTION.md) is unwrapped:
    {"status": "done", "result": X} completes with X; {"status": "failed", "error": ...} fails.
    Any other JSON is kept as-is, so CI jobs and scripts can post whatever they like.
    known=True: the body is declared to be a check response (a ticket.finished event's data),
    so extra fields don't stop the unwrapping."""
    if (isinstance(payload, dict) and payload.get("status") in ("done", "failed")
            and (known or set(payload) <= CONVENTION_KEYS)):
        if payload["status"] == "failed":
            return payload, True
        return payload.get("result"), failed
    return payload, failed


def _is_occurrence(payload: Any) -> bool:
    return (isinstance(payload, dict) and "type" not in payload and isinstance(payload.get("eventId"), str)
            and isinstance(payload.get("name"), str) and isinstance(payload.get("data"), dict))


# The event a ticket server sends to a callback URL (SERVER_CONVENTION.md, level 3).
TICKET_FINISHED = "ticket.finished"


def _from_occurrence(occ: dict[str, Any], failed: bool) -> tuple[Any, bool]:
    """A ticket.finished event carries a check response in `data` (unwrapped like one); any other
    event is kept whole ({eventId, name, timestamp, data, cursor}) as the park's result."""
    if occ.get("name") == TICKET_FINISHED:
        return _unwrap_ticket(occ["data"], failed, known=True)
    return {k: occ[k] for k in ("eventId", "name", "timestamp", "data", "cursor") if k in occ}, failed


async def _complete(deliver: Deliver, token: str, payload: Any, failed: bool) -> tuple[int, dict[str, Any]]:
    try:
        res = await deliver(token, payload, failed)
    except KeyError:
        return 404, {"error": "unknown token"}
    if not res.get("completed"):
        return 409, {"error": "park was completed concurrently"}
    return 200, {"parked_id": res["parked_id"], "completed": True}


async def _process_signed(deliver: Deliver, status: Status, park_secret: ParkSecret | None, token: str,
                          raw: bytes, headers: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    """A Standard Webhooks delivery (MCP Events format), verified with the park's own secret."""
    st = status(token)
    if st is None:
        return 404, {"error": "unknown token"}
    secret = park_secret(token) if park_secret is not None else None
    if not secret:
        return 401, {"error": "this park has no signing secret; send the body unsigned"}
    try:
        body = stdwebhooks.verify(secret, headers, raw)
    except stdwebhooks.WebhookVerificationError as e:
        return 401, {"error": f"signature check failed: {e}"}
    kind = body.get("type") if isinstance(body, dict) else None
    if st != "waiting":
        # Already delivered (a retry), or the park was cancelled/expired: tell the sender to stop.
        return 410, {"error": f"park is {st}"}
    if kind == "verification":
        challenge = body.get("challenge")
        if not isinstance(challenge, str):
            return 400, {"error": "verification without a challenge"}
        return 200, {"challenge": challenge}
    if kind == "gap":
        return 200, {"ok": True}
    if kind == "terminated":
        return await _complete(deliver, token, {"kind": "terminated", "error": body.get("error")}, True)
    if kind is not None:
        return 400, {"error": f"unknown control envelope type {kind!r}"}
    if not _is_occurrence(body):
        return 400, {"error": "body is neither an event occurrence nor a control envelope"}
    payload, failed = _from_occurrence(body, False)
    return await _complete(deliver, token, payload, failed)
