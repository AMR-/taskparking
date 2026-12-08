"""taskparking-server: ticket tools from one function; durable tickets; watcher env."""

import asyncio
import os
import socket
import subprocess
import sys

import pytest

from taskparking_server import NonInteractiveError, TicketStore, is_watcher, require_noninteractive

fastmcp = pytest.importorskip("fastmcp")
from fastmcp import Client, FastMCP  # noqa: E402

from taskparking_server import Parkable  # noqa: E402


def _dead_pid() -> int:
    """A PID that existed and is now gone."""
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    return proc.pid


def _data(res):
    return res.data if getattr(res, "data", None) is not None else res.structured_content


async def test_start_check_cancel_roundtrip(tmp_path):
    mcp = FastMCP("t")
    pk = Parkable(mcp, store_path=tmp_path / "tickets.sqlite", tasks=False)

    @pk.tool(poll_interval_s=0.01)
    async def work(n: int, label: str = "x") -> dict:
        """Do work."""
        await asyncio.sleep(0.05)
        return {"n": n * 2, "label": label}

    async with Client(mcp) as c:
        names = {t.name for t in await c.list_tools()}
        assert {"work", "start_work", "check_ticket", "cancel_ticket"} <= names
        t = _data(await c.call_tool("start_work", {"n": 21}))
        assert t["status"] == "pending" and t["ticket_id"].startswith("T-")
        chk = _data(await c.call_tool("check_ticket", {"ticket_id": t["ticket_id"]}))
        assert chk["status"] == "pending"
        await asyncio.sleep(0.1)
        chk = _data(await c.call_tool("check_ticket", {"ticket_id": t["ticket_id"]}))
        assert chk["status"] == "done" and chk["result"] == {"n": 42, "label": "x"}
        unknown = _data(await c.call_tool("check_ticket", {"ticket_id": "T-nope"}))
        assert unknown["status"] == "failed"


async def test_ticket_survives_fresh_process(tmp_path):
    """A second Parkable on the same SQLite file answers for a ticket the first created."""
    path = tmp_path / "tickets.sqlite"
    s1 = TicketStore(path)
    t = s1.create("work", {"n": 1})
    s1.finish(t.id, status="done", result={"ok": True})

    mcp = FastMCP("t2")
    pk = Parkable(mcp, store_path=path, tasks=False)

    @pk.tool()
    async def work(n: int) -> dict:
        """."""
        return {"n": n}

    async with Client(mcp) as c:
        chk = _data(await c.call_tool("check_ticket", {"ticket_id": t.id}))
        assert chk["status"] == "done" and chk["result"] == {"ok": True}


def _server(path, **kw):
    mcp = FastMCP("srv")
    pk = Parkable(mcp, store_path=path, tasks=False, **kw)

    @pk.tool()
    async def work(n: int) -> dict:
        """."""
        return {"n": n * 10}

    return mcp, pk


async def test_live_owners_ticket_is_not_stolen(tmp_path):
    """Regression: a second instance must not fail a ticket another live process is working on."""
    path = tmp_path / "tickets.sqlite"
    live_owner = f"{socket.gethostname()}:{os.getpid()}:other"   # this PID is alive
    t = TicketStore(path).create("work", {"n": 1}, owner=live_owner)
    mcp, _ = _server(path)
    async with Client(mcp) as c:
        chk = _data(await c.call_tool("check_ticket", {"ticket_id": t.id}))
    assert chk["status"] == "pending"
    assert TicketStore(path).get(t.id).owner == live_owner


async def test_dead_pid_owner_is_failed_without_recovery(tmp_path):
    path = tmp_path / "tickets.sqlite"
    t = TicketStore(path).create("work", {"n": 1}, owner=f"{socket.gethostname()}:{_dead_pid()}:x")
    mcp, _ = _server(path)
    async with Client(mcp) as c:
        chk = _data(await c.call_tool("check_ticket", {"ticket_id": t.id}))
    assert chk["status"] == "failed" and "stopped" in chk["error"]


async def test_stale_heartbeat_from_other_host_is_orphaned(tmp_path):
    path = tmp_path / "tickets.sqlite"
    store = TicketStore(path)
    t = store.create("work", {"n": 2}, owner="some-other-host:123:x")
    mcp, _ = _server(path, rerun_on_restart=True, stale_after_s=60)
    async with Client(mcp) as c:
        assert _data(await c.call_tool("check_ticket", {"ticket_id": t.id}))["status"] == "pending"  # fresh heartbeat
        store._conn.execute("UPDATE tickets SET heartbeat_at = heartbeat_at - 3600 WHERE id = ?", [t.id])
        await c.call_tool("check_ticket", {"ticket_id": t.id})  # takes over and re-runs
        await asyncio.sleep(0.05)
        chk = _data(await c.call_tool("check_ticket", {"ticket_id": t.id}))
    assert chk["status"] == "done" and chk["result"] == {"n": 20}


async def test_recover_hook_resumes_work(tmp_path):
    path = tmp_path / "tickets.sqlite"
    t = TicketStore(path).create("work", {"n": 3}, owner=f"{socket.gethostname()}:{_dead_pid()}:x")
    seen = []

    async def recover(ticket, parkable):
        seen.append(ticket.id)

        async def finish_later():
            await asyncio.sleep(0.02)
            return {"recovered": ticket.args["n"]}

        parkable.run_in_background(ticket, finish_later())

    mcp, pk = _server(path, recover=recover)
    async with Client(mcp) as c:
        assert _data(await c.call_tool("check_ticket", {"ticket_id": t.id}))["status"] == "pending"
        await asyncio.sleep(0.1)
        chk = _data(await c.call_tool("check_ticket", {"ticket_id": t.id}))
    assert seen == [t.id] and chk["status"] == "done" and chk["result"] == {"recovered": 3}
    assert TicketStore(path).get(t.id).owner == pk.owner


async def test_rerun_on_restart(tmp_path):
    path = tmp_path / "tickets.sqlite"
    t = TicketStore(path).create("work", {"n": 5}, owner=f"{socket.gethostname()}:{_dead_pid()}:x")
    mcp, _ = _server(path, rerun_on_restart=True)
    async with Client(mcp) as c:
        await c.call_tool("check_ticket", {"ticket_id": t.id})
        await asyncio.sleep(0.05)
        chk = _data(await c.call_tool("check_ticket", {"ticket_id": t.id}))
    assert chk["status"] == "done" and chk["result"] == {"n": 50}


def test_watcher_env(monkeypatch):
    monkeypatch.delenv("TASKPARKING_WATCHER", raising=False)
    assert not is_watcher()
    require_noninteractive("login")  # no-op
    monkeypatch.setenv("TASKPARKING_WATCHER", "1")
    assert is_watcher()
    with pytest.raises(NonInteractiveError):
        require_noninteractive("login")
