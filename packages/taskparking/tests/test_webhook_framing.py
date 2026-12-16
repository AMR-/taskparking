"""Wire-level HTTP validation for the local receiver."""

import asyncio
import json

import pytest

from taskparking import models, stdwebhooks
from taskparking.config import WebhookReceiverConfig
from taskparking.webhook_receiver import WebhookReceiver, WebhookStatus

_REQUEST = b"POST /webhook/test-token HTTP/1.1\r\n"
_HOST = b"Host: localhost\r\n"
_BODY_LIMIT = 4096


@pytest.fixture
async def receiver():
    calls = []
    secret = stdwebhooks.new_secret()

    async def deliver(token, payload, failed, *, wait_for_wake):
        calls.append((token, payload, failed, wait_for_wake))
        return {"parked_id": "test-park", "completed": True}

    server = WebhookReceiver(
        WebhookReceiverConfig(host="127.0.0.1", port=0, max_body_bytes=_BODY_LIMIT),
        deliver,
        lambda token: WebhookStatus(models.WAITING) if token == "test-token" else None,
        park_secret=lambda token: secret if token == "test-token" else None,
    )
    await server.start()
    try:
        yield server.port, calls, secret
    finally:
        await server.stop()


async def _exchange(port, request, *, head=False):
    async with asyncio.timeout(5):
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        try:
            writer.write(request)
            await writer.drain()
            writer.write_eof()  # A half-close makes incomplete requests deterministic.
            response = await reader.readuntil(b"\r\n\r\n")
            status, *fields, _, _ = response.split(b"\r\n")
            protocol, code, _ = status.split(b" ", 2)
            assert protocol == b"HTTP/1.1"
            headers = dict(field.lower().split(b": ", 1) for field in fields)
            assert headers[b"connection"] == b"close"
            if head:
                body = await reader.read()
                assert body == b""
            else:
                body = json.loads(await reader.readexactly(int(headers[b"content-length"])))
            return int(code), headers, body
        finally:
            writer.close()
            await writer.wait_closed()


def _post_bytes(raw, **headers):
    headers["Content-Length"] = str(len(raw))
    fields = b"".join(f"{name}: {value}\r\n".encode("ascii") for name, value in headers.items())
    return _REQUEST + _HOST + fields + b"\r\n" + raw


@pytest.mark.parametrize(("request_bytes", "code", "error"), [
    (b"POST /webhook/test-token HTTP/1.1", 400, "incomplete request line"),
    (b"POST /webhook/test-token HTTP/1.1\n" + _HOST + b"\r\n", 400, "malformed request line"),
    (b" POST /webhook/test-token HTTP/1.1\r\n" + _HOST + b"\r\n", 400, "malformed request line"),
    (b"POST\t/webhook/test-token HTTP/1.1\r\n" + _HOST + b"\r\n", 400, "malformed request line"),
    (b"POST /webhook/test-token HTTP/1.1 extra\r\n" + _HOST + b"\r\n", 400, "malformed request line"),
    (b"POST /webhook/test-token HTTP/1.0\r\n" + _HOST + b"\r\n", 505, "only HTTP/1.1 is supported"),
    (b"POST /webhook/test-token invalid\r\n" + _HOST + b"\r\n", 400, "malformed request line"),
    (b"POST http://localhost/webhook/test-token HTTP/1.1\r\n" + _HOST + b"\r\n", 400, "malformed request line"),
    (b"POST /webhook/test-token#fragment HTTP/1.1\r\n" + _HOST + b"\r\n", 400, "malformed request line"),
    (b"POST /webhook/test-token?value=%ZZ HTTP/1.1\r\n" + _HOST + b"\r\n", 400, "malformed request line"),
    (b"POST /" + b"x" * 8192 + b" HTTP/1.1\r\n" + _HOST + b"\r\n", 414, "request line too long"),
    (_REQUEST + _HOST, 400, "incomplete header line"),
    (_REQUEST + _HOST + b"\n", 400, "malformed header line"),
    (_REQUEST + b"\r\n", 400, "missing Host"),
    (_REQUEST + b"Host: \r\n\r\n", 400, "invalid Host"),
    (_REQUEST + b"Host: [1234]\r\n\r\n", 400, "invalid Host"),
    (_REQUEST + _HOST + b"HOST: localhost\r\n\r\n", 400, "duplicate host header"),
])
async def test_bad_request_lines_and_headers(receiver, request_bytes, code, error):
    port, calls, _ = receiver
    actual, _, body = await _exchange(port, request_bytes)
    assert (actual, body) == (code, {"error": error})
    assert not calls


