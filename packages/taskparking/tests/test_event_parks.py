"""Event parks (wait_on kind "event"): wake on the first matching event from an upstream's
MCP Events extension, by polling or by a webhook subscription.

No FastMCP needed: a stand-in replaces the four fastmcp_events functions the adapter uses
(list_events, poll_events_mcp, subscribe_webhook, unsubscribe_webhook). The webhook test
goes over real HTTP: the stand-in sends the verification challenge and the event to the
daemon's receiver, signed as a real server would."""

from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.request
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from taskparking import events_adapter, models, stdwebhooks
from taskparking.config import WebhookReceiverConfig


class MCPErrorStandIn(Exception):
    def __init__(self, code: int, message: str):
        super().__init__(message)
        self.code = code


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, tz=timezone.utc).isoformat()


class FakeEvents:
    def __init__(self, delivery=("poll",), polls=(), local_base: str | None = None, now: float = 0.0):
        self.delivery = list(delivery)
        self.polls = list(polls)
        self.local_base = local_base  # public https URL prefix -> the receiver's local http address
        self.now = now
        self.calls: list[tuple] = []
        self.subscribed: dict | None = None

    async def list_events(self, client):
        return [SimpleNamespace(name="build.finished", delivery=self.delivery)]

    async def poll_events_mcp(self, client, name, arguments=None, *, cursor=None, max_age_ms=None, max_events=None):
        self.calls.append(("poll", name, arguments, cursor))
        r = self.polls.pop(0)
        if isinstance(r, Exception):
            raise r
        return SimpleNamespace(events=r.get("events", []), cursor=r.get("cursor"), truncated=r.get("truncated", False),
                               has_more=False, next_poll_ms=r.get("next_poll_ms", 0))

    def _local(self, url: str) -> str:
        return self.local_base + url[url.index("/webhook/"):] if self.local_base else url

    def post(self, url: str, secret: str, body: dict, msg: str) -> tuple[int, dict]:
        raw = json.dumps(body).encode()
        req = urllib.request.Request(self._local(url), data=raw, method="POST",
                                     headers=stdwebhooks.signed_headers(secret, msg, raw, "sub_1"))
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read())

    async def subscribe_webhook(self, client, name, arguments=None, *, url, secret, cursor=None, max_age_ms=None,
                                ttl_ms=None):
        self.calls.append(("subscribe", name, arguments, cursor, ttl_ms))
        if self.subscribed is None:  # first subscribe: the server checks the endpoint wants deliveries
            code, body = await asyncio.to_thread(self.post, url, secret,
                                                 {"type": "verification", "challenge": "n1"}, "msg_verification_1")
            if code != 200 or body.get("challenge") != "n1":
                raise MCPErrorStandIn(-32027, "challenge failed")
        self.subscribed = {"url": url, "secret": secret, "arguments": arguments}
        return SimpleNamespace(id="sub_1", refresh_before=_iso(self.now + 3600), cursor=cursor or "c0",
                               truncated=False)

    async def unsubscribe_webhook(self, client, name, arguments=None, *, url):
        self.calls.append(("unsubscribe", name, arguments, url))


@pytest.fixture
def event_daemon(cfg, make_daemon, monkeypatch):
    async def _make(fake: FakeEvents, receiver: bool = False, public_url: str | None = None):
        if receiver:
            cfg.webhook_receiver = WebhookReceiverConfig(enabled=True, host="127.0.0.1", port=0,
                                                         public_url=public_url)
        d = make_daemon(in_memory={"ci": object()})  # describe() knows "ci"; client() is replaced below
        if receiver:
            await d.webhooks.start()
            fake.local_base = f"http://127.0.0.1:{d.webhooks.port}"
        fake.now = d.clock.now()
        monkeypatch.setattr(events_adapter, "_api", lambda: fake)

        async def client(name):
            return object()

        monkeypatch.setattr(d.upstream, "client", client)
        return d

    return _make


WAIT = {"kind": "event", "server": "ci", "name": "build.finished", "arguments": {"repo": "acme/api"}}
EVENT = {"eventId": "b-7", "name": "build.finished", "timestamp": "2026-12-08T10:00:00Z",
         "data": {"repo": "acme/api", "status": "passed"}}


async def test_poll_delivery(event_daemon, fake_waker, handoff, origin):
    fake = FakeEvents(polls=[{"cursor": "c0", "next_poll_ms": 30000}, {"cursor": "c1", "next_poll_ms": 30000},
                             {"events": [EVENT], "cursor": "c2"}])
    d = await event_daemon(fake)
    out = await d.park(handoff, WAIT, origin=origin)
    assert out["event"] == {"server": "ci", "name": "build.finished", "delivery": "poll"}
    p = d.store.get(out["parked_id"])
    assert p.check_args["cursor"] == "c0" and p.next_poll_at == pytest.approx(d.clock.now() + 30)
    d.clock.advance(31)
    assert await d.tick() == 0
    p = d.store.get(out["parked_id"])
    assert p.check_args["cursor"] == "c1" and p.next_poll_at == pytest.approx(d.clock.now() + 30)
    d.clock.advance(31)
    assert await d.tick() == 1
    p = d.store.get(out["parked_id"])
    assert p.status == models.DONE and p.result == EVENT
    assert [c[3] for c in fake.calls] == [None, "c0", "c1"]  # "from now", then each cursor
    assert all(c[2] == {"repo": "acme/api"} for c in fake.calls)
    assert fake_waker.calls[0]["parked_id"] == p.id


