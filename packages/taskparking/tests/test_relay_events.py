"""Relay over MCP Events: the hosted `taskparking.relay_job` reader, and a relay that claims on
events (plus on startup and a timer) and long-polls while the stream is down.

No FastMCP needed: the reader is called directly, and the relay gets a stand-in event source."""

from __future__ import annotations

import asyncio
import contextlib

import pytest

from taskparking.identity import Identity
from taskparking.relay_client import Relay
from taskparking.relay_events import read_relay_jobs
from taskparking.remote import RemoteError

ALICE = Identity("acme", "alice", source="token")
BOB = Identity("acme", "bob", source="token")


def test_reader_scopes_jobs_to_user_and_machine(make_daemon, clock):
    d = make_daemon()
    events, cur = read_relay_jobs(d, ALICE, "laptop-1", None)
    assert events == [] and float(cur) == clock.now()  # "from now"
    assert d.store.relays("acme", "alice", clock.now() - 1) == ["laptop-1"]  # reading counts as being seen
    clock.advance(1)
    j1 = d.store.enqueue_relay_job("acme", "alice", "laptop-1", "P-00000001", "wake", {}, clock.now())
    clock.advance(1)
    d.store.enqueue_relay_job("acme", "alice", "laptop-2", None, "notify", {}, clock.now())  # another machine
    d.store.enqueue_relay_job("acme", "bob", None, None, "notify", {}, clock.now())  # another user
    clock.advance(1)
    j3 = d.store.enqueue_relay_job("acme", "alice", None, None, "notify", {}, clock.now())  # any machine
    events, cur2 = read_relay_jobs(d, ALICE, "laptop-1", cur)
    assert [e["event_id"] for e in events] == [j1, j3]
    assert events[0]["data"] == {"job_id": j1, "kind": "wake", "parked_id": "P-00000001"}
    assert read_relay_jobs(d, ALICE, "laptop-1", cur2) == ([], cur2)
    # a claimed job is no longer news
    d.store.claim_relay_jobs("acme", "alice", "laptop-1", clock.now(), 120)
    assert read_relay_jobs(d, ALICE, "laptop-1", cur)[0] == []


def test_reader_refuses_local_and_bad_input(make_daemon):
    from taskparking.identity import LOCAL

    d = make_daemon()
    with pytest.raises(PermissionError):
        read_relay_jobs(d, LOCAL, "laptop-1", None)
    with pytest.raises(ValueError):
        read_relay_jobs(d, ALICE, "--evil", None)
    with pytest.raises(ValueError):
        read_relay_jobs(d, ALICE, "laptop-1", "not-a-number")


class Remote:
    url = "https://tp.example"
    token = "tp_x"

    def __init__(self):
        self.claims = 0
        self.fail_claims = False

    async def relay_jobs(self, machine, wait):
        self.claims += 1
        if self.fail_claims:
            raise RemoteError("down")
        return []

    async def relay_done(self, job_id, ok, report):
        pass


def _relay(cfg, events):
    cfg.relay.sweep_seconds = 3600
    return Relay(cfg, client=Remote(), desktop=lambda t, b: asyncio.sleep(0, True), events=events)


async def test_claims_on_start_and_on_each_event(cfg):
    feed: asyncio.Queue = asyncio.Queue()

    @contextlib.asynccontextmanager
    async def events():
        async def gen():
            while True:
                item = await feed.get()
                if item is None:
                    return
                yield item
        yield gen()

    r = _relay(cfg, events)
    stop = asyncio.Event()
    task = asyncio.create_task(r.events_session(stop))
    await asyncio.sleep(0.05)
    assert r.client.claims == 1  # catch-up claim on start
    await feed.put({"job_id": "J-1"})
    await feed.put({"job_id": "J-2"})
    await asyncio.sleep(0.05)
    assert r.client.claims == 3
    stop.set()
    await asyncio.wait_for(task, 2)


async def test_stream_end_is_an_error_so_run_falls_back(cfg):
    @contextlib.asynccontextmanager
    async def events():
        async def gen():
            if False:
                yield None
        yield gen()

    r = _relay(cfg, events)
    with pytest.raises(RemoteError, match="ended"):
        await asyncio.wait_for(r.events_session(asyncio.Event()), 2)


async def test_run_events_long_polls_while_stream_is_down_then_retries(cfg, monkeypatch):
    attempts = []

    @contextlib.asynccontextmanager
    async def events():
        attempts.append(1)
        raise ConnectionError("no route")
        yield  # pragma: no cover

    r = _relay(cfg, events)
    stop = asyncio.Event()
    longpolls = []

    async def fake_longpoll(stop_, for_s=None):
        longpolls.append(for_s)
        if len(longpolls) >= 2:
            stop.set()

    monkeypatch.setattr(r, "_run_longpoll", fake_longpoll)
    await asyncio.wait_for(r._run_events(stop), 2)
    assert len(attempts) == 2 and longpolls == [30.0, 60.0]  # back off, then try the stream again


async def test_transport_longpoll_or_missing_fastmcp_events(cfg, monkeypatch):
    r = _relay(cfg, None)
    called = []

    async def fake_longpoll(stop, for_s=None):
        called.append("longpoll")

    async def fake_events(stop):
        called.append("events")

    monkeypatch.setattr(r, "_run_longpoll", fake_longpoll)
    monkeypatch.setattr(r, "_run_events", fake_events)
    cfg.relay.transport = "longpoll"
    await r.run_forever(asyncio.Event())
    cfg.relay.transport = "events"
    monkeypatch.setattr(Relay, "events_available", staticmethod(lambda: False))
    await r.run_forever(asyncio.Event())
    monkeypatch.setattr(Relay, "events_available", staticmethod(lambda: True))
    await r.run_forever(asyncio.Event())
    assert called == ["longpoll", "longpoll", "events"]
