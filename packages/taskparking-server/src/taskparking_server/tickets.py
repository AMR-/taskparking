"""Durable ticket store (SQLite). A ticket must be resolvable by a fresh process.

Ownership: several processes may serve the same store (the agent's instance of
a server and TaskParking's daemon instance). Each ticket records its `owner`
("host:pid:nonce") and a `heartbeat_at` the owner refreshes while working.
Another process may take over a pending ticket only when the owner is
provably gone: same host and the PID is dead, or the heartbeat is stale.
Takeover is compare-and-swap on the owner column, so two survivors can't both
claim it.
"""

from __future__ import annotations

import json
import os
import sys
import secrets
import socket
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY,
    tool TEXT NOT NULL,
    args TEXT NOT NULL,
    status TEXT NOT NULL,
    result TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    owner TEXT,
    heartbeat_at REAL,
    continuation TEXT,
    callback_url TEXT,
    callback_secret TEXT,
    finished_seq INTEGER
);
CREATE INDEX IF NOT EXISTS tickets_status_idx ON tickets(status);
"""
# Created after the migration below adds finished_seq to older stores.
INDEXES = "CREATE INDEX IF NOT EXISTS tickets_finished_idx ON tickets(finished_seq)"

HOSTNAME = socket.gethostname()


def make_owner_id() -> str:
    return f"{HOSTNAME}:{os.getpid()}:{secrets.token_hex(3)}"


def _pid_alive(pid: int) -> bool:
    """Liveness probe. os.kill(pid, 0) TERMINATES the target on Windows, so query there instead."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes

        k32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            return bool(k32.GetExitCodeProcess(h, ctypes.byref(code))) and code.value == 259  # STILL_ACTIVE
        finally:
            k32.CloseHandle(h)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def owner_liveness(owner: str | None) -> str:
    """'alive' | 'dead' | 'unknown' (other host, or unparsable)."""
    if not owner:
        return "dead"
    host, _, rest = owner.partition(":")
    pid_s = rest.split(":", 1)[0]
    if host != HOSTNAME or not pid_s.isdigit():
        return "unknown"
    return "alive" if _pid_alive(int(pid_s)) else "dead"


def owner_is_dead(owner: str | None) -> bool:
    return owner_liveness(owner) == "dead"


@dataclass
class Ticket:
    id: str
    tool: str
    args: dict[str, Any]
    status: str  # pending | done | failed
    result: Any = None
    error: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    owner: str | None = None
    heartbeat_at: float | None = None
    continuation: str | None = None  # convention v1.1: stored and returned verbatim, never interpreted
    callback_url: str | None = None  # convention level 3: where to POST the ticket.finished event
    callback_secret: str | None = None  # whsec_ secret to sign it with (Standard Webhooks); optional
    finished_seq: int | None = None  # order in which tickets finished (the ticket.finished event cursor)

    def check_response(self) -> dict[str, Any]:
        """What check_ticket returns for this ticket (and the data of its ticket.finished event)."""
        out: dict[str, Any] = {"status": self.status, "ticket_id": self.id, "tool": self.tool}
        if self.status == "done":
            out["result"] = self.result
        if self.error:
            out["error"] = self.error
        if self.continuation is not None:
            out["continuation"] = self.continuation
        return out


CONTINUATION_MAX = 16 * 1024


