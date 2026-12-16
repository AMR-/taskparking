"""Side-by-side path end to end, in-process: a server built with taskparking-server
hands out a ticket; the daemon polls check_ticket and wakes. Needs fastmcp."""

import asyncio

import pytest

fastmcp = pytest.importorskip("fastmcp")
from fastmcp import FastMCP  # noqa: E402

from taskparking import models  # noqa: E402
from taskparking_server import Parkable, require_noninteractive  # noqa: E402


def make_hello(delay: float = 0.2, auth_required: bool = False) -> FastMCP:
    mcp = FastMCP("hello")
    parkable = Parkable(mcp, store_path=":memory:", tasks=False)

    @parkable.tool(poll_interval_s=0.01)
    async def ask_expert(question: str) -> dict:
        """Ask."""
        if auth_required:
            require_noninteractive("Slack login")
        await asyncio.sleep(delay)
        if "fail" in question:
            raise RuntimeError("nobody knew")
        return {"answer": f"re: {question}", "answered_by": "priya"}

    return mcp


async def test_ticket_park_completes_and_wakes(make_daemon, fake_waker, handoff, origin):
    d = make_daemon(in_memory={"hello": make_hello()})
    t = await d.upstream.call_tool("hello", "start_ask_expert", {"question": "how do deploys work"})
    assert t["status"] == "pending" and t["check_tool"] == "check_ticket"
    out = await d.park(handoff, {"kind": "ticket", "server": "hello", "tool": "check_ticket",
                                 "args": {"ticket_id": t["ticket_id"]}, "poll_interval_s": 0.01}, origin=origin)
    d.clock.advance(1)
    assert await d.tick() == 0  # still pending
    await asyncio.sleep(0.3)
    d.clock.advance(1)
    assert await d.tick() == 1
    p = d.store.get(out["parked_id"])
    assert p.status == models.DONE
    assert p.result["answer"] == "re: how do deploys work"
    assert fake_waker.calls[0]["parked_id"] == p.id


async def test_ticket_failure_outcome(make_daemon, fake_waker, handoff, origin):
    d = make_daemon(in_memory={"hello": make_hello()})
    t = await d.upstream.call_tool("hello", "start_ask_expert", {"question": "please fail"})
    out = await d.park(handoff, {"kind": "ticket", "server": "hello", "tool": "check_ticket",
                                 "args": {"ticket_id": t["ticket_id"]}, "poll_interval_s": 0.01}, origin=origin)
    await asyncio.sleep(0.3)
    d.clock.advance(1)
    assert await d.tick() == 1
    p = d.store.get(out["parked_id"])
    assert p.status == models.FAILED and "nobody knew" in str(p.result)
    assert fake_waker.calls[0]["outcome"] == models.FAILED


async def test_blocked_auth_notifies_once_and_stops_polling(make_daemon, fake_waker, handoff, origin, monkeypatch):
    monkeypatch.setenv("TASKPARKING_WATCHER", "1")
    d = make_daemon(in_memory={"hello": make_hello(auth_required=True)})
    # start_ask_expert itself succeeds (work is launched in the background and fails there);
    # make the *check* fail with an auth error by pointing the park at ask_expert directly.
    out = await d.park(handoff, {"kind": "ticket", "server": "hello", "tool": "ask_expert",
                                 "args": {"question": "x"}, "poll_interval_s": 0.01}, origin=origin)
    d.clock.advance(1)
    assert await d.tick() == 0
    p = d.store.get(out["parked_id"])
    assert p.status == models.BLOCKED_AUTH and "human" in p.last_error
    d.clock.advance(100)
    assert await d.tick() == 0  # not polled again
    await d.watcher.drain()
    assert [n["event"] for n in d.store.notifications(out["parked_id"])] == ["blocked_auth"]
    assert fake_waker.calls == []  # blocked_auth goes through the notify waker, not the park's waker


async def test_idle_upstream_is_reaped_after_last_park(make_daemon, handoff, origin):
    d = make_daemon(in_memory={"hello": make_hello(delay=0.05)})
    route = d.upstream.bind("hello", cwd=origin["cwd"])
    t = await d.upstream.call_tool(route, "start_ask_expert", {"question": "q"})
    out = await d.park(handoff, {"kind": "ticket", "server": "hello", "tool": "check_ticket",
                                 "args": {"ticket_id": t["ticket_id"]}, "poll_interval_s": 0.01}, origin=origin)
    assert d.upstream._conns[route.binding]
    assert d.store.get(out["parked_id"]).upstream_binding == route.binding
    assert await d.upstream.reap_idle() == []
    await asyncio.sleep(0.1)
    d.clock.advance(1)
    assert await d.tick() == 1
    assert d.store.get(out["parked_id"]).status == models.DONE
    # idle_seconds is 0 in the test config; with no active parks the connection is closed on the next tick
    await d.tick()
    assert route.binding not in d.upstream._conns
