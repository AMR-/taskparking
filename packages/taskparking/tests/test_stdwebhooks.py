"""Standard Webhooks signing (MCP Events profile) and Events-format deliveries to webhook parks.

Receiver tests go over real HTTP (stdlib client in a thread), like test_webhook_receiver.py."""

from __future__ import annotations

import asyncio
import json
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit

import pytest

from taskparking import models, stdwebhooks
from taskparking.config import WebhookReceiverConfig


def test_secret_shape_and_round_trip():
    s = stdwebhooks.new_secret()
    assert s.startswith("whsec_") and stdwebhooks.is_valid_secret(s)
    assert not stdwebhooks.is_valid_secret("whsec_short") and not stdwebhooks.is_valid_secret("nope")
    body = b'{"eventId":"e1","name":"x","timestamp":"t","data":{}}'
    h = stdwebhooks.signed_headers(s, "msg_1", body, subscription_id="sub_1")
    assert h["X-MCP-Subscription-Id"] == "sub_1" and h["webhook-signature"].startswith("v1,")
    assert stdwebhooks.verify(s, h, body)["eventId"] == "e1"
    # rotation: several signatures in the header, any one may match
    other = stdwebhooks.new_secret()
    h2 = dict(h, **{"webhook-signature": stdwebhooks.sign(other, "msg_1", int(h["webhook-timestamp"]), body)
                    + " " + h["webhook-signature"]})
    assert stdwebhooks.verify(s, h2, body)
    assert stdwebhooks.verify([other], h2, body)


def test_verify_rejects_tampering_staleness_and_missing_headers():
    s = stdwebhooks.new_secret()
    body = b'{"a":1}'
    h = stdwebhooks.signed_headers(s, "msg_1", body)
    with pytest.raises(stdwebhooks.WebhookVerificationError):
        stdwebhooks.verify(s, h, b'{"a":2}')
    with pytest.raises(stdwebhooks.WebhookVerificationError):
        stdwebhooks.verify(stdwebhooks.new_secret(), h, body)
    with pytest.raises(stdwebhooks.WebhookVerificationError, match="tolerance"):
        stdwebhooks.verify(s, h, body, now=time.time() + 301)
    with pytest.raises(stdwebhooks.WebhookVerificationError, match="missing"):
        stdwebhooks.verify(s, {"webhook-id": "m"}, body)


def test_known_vector():
    """Fixed inputs, so a change to the scheme can't pass unnoticed: key = 32 zero bytes."""
    s = "whsec_" + "A" * 43 + "="
    import base64
    import hashlib
    import hmac

    expected = base64.b64encode(hmac.new(bytes(32), b"msg_x.1700000000.{}", hashlib.sha256).digest()).decode()
    assert stdwebhooks.sign(s, "msg_x", 1700000000, b"{}") == "v1," + expected


def test_matches_fastmcp_events():
    """Our signer and FastMCP's verifier agree (and the reverse)."""
    fe = pytest.importorskip("fastmcp_events.webhooks")
    s = stdwebhooks.new_secret()
    body = b'{"type":"verification","challenge":"abc"}'
    h = stdwebhooks.signed_headers(s, "msg_verification_1", body, subscription_id="sub_1")
    assert fe.verify_webhook(s, h, body) == {"type": "verification", "challenge": "abc"}
    theirs = fe.signed_headers(s, "msg_2", "sub_1", body)
    assert stdwebhooks.verify(s, theirs, body)["challenge"] == "abc"


# -- the receiver ----------------------------------------------------------------------