class TicketStore:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            p = Path(self.path).expanduser()
            p.parent.mkdir(parents=True, exist_ok=True)
            self.path = str(p)
        self._conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None, timeout=10)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(tickets)")}
        for col, typ in (("owner", "TEXT"), ("heartbeat_at", "REAL"), ("continuation", "TEXT"),
                         ("callback_url", "TEXT"), ("callback_secret", "TEXT"),
                         ("finished_seq", "INTEGER")):  # migrate older stores
            if col not in cols:
                self._conn.execute(f"ALTER TABLE tickets ADD COLUMN {col} {typ}")
        self._conn.execute(INDEXES)
        self._lock = threading.RLock()
        # Called with the ticket id after every successful finish() (Parkable sends callbacks from it).
        self.on_finish: Callable[[str], None] | None = None

    def create(self, tool: str, args: dict[str, Any], owner: str | None = None,
               continuation: str | None = None, callback_url: str | None = None,
               callback_secret: str | None = None) -> Ticket:
        if continuation is not None:
            continuation = str(continuation)
            if len(continuation.encode()) > CONTINUATION_MAX:
                raise ValueError(f"continuation is larger than {CONTINUATION_MAX} bytes")
        now = time.time()
        t = Ticket(id="T-" + secrets.token_hex(4), tool=tool, args=args, status="pending",
                   created_at=now, updated_at=now, owner=owner, heartbeat_at=now, continuation=continuation,
                   callback_url=callback_url, callback_secret=callback_secret)
        with self._lock:
            self._conn.execute(
                "INSERT INTO tickets (id, tool, args, status, created_at, updated_at, owner, heartbeat_at, continuation, "
                "callback_url, callback_secret) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [t.id, tool, json.dumps(args, default=str), "pending", now, now, owner, now, continuation,
                 callback_url, callback_secret],
            )
        return t

    def finish(self, ticket_id: str, status: str, result: Any = None, error: str | None = None,
               owner: str | None = None) -> bool:
        """Finish a pending ticket. With `owner`, only if this owner still holds it (so a process
        that lost the ticket to a takeover cannot overwrite the new owner's outcome)."""
        # finished_seq numbers finishes in order (one statement, so it's atomic under SQLite's write lock):
        # it is the cursor of the ticket.finished event.
        q = ("UPDATE tickets SET status = ?, result = ?, error = ?, updated_at = ?, "
             "finished_seq = (SELECT COALESCE(MAX(finished_seq), 0) + 1 FROM tickets) "
             "WHERE id = ? AND status = 'pending'")
        params: list[Any] = [status, json.dumps(result, default=str) if result is not None else None, error, time.time(), ticket_id]
        if owner is not None:
            q += " AND owner = ?"
            params.append(owner)
        with self._lock:
            cur = self._conn.execute(q, params)
            done = cur.rowcount == 1
        if done and self.on_finish is not None:
            try:
                self.on_finish(ticket_id)
            except Exception:  # noqa: BLE001 — a callback problem never undoes a finish
                pass
        return done

    def heartbeat(self, ticket_ids: list[str], owner: str) -> None:
        if not ticket_ids:
            return
        qs = ", ".join("?" for _ in ticket_ids)
        with self._lock:
            self._conn.execute(
                f"UPDATE tickets SET heartbeat_at = ? WHERE owner = ? AND status = 'pending' AND id IN ({qs})",
                [time.time(), owner, *ticket_ids],
            )

    def claim(self, ticket_id: str, expected_owner: str | None, new_owner: str) -> bool:
        """Take over a pending ticket iff it is still owned by expected_owner."""
        with self._lock:
            if expected_owner is None:
                cur = self._conn.execute(
                    "UPDATE tickets SET owner = ?, heartbeat_at = ? WHERE id = ? AND status = 'pending' AND owner IS NULL",
                    [new_owner, time.time(), ticket_id])
            else:
                cur = self._conn.execute(
                    "UPDATE tickets SET owner = ?, heartbeat_at = ? WHERE id = ? AND status = 'pending' AND owner = ?",
                    [new_owner, time.time(), ticket_id, expected_owner])
            return cur.rowcount == 1

    def get(self, ticket_id: str) -> Ticket | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tickets WHERE id = ?", [ticket_id]).fetchone()
        return self._row(row) if row else None

    # -- the ticket.finished event (see taskparking_server.events.FinishedTickets) ------------

    def finished_head(self) -> str:
        """The current position: the cursor a new subscription starts from."""
        with self._lock:
            row = self._conn.execute("SELECT COALESCE(MAX(finished_seq), 0) FROM tickets").fetchone()
        return str(row[0])

    def finished_after(self, ticket_id: str, cursor: str, limit: int) -> list[Ticket]:
        """This ticket, if it finished after `cursor` (at most `limit`; a ticket finishes once)."""
        try:
            after = int(cursor)
        except (TypeError, ValueError):
            raise ValueError(f"bad cursor {cursor!r}") from None
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM tickets WHERE id = ? AND finished_seq > ? ORDER BY finished_seq LIMIT ?",
                [ticket_id, after, max(1, int(limit))]).fetchall()
        return [self._row(r) for r in rows]

    def pending(self) -> list[Ticket]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM tickets WHERE status = 'pending' ORDER BY created_at").fetchall()
        return [self._row(r) for r in rows]

    @staticmethod
    def _row(row: sqlite3.Row) -> Ticket:
        keys = row.keys()
        return Ticket(
            id=row["id"], tool=row["tool"], args=json.loads(row["args"]), status=row["status"],
            result=json.loads(row["result"]) if row["result"] else None, error=row["error"],
            created_at=row["created_at"], updated_at=row["updated_at"],
            owner=row["owner"] if "owner" in keys else None,
            heartbeat_at=row["heartbeat_at"] if "heartbeat_at" in keys else None,
            continuation=row["continuation"] if "continuation" in keys else None,
            callback_url=row["callback_url"] if "callback_url" in keys else None,
            callback_secret=row["callback_secret"] if "callback_secret" in keys else None,
            finished_seq=row["finished_seq"] if "finished_seq" in keys else None,
        )
