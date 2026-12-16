"""A live same-host owner never loses its ticket, and a process that lost one can't finish it.
No fastmcp needed: Parkable is given a stand-in for the FastMCP object."""

import os
import socket

from taskparking_server import Parkable
from taskparking_server.tickets import TicketStore


class _StubMCP:
    name = "stub"

    def tool(self, *a, **k):
        return lambda fn: fn


def test_stale_heartbeat_from_live_local_pid_is_not_orphaned(tmp_path):
    path = tmp_path / "t.sqlite"
    store = TicketStore(path)
    t = store.create("work", {}, owner=f"{socket.gethostname()}:{os.getpid()}:other")
    store._conn.execute("UPDATE tickets SET heartbeat_at = 0 WHERE id = ?", [t.id])   # laptop slept for hours
    pk = Parkable(_StubMCP(), store_path=path, tasks=False, heartbeat_s=0.1, stale_after_s=1)
    assert pk.is_orphaned(store.get(t.id)) is False


def test_remote_owner_with_stale_heartbeat_is_orphaned(tmp_path):
    path = tmp_path / "t.sqlite"
    store = TicketStore(path)
    t = store.create("work", {}, owner="another-host:123:x")
    store._conn.execute("UPDATE tickets SET heartbeat_at = 0 WHERE id = ?", [t.id])
    pk = Parkable(_StubMCP(), store_path=path, tasks=False, heartbeat_s=0.1, stale_after_s=1)
    assert pk.is_orphaned(store.get(t.id)) is True


def test_finish_respects_owner(tmp_path):
    s = TicketStore(tmp_path / "t.sqlite")
    t = s.create("work", {}, owner="old")
    assert s.claim(t, "new")
    assert s.finish(t.id, "done", result=1, owner="old") is False     # lost the ticket; can't overwrite
    assert s.finish(t.id, "done", result=2, owner="new") is True
    assert s.get(t.id).result == 2