def _post(url: str, body: bytes, headers: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", **(headers or {})},
                                 method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _get(url: str) -> tuple[int, dict]:
    with urllib.request.urlopen(url, timeout=5) as r:
        return r.status, json.loads(r.read())


@pytest.fixture
def receiver_daemon(cfg, make_daemon):
    async def _make(**kw):
        cfg.webhook_receiver = WebhookReceiverConfig(enabled=True, host="127.0.0.1", port=0, **kw)
        d = make_daemon()
        await d.webhooks.start()
        return d

    return _make


def _signed(secret: str, body: dict, msg: str = "msg_abc") -> tuple[bytes, dict]:
    raw = json.dumps(body).encode()
    return raw, stdwebhooks.signed_headers(secret, msg, raw, subscription_id="ticket:T-1")


async def test_park_reply_carries_callback_args(receiver_daemon, handoff, origin):
    d = await receiver_daemon()
    try:
        out = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        assert stdwebhooks.is_valid_secret(out["webhook_secret"])
        assert out["callback"] == {"callback_url": out["webhook_url"], "callback_secret": out["webhook_secret"]}
        assert "webhook_secret" not in d.store.get(out["parked_id"]).public()
        assert await asyncio.to_thread(_get, d.webhooks.base_url + "/.well-known/mcp-webhook-receiver.json") == \
            (200, {"receivers": ["/webhook/"]})
    finally:
        await d.webhooks.stop()


async def test_park_reply_adds_internal_callback_url_only_when_configured(receiver_daemon, cfg, handoff, origin):
    d = await receiver_daemon()
    try:
        plain = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        assert "internal_callback_url" not in plain["callback"]
        cfg.hosted.internal_url = "http://taskparking:8787"
        hosted = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        callback = hosted["callback"]
        assert callback["callback_url"] == hosted["webhook_url"]
        assert callback["internal_callback_url"] == (
            "http://taskparking:8787" + urlsplit(callback["callback_url"]).path
        )
        assert urlsplit(callback["internal_callback_url"]).path == urlsplit(callback["callback_url"]).path
    finally:
        await d.webhooks.stop()


async def test_ticket_finished_event_completes_and_retries_get_410(receiver_daemon, fake_waker, handoff, origin):
    d = await receiver_daemon()
    try:
        out = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        occ = {"eventId": "T-1", "name": "ticket.finished", "timestamp": "2026-12-08T10:00:00Z",
               "data": {"status": "done", "ticket_id": "T-1", "result": {"answer": 42}}, "cursor": None}
        raw, h = _signed(out["webhook_secret"], occ)
        code, body = await asyncio.to_thread(_post, out["webhook_url"], raw, h)
        assert code == 200 and body["completed"] is True
        p = d.store.get(out["parked_id"])
        assert p.status == models.DONE and p.result == {"answer": 42}
        # the sender retries the same message (it missed our 200): 410 tells it to stop
        raw, h = _signed(out["webhook_secret"], occ)
        code, _ = await asyncio.to_thread(_post, out["webhook_url"], raw, h)
        assert code == 410 and len(fake_waker.calls) == 1
    finally:
        await d.webhooks.stop()


async def test_failed_ticket_event_and_other_events(receiver_daemon, handoff, origin):
    d = await receiver_daemon()
    try:
        a = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        raw, h = _signed(a["webhook_secret"], {"eventId": "T-2", "name": "ticket.finished", "timestamp": "t",
                                               "data": {"status": "failed", "error": "nobody knew"}})
        assert (await asyncio.to_thread(_post, a["webhook_url"], raw, h))[0] == 200
        assert d.store.get(a["parked_id"]).status == models.FAILED
        b = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        occ = {"eventId": "evt_9", "name": "build.finished", "timestamp": "t", "data": {"ok": True}, "cursor": "c9"}
        raw, h = _signed(b["webhook_secret"], occ)
        assert (await asyncio.to_thread(_post, b["webhook_url"], raw, h))[0] == 200
        assert d.store.get(b["parked_id"]).result == occ
    finally:
        await d.webhooks.stop()


async def test_control_envelopes(receiver_daemon, handoff, origin):
    d = await receiver_daemon()
    try:
        out = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        s, url = out["webhook_secret"], out["webhook_url"]
        raw, h = _signed(s, {"type": "verification", "challenge": "nonce-1"}, "msg_verification_1")
        assert await asyncio.to_thread(_post, url, raw, h) == (200, {"challenge": "nonce-1"})
        raw, h = _signed(s, {"type": "gap", "cursor": "c2"}, "msg_gap_1")
        assert (await asyncio.to_thread(_post, url, raw, h))[0] == 200
        assert d.store.get(out["parked_id"]).status == models.WAITING
        raw, h = _signed(s, {"type": "terminated", "error": {"code": -32024, "message": "Forbidden"}}, "msg_t_1")
        assert (await asyncio.to_thread(_post, url, raw, h))[0] == 200
        p = d.store.get(out["parked_id"])
        assert p.status == models.FAILED and p.result["kind"] == "terminated"
    finally:
        await d.webhooks.stop()


async def test_bad_signatures_are_refused(receiver_daemon, handoff, origin):
    d = await receiver_daemon()
    try:
        out = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        raw, h = _signed(stdwebhooks.new_secret(), {"type": "verification", "challenge": "x"})
        assert (await asyncio.to_thread(_post, out["webhook_url"], raw, h))[0] == 401
        timestamp = int(time.time()) - 3600
        h = stdwebhooks.signed_headers(out["webhook_secret"], "msg_stale", raw, timestamp=timestamp)
        assert stdwebhooks.verify(out["webhook_secret"], h, raw, now=timestamp) == {
            "type": "verification", "challenge": "x",
        }
        assert (await asyncio.to_thread(_post, out["webhook_url"], raw, h))[0] == 401
        assert d.store.get(out["parked_id"]).status == models.WAITING
        # unsigned still works by default (the URL's token is the capability)
        assert (await asyncio.to_thread(_post, out["webhook_url"], b'{"ok": 1}'))[0] == 200
    finally:
        await d.webhooks.stop()


async def test_require_signature(receiver_daemon, handoff, origin):
    d = await receiver_daemon(require_signature=True)
    try:
        out = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        code, body = await asyncio.to_thread(_post, out["webhook_url"], b'{"ok": 1}')
        assert code == 401 and "signed" in body["error"]
        raw, h = _signed(out["webhook_secret"], {"eventId": "e", "name": "n", "timestamp": "t", "data": {}})
        assert (await asyncio.to_thread(_post, out["webhook_url"], raw, h))[0] == 200
    finally:
        await d.webhooks.stop()


async def test_taskparking_server_callback_completes_park(receiver_daemon, fake_waker, handoff, origin):
    """End to end: taskparking-server's callback sender -> this receiver, with the park's secret."""
    callbacks = pytest.importorskip("taskparking_server.callbacks")
    d = await receiver_daemon()
    try:
        out = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        cb = out["callback"]
        sent = await callbacks.send_ticket_callback(
            cb["callback_url"], cb["callback_secret"],
            {"status": "done", "ticket_id": "T-9", "result": {"answer": "yes"}}, time.time(), callbacks.LOCAL_DEV)
        assert sent["delivered"] is True
        p = d.store.get(out["parked_id"])
        assert p.status == models.DONE and p.result == {"answer": "yes"}
        again = await callbacks.send_ticket_callback(
            cb["callback_url"], cb["callback_secret"], {"status": "done", "ticket_id": "T-9"}, time.time(),
            callbacks.LOCAL_DEV)
        assert again["status"] == 410 and again["attempts"] == 1  # closed park: the sender stops at once
    finally:
        await d.webhooks.stop()
