"""Inbound webhook receiver: completes `webhook` parks from an HTTP POST.

Routes
  POST /webhook/<token>   body = JSON result (any JSON; empty body = null)
                          ?outcome=failed  marks a capability-only POST failed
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
    {"type": "verification" | "gap" | "terminated", ...}. Negotiated Events parks keep
    the occurrence and record gaps; generic ticket callbacks unwrap `ticket.finished`.
    A verification challenge is echoed; terminated fails the park. Negotiated Events
    subscriptions always require a signature. Signed
    deliveries to a park that is already closed get 410 (the sender stops retrying).
    With require_signature, unsigned POSTs are refused for parks that have a secret.
  - A park completes once; replays get 409. Expired/cancelled parks get 409.
  - Bodies over max_body_bytes get 413. One HTTP/1.1 request per connection:
    POST for delivery, GET/HEAD for metadata. No transfer or content coding.
  - The body is stored as the park's result and shown to the resumed agent
    labelled UNTRUSTED, like any upstream result.

Deliberately stdlib-only (asyncio streams): no extra dependency, and the
daemon's event loop owns it.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass
from ipaddress import IPv6Address
from typing import Any, Awaitable, Callable, Protocol
from urllib.parse import parse_qs

from taskparking import models, stdwebhooks
from taskparking.config import WebhookReceiverConfig, require_secret
from taskparking.wakers.webhook import verify

log = logging.getLogger("taskparking.webhook_receiver")

class Deliver(Protocol):
    def __call__(self, token: str, payload: Any, failed: bool, *,
                 wait_for_wake: bool) -> Awaitable[dict[str, Any]]: ...


@dataclass(frozen=True)
class WebhookStatus:
    status: str
    negotiated_events: bool = False
    record_gap: Callable[[str | None], bool] | None = None


Status = Callable[[str], WebhookStatus | None]
# park_secret(token) -> the park's whsec_ secret, or None
ParkSecret = Callable[[str], str | None]

_REASONS = {200: "OK", 400: "Bad Request", 401: "Unauthorized", 404: "Not Found", 405: "Method Not Allowed",
            409: "Conflict", 410: "Gone", 413: "Payload Too Large", 414: "URI Too Long",
            415: "Unsupported Media Type", 417: "Expectation Failed", 431: "Request Header Fields Too Large",
            500: "Internal Server Error", 501: "Not Implemented", 503: "Service Unavailable",
            505: "HTTP Version Not Supported"}

_MAX_LINE_BYTES = 8 * 1024
_MAX_HEADER_BYTES = 64 * 1024
_MAX_HEADER_LINES = 100
_TOKEN = re.compile(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_VERSION = re.compile(rb"HTTP/[0-9]\.[0-9]")
_URI_CHAR = rb"[-A-Za-z0-9._~!$&'()*+,;=:@/]|%[0-9A-Fa-f]{2}"
_ORIGIN_FORM = re.compile(rb"/(?:" + _URI_CHAR + rb")*(?:\?(?:" + _URI_CHAR + rb"|\?)*)?")
_HOST = re.compile(rb"(?:[A-Za-z0-9._~-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?")
_FIELD_CONTROL = re.compile(rb"[\x00-\x08\x0a-\x1f\x7f]")
_SINGLETON_HEADERS = {"host", "content-length", "x-taskparking-signature",
                      "webhook-id", "webhook-timestamp", "webhook-signature"}

# MCP Events (SEP-3415) receiver document: the paths under this origin that accept deliveries.
WELL_KNOWN_PATH = "/.well-known/mcp-webhook-receiver.json"
WELL_KNOWN_BODY = {"receivers": ["/webhook/"]}


class _HTTPError(ValueError):
    def __init__(self, status: int, message: str):
        self.status = status
        super().__init__(message)


async def _read_http_line(reader: asyncio.StreamReader, *, request_line: bool = False) -> bytes:
    label = "request line" if request_line else "header line"
    too_long = 414 if request_line else 431
    try:
        line = await reader.readuntil(b"\n")
    except asyncio.LimitOverrunError:
        raise _HTTPError(too_long, f"{label} too long") from None
    except asyncio.IncompleteReadError:
        raise _HTTPError(400, f"incomplete {label}") from None
    if len(line) > _MAX_LINE_BYTES:
        raise _HTTPError(too_long, f"{label} too long")
    if not line.endswith(b"\r\n"):
        raise _HTTPError(400, f"malformed {label}")
    return line[:-2]


async def _read_request_line(reader: asyncio.StreamReader) -> tuple[str, str]:
    parts = (await _read_http_line(reader, request_line=True)).split(b" ")
    if len(parts) != 3:
        raise _HTTPError(400, "malformed request line")
    method, target, version = parts
    if not _TOKEN.fullmatch(method) or not _ORIGIN_FORM.fullmatch(target) or not _VERSION.fullmatch(version):
        raise _HTTPError(400, "malformed request line")
    if version != b"HTTP/1.1":
        raise _HTTPError(505, "only HTTP/1.1 is supported")
    return method.decode("ascii"), target.decode("ascii")


async def _read_headers(reader: asyncio.StreamReader) -> dict[str, str]:
    headers: dict[str, str] = {}
    total = 0
    for count in range(_MAX_HEADER_LINES + 1):
        line = await _read_http_line(reader)
        total += len(line) + 2  # Count wire bytes, including CRLF.
        if total > _MAX_HEADER_BYTES:
            raise _HTTPError(431, "headers too large")
        if not line:
            break
        if count == _MAX_HEADER_LINES:
            raise _HTTPError(431, "too many headers")
        name, sep, value = line.partition(b":")
        if not sep or not _TOKEN.fullmatch(name) or _FIELD_CONTROL.search(value):
            raise _HTTPError(400, "malformed header field")
        name = name.decode("ascii").lower()
        value = value.strip(b" \t")
        if name == "host":
            if not _HOST.fullmatch(value):
                raise _HTTPError(400, "invalid Host")
            if value.startswith(b"["):
                try:
                    IPv6Address(value[1:value.index(b"]")].decode("ascii"))
                except ValueError:
                    raise _HTTPError(400, "invalid Host") from None
        if name in headers:
            if name in _SINGLETON_HEADERS:
                raise _HTTPError(400, f"duplicate {name} header")
            value = headers[name].encode("latin-1") + b", " + value
        headers[name] = value.decode("latin-1")
    if "host" not in headers:
        raise _HTTPError(400, "missing Host")
    return headers


def _content_length(headers: Mapping[str, str], limit: int) -> int:
    if "transfer-encoding" in headers:
        if "content-length" in headers:
            raise _HTTPError(400, "Transfer-Encoding and Content-Length cannot be combined")
        raise _HTTPError(501, "Transfer-Encoding is not supported; send Content-Length")
    if headers.get("content-encoding", "identity").lower() != "identity":
        raise _HTTPError(415, "Content-Encoding is not supported")
    if "expect" in headers:
        raise _HTTPError(417, "Expect is not supported")

    length = headers.get("content-length", "0")
    if not length.isascii() or not length.isdecimal():
        raise _HTTPError(400, "bad Content-Length")
    # Compare before int() so a long but valid decimal is still a size error.
    digits, maximum = length.lstrip("0") or "0", str(limit)
    if (len(digits), digits) > (len(maximum), maximum):
        raise _HTTPError(413, f"body larger than {limit} bytes")
    return int(digits)


def _finite_json_float(raw: str) -> float:
    value = float(raw)
    if not math.isfinite(value):
        raise ValueError("JSON numbers must be finite")
    return value


def _load_json_body(raw: bytes) -> Any:
    if not raw:
        return None
    body = json.loads(raw.decode("utf-8"), parse_float=_finite_json_float, parse_constant=_finite_json_float)
    pending = [body]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            pending.extend(value)
            pending.extend(value.values())
        elif isinstance(value, list):
            pending.extend(value)
        elif isinstance(value, str):
            value.encode("utf-8")  # JSON escapes can introduce unpaired surrogates.
    return body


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
        self._server = await asyncio.start_server(self._handle, host=self.cfg.host, port=self.cfg.port,
                                                  limit=_MAX_LINE_BYTES)
        self.port = self._server.sockets[0].getsockname()[1]
        log.info("webhook receiver listening on %s:%s (public: %s)", self.cfg.host, self.port, self.base_url)

    async def stop(self) -> None:
        if self._server:
            self._server.close()
            await self._server.wait_closed()
            self._server = None

    # -- HTTP -----------------------------------------------------------------

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        method = ""
        try:
            try:
                async with asyncio.timeout(30):
                    method, target = await _read_request_line(reader)
                    code, body = await self._route(reader, method, target)
            except _HTTPError as exc:
                code, body = exc.status, {"error": str(exc)}
            except TimeoutError:
                code, body = 400, {"error": "request timed out"}
            except Exception as e:  # noqa: BLE001
                if isinstance(e, ConnectionError) and e is reader.exception():
                    return  # The peer disconnected before it could receive a response.
                log.exception("webhook receiver error")
                code, body = 500, {"error": f"{type(e).__name__}"}
            payload = json.dumps(body).encode()
            head = (
                f"HTTP/1.1 {code} {_REASONS.get(code, 'Error')}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(payload)}\r\n"
                "Connection: close\r\n\r\n"
            ).encode()
            writer.write(head if method == "HEAD" else head + payload)
            await writer.drain()
        except ConnectionError:
            pass
        finally:
            writer.close()

    async def _route(self, reader: asyncio.StreamReader, method: str, target: str) -> tuple[int, dict[str, Any]]:
        headers = await _read_headers(reader)
        length = _content_length(headers, self.cfg.max_body_bytes)
        try:
            raw = await reader.readexactly(length)
        except asyncio.IncompleteReadError:
            raise _HTTPError(400, "incomplete request body") from None
        path, _, query = target.partition("?")
        path = path.rstrip("/")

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

        return await process_delivery(self.cfg.secret, self.deliver, self.status, token, raw,
                                      headers.get("x-taskparking-signature"), query, headers=headers,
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
    try:
        payload = _load_json_body(raw)
    except (ValueError, RecursionError):
        return 400, {"error": "body must be valid JSON with finite numbers"}
    headers = headers or {}
    if stdwebhooks.is_signed(headers):
        # Always verify the original wire bytes, not a serialization of payload.
        return await _process_signed(deliver, status, park_secret, token, raw, headers)
    try:
        secret = require_secret(secret_ref, "[webhook_receiver]")
    except Exception as e:  # noqa: BLE001 — env changed under us; never accept unsigned
        log.error("%s", e)
        return 500, {"error": "receiver misconfigured: signing secret unavailable"}
    if secret and not verify(secret, raw, signature):
        return 401, {"error": "missing or invalid X-TaskParking-Signature"}

    park = status(token)
    if park is None:
        return 404, {"error": "unknown token"}
    if park.negotiated_events or (require_signature and park_secret is not None and park_secret(token)):
        return 401, {"error": "this park only accepts signed deliveries (Standard Webhooks headers)"}
    if park.status != models.WAITING:
        return 409, {"error": f"park is {park.status}; webhook already delivered or park closed"}

    # Legacy HMAC signs the body only; the query must not alter a signed outcome.
    failed = not secret and parse_qs(query).get("outcome", [""])[0].lower() == "failed"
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
        res = await deliver(token, payload, failed, wait_for_wake=False)
    except KeyError:
        return 404, {"error": "unknown token"}
    if not res.get("completed"):
        return 409, {"error": "park was completed concurrently"}
    return 200, {"parked_id": res["parked_id"], "completed": True}


async def _process_signed(deliver: Deliver, status: Status, park_secret: ParkSecret | None, token: str,
                          raw: bytes, headers: Mapping[str, str]) -> tuple[int, dict[str, Any]]:
    """A Standard Webhooks delivery (MCP Events format), verified with the park's own secret."""
    park = status(token)
    if park is None:
        return 404, {"error": "unknown token"}
    secret = park_secret(token) if park_secret is not None else None
    if not secret:
        return 401, {"error": "this park has no signing secret; send the body unsigned"}
    try:
        body = stdwebhooks.verify(secret, headers, raw)
    except stdwebhooks.WebhookVerificationError as e:
        return 401, {"error": f"signature check failed: {e}"}
    kind = body.get("type") if isinstance(body, dict) else None
    if park.status not in (models.WAITING, models.INITIALIZING):
        # Already delivered (a retry), or the park was cancelled/expired: tell the sender to stop.
        return 410, {"error": f"park is {park.status}"}
    if kind == "verification":
        challenge = body.get("challenge")
        if not isinstance(challenge, str):
            return 400, {"error": "verification without a challenge"}
        return 200, {"challenge": challenge}
    if park.status == models.INITIALIZING:
        return 503, {"error": "event subscription is not ready yet"}
    if kind == "gap":
        if park.record_gap is not None:
            cursor = body.get("cursor")
            if cursor is not None and not isinstance(cursor, str):
                return 400, {"error": "gap cursor must be a string"}
            if not park.record_gap(cursor):
                return 410, {"error": "event park is no longer waiting"}
        return 200, {"ok": True}
    if kind == "terminated":
        return await _complete(deliver, token, {"kind": "terminated", "error": body.get("error")}, True)
    if kind is not None:
        return 400, {"error": f"unknown control envelope type {kind!r}"}
    if not _is_occurrence(body):
        return 400, {"error": "body is neither an event occurrence nor a control envelope"}
    if park.negotiated_events:
        return await _complete(deliver, token, body, False)
    payload, failed = _from_occurrence(body, False)
    return await _complete(deliver, token, payload, failed)