@pytest.mark.parametrize(("fields", "code", "error"), [
    (b"X-Test\r\n", 400, "malformed header field"),
    (b"X-Test : value\r\n", 400, "malformed header field"),
    (b" X-Test: value\r\n", 400, "malformed header field"),
    (b"X-Test: value\x00\r\n", 400, "malformed header field"),
    (b"Webhook-Id: a\r\nwebhook-id: a\r\n", 400, "duplicate webhook-id header"),
    (b"X-Note: present\r\n" * 100, 431, "too many headers"),
    (b"X-Note: " + b"x" * 8192 + b"\r\n", 431, "header line too long"),
    ((b"X-Note: " + b"x" * 4096 + b"\r\n") * 16, 431, "headers too large"),
    (b"Content-Length: 0\r\ncontent-length: 0\r\n", 400, "duplicate content-length header"),
    (b"Content-Length: 0, 0\r\n", 400, "bad Content-Length"),
    (b"Content-Length: \r\n", 400, "bad Content-Length"),
    (b"Content-Length: +1\r\n", 400, "bad Content-Length"),
    (b"Content-Length: -1\r\n", 400, "bad Content-Length"),
    (b"Content-Length: \xb2\r\n", 400, "bad Content-Length"),
    (b"Content-Length: 4097\r\n", 413, "body larger than 4096 bytes"),
    (b"Content-Length: " + b"9" * 4500 + b"\r\n", 413, "body larger than 4096 bytes"),
    (b"Content-Length: 1\r\n", 400, "incomplete request body"),
    (b"Content-Encoding: gzip\r\n", 415, "Content-Encoding is not supported"),
    (b"Content-Encoding: identity, br\r\n", 415, "Content-Encoding is not supported"),
    (b"Transfer-Encoding: chunked\r\n", 501, "Transfer-Encoding is not supported; send Content-Length"),
    (b"Transfer-Encoding: gzip, chunked\r\n", 501, "Transfer-Encoding is not supported; send Content-Length"),
    (b"Transfer-Encoding: identity\r\n", 501, "Transfer-Encoding is not supported; send Content-Length"),
    (b"Transfer-Encoding: chunked\r\nContent-Length: 0\r\n", 400,
     "Transfer-Encoding and Content-Length cannot be combined"),
    (b"Expect: 100-continue\r\n", 417, "Expect is not supported"),
])
async def test_rejects_bad_framing_before_delivery(receiver, fields, code, error):
    port, calls, _ = receiver
    actual, _, body = await _exchange(port, _REQUEST + _HOST + fields + b"\r\n")
    assert (actual, body) == (code, {"error": error})
    assert not calls


@pytest.mark.parametrize("raw", [
    b'{"value": "\xff"}',
    '{"value": "valid UTF-16, not UTF-8"}'.encode("utf-16"),
    b'{"value": }',
    b'{"value": NaN}',
    b'{"value": NaN, "value": null}',
    b'{"value": [1e999]}',
    rb'{"\ud800": "unpaired surrogate"}',
])
@pytest.mark.parametrize("signed", [False, True])
async def test_rejects_non_strict_json(receiver, raw, signed):
    port, calls, secret = receiver
    fields = stdwebhooks.signed_headers(secret, "msg_test", raw) if signed else {}
    code, _, body = await _exchange(port, _post_bytes(raw, **fields))
    assert (code, body) == (400, {"error": "body must be valid JSON with finite numbers"})
    assert not calls


async def test_valid_signed_delivery_uses_original_utf8_bytes(receiver):
    port, calls, secret = receiver
    raw = ' { "eventId": "e1", "name": "ticket.finished", "data": {"status":"done", "result":"café"} } '.encode()
    fields = stdwebhooks.signed_headers(secret, "msg_test", raw)
    code, _, _ = await _exchange(port, _post_bytes(raw.strip(), **fields))
    assert code == 401 and not calls
    code, _, body = await _exchange(port, _post_bytes(raw, **fields))
    assert (code, body) == (200, {"parked_id": "test-park", "completed": True})
    assert calls == [("test-token", "café", False, False)]


async def test_preserves_empty_body_and_framing_boundaries(receiver):
    port, calls, _ = receiver
    fields = _HOST + b"X-Note: present\r\n" * 99
    code, _, body = await _exchange(port, _REQUEST + fields + b"\r\n")
    assert (code, body) == (200, {"parked_id": "test-park", "completed": True})
    raw = b"0" + b" " * (_BODY_LIMIT - 1)
    fields = _HOST + b"Content-Length:\t0004096 \t\r\nContent-Encoding: Identity\r\n"
    code, _, body = await _exchange(port, _REQUEST + fields + b"\r\n" + raw)
    assert (code, body) == (200, {"parked_id": "test-park", "completed": True})
    assert calls == [("test-token", None, False, False), ("test-token", 0, False, False)]


async def test_head_matches_get_headers_without_body(receiver):
    port, calls, _ = receiver
    suffix = b" /healthz HTTP/1.1\r\nHost: [::1]:8000\r\n\r\n"
    get_code, get_headers, body = await _exchange(port, b"GET" + suffix)
    head_code, head_headers, _ = await _exchange(port, b"HEAD" + suffix, head=True)
    assert get_code == head_code == 200 and body == {"ok": True}
    assert get_headers == head_headers
    assert not calls
