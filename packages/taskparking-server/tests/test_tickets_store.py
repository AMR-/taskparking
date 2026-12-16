"""TicketStore ownership primitives (no fastmcp needed)."""

import multiprocessing
import os
import socket
import subprocess
import sys
import threading
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor

import pytest

from taskparking_server import tickets
from taskparking_server.tickets import TicketStore, make_owner_id, owner_is_dead


def test_owner_is_dead():
    me = f"{socket.gethostname()}:{os.getpid()}:x"
    assert owner_is_dead(me) is False
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    proc.wait()
    assert owner_is_dead(f"{socket.gethostname()}:{proc.pid}:x") is True
    assert owner_is_dead("another-host:1:x") is False   # can't prove it from here
    assert owner_is_dead(None) is True


def test_claim_is_compare_and_swap(tmp_path):
    s = TicketStore(tmp_path / "t.sqlite")
    t = s.create("work", {}, owner="a")
    with s._lock:
        s._conn.execute("UPDATE tickets SET heartbeat_at = heartbeat_at + 1 WHERE id = ?", [t.id])
    assert s.claim(t, "b") is False
    fresh = s.get(t.id)
    assert fresh.owner == "a"
    assert s.claim(fresh, "b") is True
    assert s.claim(fresh, "c") is False
    owned = s.get(t.id)
    assert owned.owner == "b"
    assert s.finish(t.id, "done", result=1) is False
    assert s.finish(t.id, "done", result=1, owner="b")
    assert s.claim(owned, "c") is False


def test_ticket_id_has_128_bits_and_insert_retries_collision(monkeypatch):
    s = TicketStore()
    values = iter(("a" * 32, "a" * 32, "b" * 32))
    entropy = []

    def token_hex(size):
        entropy.append(size)
        return next(values)

    monkeypatch.setattr(tickets.secrets, "token_hex", token_hex)
    first = s.create("first", {}, principal="alice")
    second = s.create("second", {}, principal="bob")
    assert entropy == [16, 16, 16]
    assert first.id == "T-" + "a" * 32 and second.id == "T-" + "b" * 32
    assert s.get_visible(first.id, "bob") is None
    assert s.get_visible(first.id, None) is None
    assert s.get_visible(first.id, "alice").tool == "first"


def test_finish_requires_terminal_status_and_bounded_cursor():
    s = TicketStore()
    t = s.create("work", {})
    with pytest.raises(ValueError, match="terminal"):
        s.finish(t.id, "pending")
    assert s.get(t.id).status == "pending" and s.finished_head() == "0"
    with pytest.raises(ValueError, match="cursor"):
        s.finished_after(t.id, str(1 << 63), 1)


def test_heartbeat_only_touches_own_pending(tmp_path):
    s = TicketStore(tmp_path / "t.sqlite")
    mine, theirs = s.create("w", {}, owner="me"), s.create("w", {}, owner="them")
    s._conn.execute("UPDATE tickets SET heartbeat_at = 0")
    s.heartbeat([mine.id, theirs.id], "me")
    assert s.get(mine.id).heartbeat_at > 0 and s.get(theirs.id).heartbeat_at == 0


def test_migrates_old_schema(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite"
    c = sqlite3.connect(path)
    c.execute("CREATE TABLE tickets (id TEXT PRIMARY KEY, tool TEXT NOT NULL, args TEXT NOT NULL, status TEXT NOT NULL, "
              "result TEXT, error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL)")
    c.execute("INSERT INTO tickets VALUES ('T-1', 'w', '{}', 'pending', NULL, NULL, 1, 1)")
    c.commit()
    c.close()
    s = TicketStore(path)
    t = s.get("T-1")
    assert t.owner is None and t.heartbeat_at is None
    assert s.get_visible(t.id, None).id == "T-1"
    assert s.get_visible(t.id, "shared-owner") is None
    assert not t.replayable


def _legacy_store(path):
    import sqlite3

    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE tickets (id TEXT PRIMARY KEY, tool TEXT NOT NULL, args TEXT NOT NULL, status TEXT NOT NULL, "
        "result TEXT, error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL);"
        """INSERT INTO tickets VALUES ('T-legacy', 'work', '{}', 'done', '{"old": true}', NULL, 1, 2);"""
    )
    conn.close()


def test_concurrent_migration_preserves_legacy_row(tmp_path):
    path = tmp_path / "concurrent.sqlite"
    _legacy_store(path)
    barrier = threading.Barrier(4, timeout=5)

    def reopen(_index):
        barrier.wait()
        return TicketStore(path).get_visible("T-legacy", None).result

    with ThreadPoolExecutor(4) as executor:
        assert list(executor.map(reopen, range(4))) == [{"old": True}] * 4


def _process_barrier(barrier):
    barrier.wait()


def _reopen_and_admit(path):
    store = TicketStore(path)
    legacy = store.get("T-legacy")
    assert legacy.check_response()["result"] == {"old": True} and not legacy.replayable
    try:
        return store.create("work", {"n": 1}, max_pending=1).id
    except RuntimeError as err:
        assert "at most 1 pending tickets" in str(err)
        return None


def test_concurrent_processes_can_migrate_and_observe_same_admission_limit(tmp_path):
    path = tmp_path / "shared-legacy.sqlite"
    _legacy_store(path)
    ctx = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(3, mp_context=ctx, initializer=_process_barrier,
                             initargs=(ctx.Barrier(3, timeout=20),)) as pool:
        admitted = [ticket_id for ticket_id in pool.map(_reopen_and_admit, [path] * 3) if ticket_id is not None]
    assert len(admitted) == 1
    assert [ticket.id for ticket in TicketStore(path).pending()] == admitted


@pytest.mark.skipif(os.name != "posix", reason="POSIX filesystem permission bits")
def test_store_and_sidecars_have_owner_only_permissions(tmp_path):
    path = tmp_path / "store.sqlite"
    store = TicketStore(path)
    ticket = store.create("work", {})
    assert (path.stat().st_mode & 0o777) == 0o600
    for suffix in ("-wal", "-shm"):
        assert (path.with_name(path.name + suffix).stat().st_mode & 0o777) == 0o600
    path.chmod(0o644)
    reopened = TicketStore(path)
    assert (path.stat().st_mode & 0o777) == 0o600
    assert reopened.get(ticket.id).id == ticket.id


def test_owner_ids_are_unique():
    assert make_owner_id() != make_owner_id()