async def test_refused_subscription_fails_the_park(event_daemon, handoff, origin):
    fake = FakeEvents(polls=[{"cursor": "c0"}, MCPErrorStandIn(-32024, "Forbidden")])
    d = await event_daemon(fake)
    out = await d.park(handoff, WAIT, origin=origin)
    d.clock.advance(10)
    await d.tick()
    p = d.store.get(out["parked_id"])
    assert p.status == models.FAILED and p.result["kind"] == "upstream_tool_error" and "Forbidden" in p.result["error"]


async def test_park_errors_leave_nothing_behind(event_daemon, handoff, origin):
    d = await event_daemon(FakeEvents())
    with pytest.raises(ValueError, match="no event named"):
        await d.park(handoff, {**WAIT, "name": "nope"}, origin=origin)
    with pytest.raises(ValueError, match="doesn't offer webhook delivery"):
        await d.park(handoff, {**WAIT, "delivery": "webhook"}, origin=origin)
    with pytest.raises(ValueError, match="delivery"):
        await d.park(handoff, {**WAIT, "delivery": "push"}, origin=origin)
    with pytest.raises(ValueError, match="name"):
        await d.park(handoff, {"kind": "event", "server": "ci"}, origin=origin)
    assert d.store.list() == []


async def test_webhook_delivery_verify_deliver_unsubscribe(event_daemon, fake_waker, handoff, origin):
    fake = FakeEvents(delivery=("poll", "webhook"))
    d = await event_daemon(fake, receiver=True, public_url="https://tp.example.com")
    try:
        out = await d.park(handoff, WAIT, origin=origin)
        assert out["event"]["delivery"] == "webhook"
        p = d.store.get(out["parked_id"])
        assert p.check_args["subscription_id"] == "sub_1" and p.check_args["cursor"] == "c0"
        assert fake.subscribed["url"].startswith("https://tp.example.com/webhook/")
        assert p.next_poll_at < p.check_args["refresh_before"]  # renews before the grant ends

        # renewal: same subscription key, the last cursor, no second challenge
        d.clock.advance(p.next_poll_at - d.clock.now() + 1)
        fake.now = d.clock.now()
        await d.tick()
        assert fake.calls[-1][:4] == ("subscribe", "build.finished", {"repo": "acme/api"}, "c0")
        assert d.store.get(p.id).status == models.WAITING

        code, body = await asyncio.to_thread(fake.post, fake.subscribed["url"], fake.subscribed["secret"],
                                             {**EVENT, "cursor": "c3"}, "msg_1")
        assert code == 200 and body["completed"] is True
        p = d.store.get(p.id)
        assert p.status == models.DONE and p.result == {**EVENT, "cursor": "c3"}
        await d.watcher.drain(timeout=2)
        assert fake.calls[-1][0] == "unsubscribe" and fake.calls[-1][3] == fake.subscribed["url"]
    finally:
        await d.webhooks.stop()


async def test_webhook_falls_back_to_poll_without_https(event_daemon, handoff, origin):
    fake = FakeEvents(delivery=("poll", "webhook"), polls=[{"cursor": "c0"}])
    d = await event_daemon(fake, receiver=True)  # no public https URL
    try:
        out = await d.park(handoff, WAIT, origin=origin)
        assert out["event"]["delivery"] == "poll" and fake.calls[0][0] == "poll"
        with pytest.raises(ValueError, match="public https webhook URL"):
            await d.park(handoff, {**WAIT, "delivery": "webhook"}, origin=origin)
        assert len(d.store.list()) == 1
    finally:
        await d.webhooks.stop()


async def test_cancel_unsubscribes(event_daemon, handoff, origin):
    fake = FakeEvents(delivery=("webhook",))
    d = await event_daemon(fake, receiver=True, public_url="https://tp.example.com")
    try:
        out = await d.park(handoff, WAIT, origin=origin)
        await d.cancel(out["parked_id"])
        await d.watcher.drain(timeout=2)
        assert fake.calls[-1][0] == "unsubscribe"
        assert d.store.get(out["parked_id"]).status == models.CANCELLED
    finally:
        await d.webhooks.stop()


def test_renew_schedule():
    from taskparking.watcher import Watcher

    assert Watcher.event_renew_at(None, 100.0) == 3700.0
    assert Watcher.event_renew_at(100.0 + 3600, 100.0) == pytest.approx(100 + 3600 - 300)
    assert Watcher.event_renew_at(100.0 + 60, 100.0) == pytest.approx(100 + 60 - 30)
    assert Watcher.event_renew_at(100.0, 100.0) == 101.0


async def test_event_park_against_real_fastmcp_events(make_daemon, fake_waker, handoff, origin):
    """The real thing: a FastMCP server with the Events extension, in memory. Needs fastmcp and
    fastmcp-events (skipped otherwise)."""
    pytest.importorskip("fastmcp")
    pytest.importorskip("fastmcp_events")
    from fastmcp import FastMCP
    from fastmcp_events import EventsExtension
    from pydantic import BaseModel

    mcp = FastMCP("ci")
    ext = EventsExtension(poll_interval_ms=1000)
    mcp.add_extension(ext)

    @ext.event("build.finished")
    class BuildFinished(BaseModel):
        """A build finished."""

        repo: str
        status: str

        def for_subscription(self, repo: str) -> "BuildFinished | None":
            return self if self.repo == repo else None

    d = make_daemon(in_memory={"ci": mcp})
    out = await d.park(handoff, WAIT, origin=origin)
    assert out["event"]["delivery"] == "poll"
    await ext.emit(BuildFinished(repo="other/x", status="passed"), event_id="b-6")
    await ext.emit(BuildFinished(repo="acme/api", status="passed"), event_id="b-7")
    d.clock.advance(60)
    assert await d.tick() == 1
    p = d.store.get(out["parked_id"])
    assert p.status == models.DONE and p.result["eventId"] == "b-7"
    assert p.result["data"] == {"repo": "acme/api", "status": "passed"}
