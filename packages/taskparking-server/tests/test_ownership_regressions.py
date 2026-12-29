"""A live same-host owner never loses its ticket, and a process that lost one can't finish it.
No fastmcp needed: Parkable is given a stand-in for the FastMCP object."""

import os
import socket

from taskparking_server import Parkable
from taskparking_server.store import NewTicket
from taskparking_server.tickets import SQLiteTicketStore


class _StubMCP:
    name = "stub"

    def tool(self, *a, **k):
        return lambda fn: fn


async def test_stale_heartbeat_from_live_local_pid_is_not_orphaned(tmp_path):
    path = tmp_path / "t.sqlite"
    store = SQLiteTicketStore(path)
    t = await store.create(NewTicket(
        "work", {}, style="managed", lease_owner=f"{socket.gethostname()}:{os.getpid()}:other",
    ))
    store._conn.execute("UPDATE tickets SET heartbeat_at = 0 WHERE id = ?", [t.id])   # laptop slept for hours
    pk = Parkable(_StubMCP(), store_path=path, tasks=False, events=False, auto_deliver=False,
                  heartbeat_s=0.1, stale_after_s=1)
    assert pk.is_orphaned(await store.get(t.id)) is False


async def test_remote_owner_with_stale_heartbeat_is_orphaned(tmp_path):
    path = tmp_path / "t.sqlite"
    store = SQLiteTicketStore(path)
    t = await store.create(NewTicket("work", {}, style="managed", lease_owner="another-host:123:x"))
    store._conn.execute("UPDATE tickets SET heartbeat_at = 0 WHERE id = ?", [t.id])
    pk = Parkable(_StubMCP(), store_path=path, tasks=False, events=False, auto_deliver=False,
                  heartbeat_s=0.1, stale_after_s=1)
    assert pk.is_orphaned(await store.get(t.id)) is True


async def test_finish_respects_owner(tmp_path):
    s = SQLiteTicketStore(tmp_path / "t.sqlite")
    t = await s.create(NewTicket("work", {}, style="managed", lease_owner="old", created_at=0))
    assert await s.claim(t, "new", stale_before=1)
    claimed = await s.get(t.id)
    assert claimed.lease_owner == "new" and claimed.status == "pending"
    assert await s.finish(t.id, "done", result=1, lease_owner="old") == claimed
    finished = await s.finish(t.id, "done", result=2, lease_owner="new")
    assert finished.status == "done" and finished.result == 2
    assert await s.get(t.id) == finished
