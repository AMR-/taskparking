"""taskparking-server: ticket tools from one function; durable tickets; watcher env."""

import asyncio
import os
import socket
import subprocess
import sys
import threading
from datetime import datetime, timezone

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
    slow_started = asyncio.Event()
    slow_stopped = asyncio.Event()

    @pk.tool(poll_interval_s=0.01)
    async def work(n: int, label: str = "x") -> dict:
        """Do work."""
        if label == "cancel":
            slow_started.set()
            try:
                await asyncio.Future()
            finally:
                slow_stopped.set()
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
        to_cancel = (await c.call_tool("start_work", {"n": 0, "label": "cancel"})).data
        args = {"ticket_id": to_cancel["ticket_id"]}
        await asyncio.wait_for(slow_started.wait(), 2)
        assert (await c.call_tool("cancel_ticket", args)).data == {**args, "cancelled": True}
        assert slow_stopped.is_set()
        assert (await c.call_tool("check_ticket", args)).data["error"] == "cancelled"
        assert (await c.call_tool("cancel_ticket", args)).data == {**args, "cancelled": False}


async def test_ticket_survives_fresh_process(tmp_path):
    path = tmp_path / "tickets.sqlite"
    created = subprocess.run(
        [sys.executable, "-c",
         "import sys; from taskparking_server import TicketStore; "
         "s = TicketStore(sys.argv[1]); t = s.create('work', {'n': 1}); "
         "assert s.finish(t.id, status='done', result={'ok': True}); print(t.id)", str(path)],
        check=True, capture_output=True, text=True, timeout=10,
    )
    ticket_id = created.stdout.strip()

    mcp = FastMCP("t2")
    pk = Parkable(mcp, store_path=path, tasks=False)

    @pk.tool()
    async def work(n: int) -> dict:
        """."""
        return {"n": n}

    async with Client(mcp) as c:
        chk = _data(await c.call_tool("check_ticket", {"ticket_id": ticket_id}))
        assert chk["status"] == "done" and chk["result"] == {"ok": True}


async def test_interrupted_start_before_commit_does_not_dispatch(tmp_path, monkeypatch):
    mcp = FastMCP("interrupted-start")
    pk = Parkable(mcp, tmp_path / "interrupted.sqlite", callbacks=None)
    writing = threading.Event()
    release = threading.Event()
    original_create = pk.store.create
    written = []
    calls = []

    @pk.tool()
    async def work() -> dict:
        calls.append(True)
        return {}

    def create(*args, **kwargs):
        writing.set()
        assert release.wait(2)
        t = original_create(*args, **kwargs)
        written.append(t.id)
        return t

    monkeypatch.setattr(pk.store, "create", create)
    start = await mcp.get_tool("start_work")
    request = asyncio.create_task(start.fn())
    try:
        assert await asyncio.to_thread(writing.wait, 2)
        request.cancel()
        with pytest.raises(asyncio.CancelledError):
            await request
    finally:
        release.set()
    async with asyncio.timeout(2):
        while not written or pk.store.get(written[0]).status == "pending":
            await asyncio.sleep(0.01)
    assert pk.store.get(written[0]).error == "start interrupted before dispatch"
    assert calls == []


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
        assert (await c.call_tool("cancel_ticket", {"ticket_id": t.id})).data == {
            "ticket_id": t.id, "cancelled": False,
        }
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
    assert TicketStore(path).get(t.id).owner.startswith(pk.owner + ".")


async def test_rerun_on_restart(tmp_path):
    path = tmp_path / "tickets.sqlite"
    t = TicketStore(path).create("work", {"n": 5}, owner=f"{socket.gethostname()}:{_dead_pid()}:x")
    mcp, _ = _server(path, rerun_on_restart=True)
    async with Client(mcp) as c:
        await c.call_tool("check_ticket", {"ticket_id": t.id})
        await asyncio.sleep(0.05)
        chk = _data(await c.call_tool("check_ticket", {"ticket_id": t.id}))
    assert chk["status"] == "done" and chk["result"] == {"n": 50}


