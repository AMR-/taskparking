"""Ticket convention: the optional `continuation` field."""

from __future__ import annotations

import asyncio
import inspect
from typing import get_origin

import pytest

from taskparking.conformance import FAIL, PASS, run_checks
from taskparking_server import Parkable, current_ticket
from taskparking_server.store import CONTINUATION_MAX, NewTicket
from taskparking_server.tickets import SQLiteTicketStore

from test_conformance import FakeServer, _nosleep


class EchoServer(FakeServer):
    """FakeServer that stores and echoes `continuation`."""

    async def call(self, tool, args):
        if tool == "start_job" and "continuation" in args:
            res = await super().call(tool, {k: v for k, v in args.items() if k != "continuation"})
            self.tickets[res.data["ticket_id"]]["continuation"] = args["continuation"]
            res.data["continuation"] = args["continuation"]
            return res
        res = await super().call(tool, args)
        t = self.tickets.get(args.get("ticket_id", ""))
        if tool == "check_ticket" and t and "continuation" in t and isinstance(res.data, dict):
            res.data["continuation"] = t["continuation"]
        return res


async def _check(server, **kw):
    return await run_checks(server, "fake", "start_job", {}, timeout_s=5, sleep=_nosleep, **kw)


async def test_checker_continuation_pass_and_fail():
    r = await _check(EchoServer(), check_continuation=True)
    got = {c.name: c.status for c in r.checks if c.level == 0}
    assert got == {
        "start accepts continuation": PASS,
        "start returns continuation verbatim": PASS,
        "check returns continuation verbatim": PASS,
    }
    assert r.passed and r.level >= 1

    r = await _check(FakeServer(), check_continuation=True)
    got = {c.name: c.status for c in r.checks if c.level == 0}
    assert got["start returns continuation verbatim"] == FAIL
    assert got["check returns continuation verbatim"] == FAIL
    assert not r.passed and r.level >= 1  # optional checks never lower the level
    r = await _check(FakeServer())
    assert not [c for c in r.checks if c.level == 0] and r.passed


async def test_ticket_store_continuation(tmp_path):
    s = SQLiteTicketStore(tmp_path / "t.sqlite")
    t = await s.create(NewTicket(
        "job", {"a": 1}, style="managed", lease_owner="me", continuation='{"resume": "step 3"}',
    ))
    assert (await s.get(t.id)).continuation == '{"resume": "step 3"}'
    plain = await s.create(NewTicket("job", {}))
    assert (await s.get(plain.id)).continuation is None
    with pytest.raises(ValueError, match="larger than"):
        await s.create(NewTicket("job", {}, continuation="x" * (CONTINUATION_MAX + 1)))


class FakeMCP:
    """Captures tools registered by Parkable (no FastMCP needed)."""

    name = "fake"

    def __init__(self):
        self.tools = {}

    def tool(self, name=None, description=None, task=None, **kw):
        def deco(fn):
            self.tools[name or fn.__name__] = fn
            return fn
        return deco


async def test_parkable_start_accepts_and_check_returns_continuation():
    mcp = FakeMCP()
    pk = Parkable(mcp, store_path=":memory:", tasks=False, events=False, auto_deliver=False)
    seen = {}

    @pk.tool()
    async def slow(x: int, y: str = "a") -> dict:
        t = current_ticket()
        seen["ticket"] = (t.id, t.continuation) if t else None
        return {"x": x}

    start = mcp.tools["start_slow"]
    params = inspect.signature(start).parameters
    # v1.2 also adds the level 3 callback arguments (see test_callbacks_events.py in taskparking-server)
    assert list(params) == ["x", "y", "continuation", "callback_url", "callback_secret"]
    assert all(params[n].default is None for n in ("continuation", "callback_url", "callback_secret"))
    assert "continuation" in start.__annotations__
    assert get_origin(inspect.signature(start).return_annotation) is dict
    out = await start(x=1, continuation="resume me")
    assert out["continuation"] == "resume me"
    for _ in range(50):
        if (await pk.store.get(out["ticket_id"])).status != "pending":
            break
        await asyncio.sleep(0.01)
    chk = await mcp.tools["check_ticket"](out["ticket_id"])
    assert chk["status"] == "done" and chk["result"] == {"x": 1} and chk["continuation"] == "resume me"
    assert seen["ticket"] == (out["ticket_id"], "resume me")
    assert (await pk.store.get(out["ticket_id"])).args == {"x": 1, "y": "a"}  # continuation isn't a tool argument
    plain = await start(x=2)
    await asyncio.sleep(0.05)
    assert "continuation" not in await mcp.tools["check_ticket"](plain["ticket_id"])
    assert await slow(3) == {"x": 3} and seen["ticket"] is None  # direct call: no ticket


async def test_parkable_tool_that_uses_the_name_itself():
    mcp = FakeMCP()
    pk = Parkable(mcp, store_path=":memory:", tasks=False, events=False, auto_deliver=False)

    @pk.tool()
    async def job(continuation: str = "") -> str:
        return continuation

    out = await mcp.tools["start_job"](continuation="mine")
    await asyncio.sleep(0.05)
    t = await pk.store.get(out["ticket_id"])
    assert t.args == {"continuation": "mine"} and t.continuation is None
