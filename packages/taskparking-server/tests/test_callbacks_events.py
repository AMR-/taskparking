"""Level 3 callbacks in the Events webhook format, and the ticket.finished event reader.

The first part needs no FastMCP: the store's finish order, the reader, and real HTTP POSTs
to a local stub. The last tests run the real FastMCP Events extension when installed."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from types import SimpleNamespace

import pytest

from taskparking_server import LOCAL_DEV, CallbackPolicy, CallbackRejected, read_ticket_finished
from taskparking_server import callbacks
from taskparking_server.callbacks import check_callback, send_ticket_callback, ticket_finished_event
from taskparking_server.store import NewTicket
from taskparking_server.tickets import SQLiteTicketStore


def _secret() -> str:
    return "whsec_" + base64.b64encode(secrets.token_bytes(32)).decode()


# -- finish order and the reader --------------------------------------------------------


async def test_finish_order_and_reader():
    s = SQLiteTicketStore(":memory:")
    a, b = await s.create(NewTicket("w", {})), await s.create(NewTicket("w", {}))
    assert await s.finished_head() == "0"
    events, cur = await read_ticket_finished(s, b.id, None)
    assert events == [] and cur == "0"  # "from now"
    finished_a = await s.finish(a.id, "done", result=1)
    finished_b = await s.finish(b.id, "failed", error="boom")
    assert finished_a.finished_seq == 1 and finished_b.finished_seq == 2
    events, cur = await read_ticket_finished(s, b.id, "0")
    assert cur == "2" and len(events) == 1
    assert events[0]["event_id"] == b.id and events[0]["data"] == {"status": "failed", "ticket_id": b.id,
                                                                    "tool": "w", "error": "boom"}
    assert await read_ticket_finished(s, b.id, "2") == ([], "2")
    assert await read_ticket_finished(s, a.id, "1") == ([], "1")  # a finished at 1, not after it
    assert await s.finish(a.id, "done", result=2) == finished_a  # finishes once
    with pytest.raises(ValueError):
        await s.finished_after(a.id, "not-a-cursor", 1)


def test_scoped_events_requires_visibility_lookup():
    from fastmcp_events import EventsExtension

    from taskparking_server import add_ticket_events

    with pytest.raises(ValueError, match="visibility lookup"):
        add_ticket_events(EventsExtension(), SQLiteTicketStore(), scoped=True)


async def test_store_migrates_legacy_schema(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE tickets (id TEXT PRIMARY KEY, tool TEXT NOT NULL, args TEXT NOT NULL, "
                 "status TEXT NOT NULL, result TEXT, error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL)")
    conn.execute("INSERT INTO tickets (id, tool, args, status, result, created_at, updated_at) "
                 """VALUES ('T-old', 'w', '{"legacy": true}', 'done', '{"x": 1}', 1, 2)""")
    conn.commit()
    conn.close()
    s = SQLiteTicketStore(path)  # older store gains the new columns and outbox
    old = await s.get("T-old")
    assert old.style == "managed" and old.args == {"legacy": True}
    assert old.status == "done" and old.result == {"x": 1}
    t = await s.create(NewTicket("w", {}, callback_url="https://example.com/cb", callback_secret=_secret()))
    assert (await s.get(t.id)).callback_url == "https://example.com/cb"
    finished = await s.finish(t.id, "done", result={"x": 2})
    [delivery] = await s.claim_deliveries(now=finished.updated_at, lease_s=1, limit=1)
    assert delivery.ticket == finished


# -- callback checks ---------------------------------------------------------------------


def test_callback_checks():
    strict = CallbackPolicy()
    check_callback(None, None, strict)
    check_callback("https://hooks.example.com/x", _secret(), strict)
    for url in ("http://hooks.example.com/x", "https://127.0.0.1/x", "https://10.1.2.3/x", "ftp://x/y", "/relative"):
        with pytest.raises(CallbackRejected):
            check_callback(url, None, strict)
    with pytest.raises(CallbackRejected):
        check_callback("https://hooks.example.com/x", "not-a-secret", strict)
    with pytest.raises(CallbackRejected):
        check_callback(None, _secret(), strict)
    check_callback("http://127.0.0.1:8787/webhook/abc", None, LOCAL_DEV)
    allowed = CallbackPolicy(allowed_origins=("http://127.0.0.1:8787",))
    check_callback("http://127.0.0.1:8787/webhook/abc", None, allowed)
    for url in ("http://127.0.0.1:8788/webhook/abc", "http://localhost:8787/webhook/abc",
                "https://127.0.0.1:8787/webhook/abc"):
        with pytest.raises(CallbackRejected):
            check_callback(url, None, allowed)
    with pytest.raises(ValueError, match="origin"):
        CallbackPolicy(allowed_origins=("http://127.0.0.1:8787/webhook",))


def test_event_body():
    ev = ticket_finished_event({"status": "done", "ticket_id": "T-1", "result": 2}, 1765188000.0)
    assert ev == {"eventId": "T-1", "name": "ticket.finished", "timestamp": "2025-12-08T10:00:00Z",
                  "data": {"status": "done", "ticket_id": "T-1", "result": 2}, "cursor": None}


# -- sending, over real HTTP ------------------------------------------------------------


class _Stub:
    def __init__(self, statuses: list[int]):
        self.statuses = list(statuses)
        self.got: list[tuple[dict, bytes]] = []
        stub = self

        class H(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                body = self.rfile.read(int(self.headers["Content-Length"]))
                stub.got.append(({k.lower(): v for k, v in self.headers.items()}, body))
                code = stub.statuses.pop(0) if len(stub.statuses) > 1 else stub.statuses[0]
                self.send_response(code)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.server.server_port}/webhook/tok"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self):
        self.server.shutdown()


FAST = CallbackPolicy(allow_http=True, allow_private=True, retry_delays=(0, 0.01, 0.01))


def _verify(secret: str, headers: dict, body: bytes) -> bool:
    key = base64.b64decode(secret[len("whsec_"):])
    msg = f"{headers['webhook-id']}.{headers['webhook-timestamp']}.".encode() + body
    expected = "v1," + base64.b64encode(hmac.new(key, msg, hashlib.sha256).digest()).decode()
    return expected in headers["webhook-signature"].split()


async def test_signed_callback_retries_same_message_id():
    stub = _Stub([503, 200])
    try:
        secret = _secret()
        out = await send_ticket_callback(stub.url, secret, {"status": "done", "ticket_id": "T-1", "result": 1},
                                         1765188000.0, FAST)
        assert out == {"delivered": True, "status": 200, "attempts": 2}
        (h1, b1), (h2, b2) = stub.got
        assert h1["webhook-id"] == h2["webhook-id"] and h1["webhook-id"].startswith("msg_")
        assert h1["x-mcp-subscription-id"] == "ticket:T-1"
        assert _verify(secret, h1, b1) and _verify(secret, h2, b2) and b1 == b2
        assert json.loads(b1)["name"] == "ticket.finished"
    finally:
        stub.close()


async def test_unsigned_callback_and_no_retry_on_410():
    stub = _Stub([410])
    try:
        out = await send_ticket_callback(stub.url, None, {"status": "done", "ticket_id": "T-2"}, 1.0, FAST)
        assert out["delivered"] is False and out["status"] == 410 and out["attempts"] == 1
        assert "webhook-signature" not in stub.got[0][0]
    finally:
        stub.close()


async def test_redirect_is_not_followed_or_retried():
    stub = _Stub([302, 200])
    try:
        out = await send_ticket_callback(stub.url, None, {"status": "done", "ticket_id": "T-2"}, 1.0, FAST)
        assert out == {"delivered": False, "status": 302, "attempts": 1, "error": "receiver answered 302; not retried"}
        assert len(stub.got) == 1
    finally:
        stub.close()


@pytest.mark.parametrize(("url", "secret"), [
    ("https://example.com:65536/hook", None),
    ("https://[::1/hook", None),
    ("https://example.com:/hook", None),
    ("https://example.com/hook", "whsec_α"),
])
async def test_invalid_callback_inputs_fail_before_sending(url, secret):
    with pytest.raises(CallbackRejected):
        check_callback(url, secret, CallbackPolicy())
    out = await send_ticket_callback(url, secret, {"status": "done", "ticket_id": "T-1"}, 1)
    assert out["delivered"] is False and out["status"] is None and out["attempts"] == 0


async def test_callback_timeout_retains_capacity_slot_for_busy_dns(monkeypatch):
    dns_started = threading.Event()
    release_dns = threading.Event()
    connected = threading.Event()
    slots = threading.BoundedSemaphore(1)

    def resolve(*_args, **_kwargs):
        dns_started.set()
        assert release_dns.wait(2)
        return "127.0.0.1"

    def unexpected_connect(*_args, **_kwargs):
        connected.set()
        raise AssertionError("an expired DNS worker started a connection")

    monkeypatch.setattr(callbacks, "_resolve", resolve)
    monkeypatch.setattr(callbacks, "socket", SimpleNamespace(
        socket=unexpected_connect, AF_INET=0, AF_INET6=1, SOCK_STREAM=2,
    ))
    policy = CallbackPolicy(timeout_s=0.1, retry_delays=(0,))
    try:
        first = await asyncio.wait_for(
            send_ticket_callback("https://example.com", None, {"ticket_id": "T-1"}, 1, policy, _attempts=slots), 1
        )
        assert dns_started.is_set() and first["error"] == "callback connection failed (TimeoutError)"
        second = await send_ticket_callback("https://example.com", None, {"ticket_id": "T-2"}, 1, policy, _attempts=slots)
        assert second["delivered"] is False and "at capacity" in second["error"]
    finally:
        release_dns.set()
        released = await asyncio.to_thread(slots.acquire, True, 2)
        if released:
            slots.release()
        assert released and not connected.is_set()


async def test_allowed_origin_can_deliver_to_a_private_http_receiver():
    stub = _Stub([200])
    try:
        origin = f"http://127.0.0.1:{stub.server.server_port}"
        policy = CallbackPolicy(allowed_origins=(origin,), retry_delays=(0,))
        out = await send_ticket_callback(stub.url, None, {"status": "done", "ticket_id": "T-allow"}, 1.0, policy)
        assert out["delivered"] is True and len(stub.got) == 1
        refused = await send_ticket_callback(
            stub.url.replace(str(stub.server.server_port), str(stub.server.server_port + 1)),
            None, {"status": "done", "ticket_id": "T-deny"}, 1.0, policy,
        )
        assert refused["delivered"] is False and refused["attempts"] == 0
    finally:
        stub.close()


async def test_strict_policy_refuses_local_receiver():
    stub = _Stub([200])
    try:
        out = await send_ticket_callback(stub.url.replace("http://", "https://"), None,
                                         {"status": "done", "ticket_id": "T-3"}, 1.0, CallbackPolicy())
        assert out["delivered"] is False and "private" in out["error"] and stub.got == []
    finally:
        stub.close()


# -- with FastMCP ------------------------------------------------------------------------


async def test_parkable_sends_callback_on_finish(tmp_path):
    pytest.importorskip("fastmcp")
    from fastmcp import Client, FastMCP

    from taskparking_server import Parkable

    stub = _Stub([200])
    try:
        mcp = FastMCP("cb")
        pk = Parkable(
            mcp, store_path=tmp_path / "t.sqlite", tasks=False, events=False, callbacks=FAST, auto_deliver=False,
        )

        @pk.tool(poll_interval_s=0.01)
        async def work(n: int) -> dict:
            """Work."""
            return {"n": n}

        secret = _secret()
        async with Client(mcp) as c:
            res = await c.call_tool("start_work", {"n": 3, "callback_url": stub.url, "callback_secret": secret})
            tid = (res.data or res.structured_content)["ticket_id"]
            async with asyncio.timeout(3):
                while (await pk.store.get(tid)).status == "pending":
                    await asyncio.sleep(0.01)
                assert await pk.deliver_pending(limit=1) == 1
        [(headers, body)] = stub.got
        assert _verify(secret, headers, body)
        assert json.loads(body)["data"] == {"status": "done", "ticket_id": tid, "tool": "work", "result": {"n": 3}}
    finally:
        stub.close()


async def test_lifespan_tracks_worker_finish_and_clears_callback_credentials(tmp_path):
    from fastmcp import Client, FastMCP

    from taskparking_server import Parkable

    stub = _Stub([200])
    try:
        mcp = FastMCP("worker-callback")
        pk = Parkable(mcp, store_path=tmp_path / "tc.sqlite", callbacks=FAST, tasks=False, events=False)
        secret = _secret()
        ticket = await pk.store.create(NewTicket("work", {}, callback_url=stub.url, callback_secret=secret))
        assert stub.url not in repr(ticket) and secret not in repr(ticket)
        async with Client(mcp):
            finished = await pk.store.finish(ticket.id, "failed", error="work failed")
            assert finished.status == "failed"
            async with asyncio.timeout(5):
                while (stored := await pk.store.get(ticket.id)).callback_url is not None:
                    await asyncio.sleep(0.01)
        assert len(stub.got) == 1
        headers, body = stub.got[0]
        assert _verify(secret, headers, body)
        assert json.loads(body)["data"] == {
            "status": "failed", "error": "work failed", "ticket_id": ticket.id, "tool": "work",
        }
        assert stored.callback_url is None and stored.callback_secret is None
    finally:
        stub.close()


async def test_callback_retry_survives_store_reopen(tmp_path):
    from fastmcp import FastMCP

    from taskparking_server import Parkable

    stub = _Stub([503, 200])
    try:
        path = tmp_path / "retry.sqlite"
        secret = _secret()
        store = SQLiteTicketStore(path)
        pk = Parkable(FastMCP("retry-first"), store=store, callbacks=FAST, tasks=False, events=False)
        ticket = await store.create(NewTicket("work", {}, callback_url=stub.url, callback_secret=secret))
        finished = await store.finish(ticket.id, "done", result={"n": 3})

        assert await pk.deliver_pending(limit=1) == 1
        assert len(stub.got) == 1
        assert (await store.get(ticket.id)).callback_secret == secret
        assert await store.claim_deliveries(now=finished.updated_at, lease_s=1, limit=1) == []
        await store.close()

        pk = Parkable(FastMCP("retry-second"), store_path=path, callbacks=FAST, tasks=False, events=False)
        async with asyncio.timeout(3):
            while (stored := await pk.store.get(ticket.id)).callback_url is not None:
                await pk.deliver_pending(limit=1)
                await asyncio.sleep(0.01)
        (h1, b1), (h2, b2) = stub.got
        assert h1["webhook-id"] == h2["webhook-id"] and b1 == b2
        assert _verify(secret, h1, b1) and _verify(secret, h2, b2)
        assert stored.callback_secret is None
    finally:
        stub.close()


async def test_ticket_finished_event_over_mcp(tmp_path):
    pytest.importorskip("fastmcp")
    pytest.importorskip("fastmcp_events")
    from fastmcp import Client, FastMCP
    from fastmcp_events import EventsClientExtension, list_events, poll_events_mcp

    from taskparking_server import Parkable

    mcp = FastMCP("ev")
    pk = Parkable(mcp, store_path=tmp_path / "t.sqlite", tasks=False)
    gate = asyncio.Event()

    @pk.tool(poll_interval_s=0.01)
    async def work(n: int) -> dict:
        """Work."""
        await gate.wait()
        return {"n": n}

    async with Client(mcp, extensions=[EventsClientExtension()]) as c:
        assert "ticket.finished" in {e.name for e in await list_events(c)}
        res = await c.call_tool("start_work", {"n": 5})
        tid = (res.data or res.structured_content)["ticket_id"]
        first = await poll_events_mcp(c, "ticket.finished", {"ticket_id": tid})
        assert first.events == [] and first.cursor is not None
        gate.set()
        await asyncio.sleep(0.1)
        second = await poll_events_mcp(c, "ticket.finished", {"ticket_id": tid}, cursor=first.cursor)
        assert [e.event_id for e in second.events] == [tid]
        assert second.events[0].data["result"] == {"n": 5}
        other = await poll_events_mcp(c, "ticket.finished", {"ticket_id": "T-other"}, cursor=first.cursor)
        assert other.events == []