async def test_recovery_heartbeat_is_independent_of_check_request(tmp_path):
    path = tmp_path / "tickets.sqlite"
    stored = TicketStore(path)
    old = stored.create("work", {"n": 3}, owner=f"{socket.gethostname()}:{_dead_pid()}:x")
    release = asyncio.Event()
    entered = asyncio.Event()

    async def recover(ticket, pk):
        entered.set()
        await release.wait()
        assert pk.store.finish(ticket.id, status="done", result={"recovered": True})

    mcp, pk = _server(path, recover=recover, heartbeat_s=0.01, stale_after_s=1)
    args = {"ticket_id": old.id}
    async with Client(mcp) as c:
        assert (await c.call_tool("check_ticket", args)).data["status"] == "pending"
    await asyncio.wait_for(entered.wait(), 2)
    claimed = stored.get(old.id)
    assert claimed.owner.startswith(pk.owner + ".")
    async with asyncio.timeout(2):
        while stored.get(old.id).heartbeat_at == claimed.heartbeat_at:
            await asyncio.sleep(0.01)
    release.set()
    async with asyncio.timeout(2):
        while stored.get(old.id).status == "pending":
            await asyncio.sleep(0.01)
    assert stored.get(old.id).result == {"recovered": True}


async def test_recovery_without_finishing_or_handoff_becomes_terminal(tmp_path):
    path = tmp_path / "tickets.sqlite"
    stored = TicketStore(path)
    old = stored.create("work", {"n": 3})

    async def recover(ticket, pk):
        assert ticket.owner is not None

    mcp, _ = _server(path, recover=recover)
    args = {"ticket_id": old.id}
    async with Client(mcp) as c, asyncio.timeout(2):
        while True:
            check = (await c.call_tool("check_ticket", args)).data
            if check["status"] != "pending":
                break
            await asyncio.sleep(0.01)
    assert check["status"] == "failed" and "without finishing or handing off" in check["error"]


async def test_recovery_cancellation_distinguishes_request_from_finished_cleanup(tmp_path):
    path = tmp_path / "tickets.sqlite"
    old = TicketStore(path).create("work", {"n": 3})
    entered = asyncio.Event()
    stopping = asyncio.Event()
    release_cleanup = asyncio.Event()

    async def recover(ticket, pk):
        entered.set()
        try:
            await asyncio.Future()
        finally:
            stopping.set()
            await release_cleanup.wait()

    mcp, pk = _server(path, recover=recover)
    args = {"ticket_id": old.id}
    async with Client(mcp) as c:
        assert (await c.call_tool("check_ticket", args)).data["status"] == "pending"
        await asyncio.wait_for(entered.wait(), 2)
        try:
            reply = (await c.call_tool("cancel_ticket", args)).data
            assert reply == {**args, "cancelled": False, "cancellation_requested": True}
            assert stopping.is_set() and pk.store.get(old.id).status == "pending"
        finally:
            release_cleanup.set()
        async with asyncio.timeout(2):
            while pk.store.get(old.id).status == "pending":
                await asyncio.sleep(0.01)
        assert pk.store.get(old.id).error == "cancelled"


async def test_rerun_refuses_typed_snapshot_instead_of_changing_types(tmp_path):
    path = tmp_path / "tickets.sqlite"
    mcp = FastMCP("typed")
    pk = Parkable(mcp, path, rerun_on_restart=True)
    calls = []

    @pk.tool()
    async def work(at: datetime) -> dict:
        calls.append(at)
        return {"year": at.year}

    async with Client(mcp) as c, asyncio.timeout(2):
        first = (await c.call_tool("start_work", {"at": "2026-01-02T03:04:05Z"})).data
        while pk.store.get(first["ticket_id"]).status == "pending":
            await asyncio.sleep(0.01)
        finished = pk.store.get(first["ticket_id"])
        assert finished.result == {"year": 2026} and not finished.replayable
        assert calls == [datetime(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)]
        t = pk.store.create("work", {"at": calls[0]})
        assert not t.replayable
        check = (await c.call_tool("check_ticket", {"ticket_id": t.id})).data
        assert check["status"] == "failed" and "not replayable" in check["error"]
        assert len(calls) == 1


