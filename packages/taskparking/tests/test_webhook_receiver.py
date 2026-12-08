"""Inbound webhook receiver over real HTTP (stdlib client in a thread)."""

import asyncio
import json
import urllib.error
import urllib.request

import pytest

from taskparking import models
from taskparking.config import WebhookReceiverConfig
from taskparking.wakers.webhook import sign


def _post(url: str, body: bytes, headers: dict | None = None) -> tuple[int, dict]:
    req = urllib.request.Request(url, data=body, headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _get(url: str) -> tuple[int, dict]:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


@pytest.fixture
def receiver_daemon(cfg, make_daemon):
    async def _make(secret=None, max_body=1_000_000):
        cfg.webhook_receiver = WebhookReceiverConfig(enabled=True, host="127.0.0.1", port=0, secret=secret, max_body_bytes=max_body)
        d = make_daemon()
        await d.webhooks.start()
        return d

    return _make


async def test_post_completes_park_once(receiver_daemon, fake_waker, handoff, origin):
    d = await receiver_daemon()
    try:
        out = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        url = out["webhook_url"]
        assert url.startswith("http://127.0.0.1:") and out["webhook_token"] in url

        code, body = await asyncio.to_thread(_post, url, json.dumps({"answer": "use the release action"}).encode())
        assert code == 200 and body == {"parked_id": out["parked_id"], "completed": True}
        p = d.store.get(out["parked_id"])
        assert p.status == models.DONE and p.result == {"answer": "use the release action"}
        assert [c["parked_id"] for c in fake_waker.calls] == [p.id]

        code, body = await asyncio.to_thread(_post, url, b"{}")  # replay
        assert code == 409 and "done" in body["error"]
        assert len(fake_waker.calls) == 1
    finally:
        await d.webhooks.stop()


async def test_failed_outcome_and_empty_body(receiver_daemon, fake_waker, handoff, origin):
    d = await receiver_daemon()
    try:
        out = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        code, _ = await asyncio.to_thread(_post, out["webhook_url"] + "?outcome=failed", b"")
        assert code == 200
        p = d.store.get(out["parked_id"])
        assert p.status == models.FAILED and p.result is None
        assert fake_waker.calls[0]["outcome"] == models.FAILED
    finally:
        await d.webhooks.stop()


async def test_signature_required_when_secret_set(receiver_daemon, handoff, origin):
    d = await receiver_daemon(secret="s3cret")
    try:
        out = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        body = b'{"ok": true}'
        code, _ = await asyncio.to_thread(_post, out["webhook_url"], body)
        assert code == 401
        code, _ = await asyncio.to_thread(_post, out["webhook_url"], body, {"X-TaskParking-Signature": sign("wrong", body)})
        assert code == 401
        assert d.store.get(out["parked_id"]).status == models.WAITING
        code, _ = await asyncio.to_thread(_post, out["webhook_url"], body, {"X-TaskParking-Signature": sign("s3cret", body)})
        assert code == 200
    finally:
        await d.webhooks.stop()


async def test_errors(receiver_daemon, handoff, origin):
    d = await receiver_daemon(max_body=10)
    try:
        base = d.webhooks.base_url
        assert (await asyncio.to_thread(_get, base + "/healthz"))[0] == 200
        assert (await asyncio.to_thread(_post, base + "/webhook/nope", b"{}"))[0] == 404
        assert (await asyncio.to_thread(_post, base + "/elsewhere", b"{}"))[0] == 404
        out = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        assert (await asyncio.to_thread(_get, out["webhook_url"]))[0] == 405
        assert (await asyncio.to_thread(_post, out["webhook_url"], b'{"x": "' + b"a" * 50 + b'"}'))[0] == 413
        assert (await asyncio.to_thread(_post, out["webhook_url"], b"not json"))[0] == 400
        assert d.store.get(out["parked_id"]).status == models.WAITING
        await d.cancel(out["parked_id"])
        assert (await asyncio.to_thread(_post, out["webhook_url"], b"{}"))[0] == 409
    finally:
        await d.webhooks.stop()


async def test_public_url_and_disabled_hint(cfg, make_daemon, handoff, origin):
    d = make_daemon()  # receiver disabled by default
    out = await d.park(handoff, {"kind": "webhook"}, origin=origin)
    assert "webhook_url" not in out and "disabled" in out["next"]
    cfg.webhook_receiver = WebhookReceiverConfig(enabled=True, port=0, public_url="https://tp.example.ts.net/")
    d2 = make_daemon()
    out2 = await d2.park(handoff, {"kind": "webhook"}, origin=origin)
    assert out2["webhook_url"] == f"https://tp.example.ts.net/webhook/{out2['webhook_token']}"


async def test_convention_shaped_bodies_are_unwrapped(receiver_daemon, fake_waker, handoff, origin):
    d = await receiver_daemon()
    try:
        ok = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        code, _ = await asyncio.to_thread(_post, ok["webhook_url"], json.dumps({"status": "done", "result": {"v": 1}}).encode())
        assert code == 200 and d.store.get(ok["parked_id"]).result == {"v": 1}

        bad = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        code, _ = await asyncio.to_thread(_post, bad["webhook_url"], json.dumps({"status": "failed", "error": "nobody knew"}).encode())
        p = d.store.get(bad["parked_id"])
        assert code == 200 and p.status == models.FAILED and p.result["error"] == "nobody knew"

        # arbitrary JSON that merely has a status key plus other fields is stored untouched
        other = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        body = {"status": "done", "run": "https://ci/1", "sha": "abc"}
        await asyncio.to_thread(_post, other["webhook_url"], json.dumps(body).encode())
        assert d.store.get(other["parked_id"]).result == body
    finally:
        await d.webhooks.stop()
