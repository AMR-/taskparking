"""TicketStore ownership primitives (no fastmcp needed)."""

import os
import socket
import subprocess
import sys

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
    assert s.claim(t.id, "a", "b") is True
    assert s.claim(t.id, "a", "c") is False
    assert s.get(t.id).owner == "b"
    s.finish(t.id, "done", result=1)
    assert s.claim(t.id, "b", "c") is False          # not pending any more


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


def test_owner_ids_are_unique():
    assert make_owner_id() != make_owner_id()