async def test_rerun_refuses_snapshot_from_a_different_signature(tmp_path):
    path = tmp_path / "changed-signature.sqlite"
    mcp = FastMCP("changed-signature")
    pk = Parkable(mcp, path, rerun_on_restart=True)
    calls = []

    @pk.tool()
    async def work(n: int, mode: str = "new-default") -> str:
        calls.append(n)
        return mode

    ticket = pk.store.create("work", {"n": 5, "old_mode": "configured"})
    assert ticket.replayable
    async with Client(mcp) as c:
        check = (await c.call_tool("check_ticket", {"ticket_id": ticket.id})).data
    assert check["status"] == "failed" and "do not match the current tool signature" in check["error"]
    assert calls == []


@pytest.mark.parametrize("ext", ["tasks", "events"])
def test_extension_registration_failure_is_not_silenced(ext):
    from fastmcp_events import EventsExtension
    from fastmcp_tasks import TasksExtension

    mcp = FastMCP("extensions")
    mcp.add_extension(TasksExtension() if ext == "tasks" else EventsExtension())
    with pytest.raises(ValueError, match="already registered"):
        Parkable(mcp, ":memory:", tasks=ext == "tasks", events=ext == "events", callbacks=None)


@pytest.mark.parametrize("option", ["tasks", "events"])
def test_extension_flags_reject_accidental_truthy_values(option):
    with pytest.raises(TypeError, match=f"{option} must be a bool"):
        Parkable(FastMCP("extensions"), ":memory:", **{option: "false"})


async def test_explicit_events_extension_serves_ticket_type():
    from fastmcp_events import EventsClientExtension, EventsExtension, list_events
    from fastmcp_tasks import TasksExtension

    mcp = FastMCP("explicit-extensions")
    events = EventsExtension()
    pk = Parkable(mcp, ":memory:", tasks=TasksExtension(), events=events)
    assert pk.tasks_enabled and pk.events_ext is events
    async with Client(mcp, extensions=[EventsClientExtension()]) as c:
        assert {event.name for event in await list_events(c)} == {"ticket.finished"}


async def test_start_output_schema_does_not_inherit_scalar_result(tmp_path):
    mcp = FastMCP("signature")
    parkable = Parkable(mcp, tmp_path / "schema.sqlite", events=False, callbacks=None)

    @parkable.tool()
    async def work(continuation: str) -> str:
        return continuation

    async with Client(mcp) as c:
        start = next(tool for tool in await c.list_tools() if tool.name == "start_work")
        assert start.output_schema["type"] == "object"
        assert "result" not in start.output_schema.get("properties", {})
        data = (await c.call_tool("start_work", {"continuation": "function argument"})).data
        assert data["status"] == "pending" and "continuation" not in data
        async with asyncio.timeout(2):
            while True:
                check = (await c.call_tool("check_ticket", {"ticket_id": data["ticket_id"]})).data
                if check["status"] != "pending":
                    break
                await asyncio.sleep(0.01)
        assert check["result"] == "function argument"


def test_watcher_env(monkeypatch):
    monkeypatch.delenv("TASKPARKING_WATCHER", raising=False)
    assert not is_watcher()
    require_noninteractive("login")  # no-op
    monkeypatch.setenv("TASKPARKING_WATCHER", "1")
    assert is_watcher()
    with pytest.raises(NonInteractiveError):
        require_noninteractive("login")


async def test_noninteractive_background_tool_becomes_failed_ticket(tmp_path, monkeypatch):
    monkeypatch.setenv("TASKPARKING_WATCHER", "1")
    mcp = FastMCP("noninteractive")
    pk = Parkable(mcp, tmp_path / "noninteractive.sqlite")

    @pk.tool()
    async def work() -> dict:
        require_noninteractive("login")
        raise AssertionError("prompt did not stop")

    async with Client(mcp) as c, asyncio.timeout(2):
        ticket = (await c.call_tool("start_work", {})).data
        while True:
            response = (await c.call_tool("check_ticket", {"ticket_id": ticket["ticket_id"]})).data
            if response["status"] != "pending":
                break
            await asyncio.sleep(0.01)
    assert response["status"] == "failed"
    assert response["error"].startswith("NonInteractiveError: login needs a human")
