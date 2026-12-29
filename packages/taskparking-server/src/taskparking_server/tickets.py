"""SQLite and in-memory implementations of the async ticket store.

Ownership: several processes may serve the same store (the agent's instance of
a server and TaskParking's daemon instance). Each ticket records its `owner`
("host:pid:nonce") and a `heartbeat_at` the owner refreshes while working.
Another process may take over a pending ticket only when the owner is
provably gone: same host and the PID is dead, or the heartbeat is stale.
Takeover compares the observed owner and heartbeat. The process lease is
independent of the authenticated principal that may see the ticket.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import secrets
import socket
import sqlite3
import stat
import sys
import threading
import time
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any

from taskparking_server.store import Delivery, NewTicket, TerminalStatus, Ticket, event_cursor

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
    finished_seq INTEGER,
    principal TEXT,
    replayable INTEGER NOT NULL DEFAULT 0
);
"""
HOSTNAME = socket.gethostname()
_OPEN_LOCK = threading.Lock()
BUSY_TIMEOUT_S = 2
_OUTBOX = """
CREATE TABLE IF NOT EXISTS ticket_callbacks (
    ticket_id TEXT PRIMARY KEY REFERENCES tickets(id),
    webhook_id TEXT NOT NULL,
    due_at REAL NOT NULL,
    lease_until REAL NOT NULL DEFAULT 0,
    attempt INTEGER NOT NULL DEFAULT 0,
    delivered INTEGER
)
"""


def make_owner_id() -> str:
    return f"{HOSTNAME}:{os.getpid()}:{secrets.token_hex(16)}"


def _pid_alive(pid: int) -> bool:
    """Liveness probe. os.kill(pid, 0) TERMINATES the target on Windows, so query there instead."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = (wintypes.HANDLE,)
        k32.CloseHandle.restype = wintypes.BOOL
        h = k32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: PID does not exist
        try:
            code = wintypes.DWORD()
            return not k32.GetExitCodeProcess(h, ctypes.byref(code)) or code.value == 259  # STILL_ACTIVE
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


def lease_is_orphaned(ticket: Ticket, *, stale_before: float, local_owner: str | None = None) -> bool:
    if ticket.style != "managed" or ticket.status != "pending":
        return False
    owner = ticket.lease_owner
    if owner and local_owner and (owner == local_owner or owner.startswith(local_owner + ".")):
        return True  # this instance can decide that it no longer supervises its own lease
    liveness = owner_liveness(owner)
    if liveness != "unknown":
        return liveness == "dead"
    heartbeat = ticket.heartbeat_at if ticket.heartbeat_at is not None else ticket.created_at
    return heartbeat < stale_before


def _json_value(value: Any) -> bool:
    if type(value) is list:
        return all(_json_value(item) for item in value)
    if type(value) is dict:
        return all(type(key) is str and _json_value(item) for key, item in value.items())
    if type(value) is float:
        return math.isfinite(value)
    return value is None or type(value) in (str, bool, int)


def _private_file(path: Path, *, create: bool = False) -> None:
    if create:
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        except FileExistsError:
            pass
        else:
            try:
                os.fchmod(fd, 0o600)
            finally:
                os.close(fd)
            return
    # Do not open/close an existing database or sidecar directly: POSIX
    # record locks held by SQLite in this process can be dropped on close.
    try:
        info = path.lstat()
        if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode):
            raise PermissionError("ticket store and sidecars must be regular files owned by the server user")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.chmod(path, 0o600, follow_symlinks=False)
    except FileNotFoundError:
        if create:
            raise


def _enable_wal(conn: sqlite3.Connection) -> None:
    deadline = time.monotonic() + BUSY_TIMEOUT_S
    while True:
        try:
            conn.execute("PRAGMA journal_mode=WAL").fetchone()
            return
        except sqlite3.OperationalError as error:
            # Concurrent openers upgrading a rollback-journal database can
            # see SQLITE_BUSY immediately, even with a SQLite busy timeout.
            if ((error.sqlite_errorcode & 0xFF) not in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}
                    or time.monotonic() >= deadline):
                raise
            time.sleep(0.02)


class SQLiteTicketStore:
    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            p = Path(self.path).expanduser()
            p.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if os.name == "posix":
                with _OPEN_LOCK:
                    _private_file(p, create=True)
                    for suffix in ("-wal", "-shm", "-journal"):
                        _private_file(p.with_name(p.name + suffix))
            self.path = str(p)
        # MCP callers use worker threads for this store. Bound SQLite lock waits
        # so a busy writer cannot occupy a worker indefinitely.
        self._conn = sqlite3.connect(
            self.path, check_same_thread=False, isolation_level=None, timeout=BUSY_TIMEOUT_S,
        )
        self._conn.row_factory = sqlite3.Row
        try:
            _enable_wal(self._conn)
            self._conn.execute("BEGIN IMMEDIATE")
            self._conn.execute(SCHEMA)
            cols = {r[1] for r in self._conn.execute("PRAGMA table_info(tickets)")}
            for col, typ in (("owner", "TEXT"), ("heartbeat_at", "REAL"), ("continuation", "TEXT"),
                             ("callback_url", "TEXT"), ("callback_secret", "TEXT"),
                             ("finished_seq", "INTEGER"), ("principal", "TEXT"),
                             ("replayable", "INTEGER NOT NULL DEFAULT 0"),
                             ("style", "TEXT NOT NULL DEFAULT 'managed'"),
                             ("cancel_requested", "INTEGER NOT NULL DEFAULT 0"),
                             ("cancelled", "INTEGER NOT NULL DEFAULT 0"), ("extra", "TEXT NOT NULL DEFAULT '{}'")):
                if col not in cols:
                    self._conn.execute(f"ALTER TABLE tickets ADD COLUMN {col} {typ}")
            self._conn.execute("CREATE INDEX IF NOT EXISTS tickets_status_idx ON tickets(status)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS tickets_finished_idx ON tickets(finished_seq)")
            self._conn.execute(_OUTBOX)
            self._conn.execute("CREATE INDEX IF NOT EXISTS ticket_callbacks_due ON ticket_callbacks(due_at) "
                               "WHERE delivered IS NULL")
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.close()
            raise
        self._lock = threading.RLock()

    @contextmanager
    def _transaction(self):
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def _select(self, sql: str, args=()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, args).fetchall()

    async def close(self) -> None:
        await asyncio.to_thread(self._close)

    def _close(self) -> None:
        with self._lock:
            self._conn.close()

    async def create(self, record: NewTicket, *, max_pending: int | None = None) -> Ticket:
        return await asyncio.to_thread(self._create, record.pending(), max_pending)

    def _create(self, t: Ticket, max_pending: int | None) -> Ticket:
        with self._transaction() as db:
            if max_pending is not None:
                count = db.execute("SELECT COUNT(*) FROM tickets WHERE status = 'pending'").fetchone()[0]
                _check_admission(count, max_pending)
            db.execute(
                "INSERT INTO tickets (id, tool, args, status, created_at, updated_at, owner, heartbeat_at, "
                "continuation, callback_url, callback_secret, principal, replayable, style) "
                "VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (t.id, t.tool, json.dumps(t.args), t.created_at, t.updated_at, t.lease_owner, t.heartbeat_at,
                 t.continuation, t.callback_url, t.callback_secret, t.principal, t.replayable, t.style),
            )
        return t

    async def get(self, ticket_id: str) -> Ticket | None:
        rows = await asyncio.to_thread(self._select, "SELECT * FROM tickets WHERE id = ?", (ticket_id,))
        return self._row(rows[0]) if rows else None

    async def finish(self, ticket_id: str, status: TerminalStatus, *, result: Any = None, error: str | None = None,
                     lease_owner: str | None = None, cancelled: bool = False,
                     extra: dict[str, Any] | None = None) -> Ticket:
        return await asyncio.to_thread(self._finish, ticket_id, status, result, error, lease_owner, cancelled, extra)

    def _finish(self, ticket_id, status, result, error, lease_owner, cancelled, extra) -> Ticket:
        with self._transaction() as db:
            row = db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
            if row is None:
                raise KeyError(ticket_id)
            ticket = self._row(row)
            if ticket.status != "pending" or ticket.lease_owner != lease_owner:
                return ticket
            seq = db.execute("SELECT COALESCE(MAX(finished_seq), 0) + 1 FROM tickets").fetchone()[0]
            t = ticket.terminal(status, time.time(), seq, result=result, error=error, cancelled=cancelled, extra=extra)
            db.execute(
                "UPDATE tickets SET status=?, result=?, error=?, updated_at=?, finished_seq=?, cancelled=?, extra=? "
                "WHERE id=?", (t.status, json.dumps(t.result), t.error, t.updated_at, seq, t.cancelled,
                              json.dumps(t.extra), t.id),
            )
            if t.callback_url:
                db.execute(
                    "INSERT INTO ticket_callbacks(ticket_id, webhook_id, due_at) VALUES (?, ?, ?)",
                    (t.id, "msg_" + secrets.token_hex(16), t.updated_at),
                )
            return t

    async def request_cancel(self, ticket_id: str) -> Ticket | None:
        def request() -> Ticket | None:
            with self._transaction() as db:
                db.execute("UPDATE tickets SET cancel_requested=1 WHERE id=? AND status='pending'", (ticket_id,))
                row = db.execute("SELECT * FROM tickets WHERE id=?", (ticket_id,)).fetchone()
                return self._row(row) if row else None

        return await asyncio.to_thread(request)

    async def claim(self, observed: Ticket, lease_owner: str, *, stale_before: float) -> bool:
        def claim() -> bool:
            if not lease_is_orphaned(observed, stale_before=stale_before, local_owner=_instance_owner(lease_owner)):
                return False
            with self._transaction() as db:
                return db.execute(
                    "UPDATE tickets SET owner=?, heartbeat_at=? WHERE id=? AND style='managed' AND status='pending' "
                    "AND owner IS ? AND heartbeat_at IS ?",
                    (lease_owner, time.time(), observed.id, observed.lease_owner, observed.heartbeat_at),
                ).rowcount == 1

        return await asyncio.to_thread(claim)

    async def heartbeat(self, ticket_ids: list[str], lease_owner: str) -> None:
        def beat() -> None:
            with self._transaction() as db:
                db.executemany("UPDATE tickets SET heartbeat_at=? WHERE id=? AND owner=? AND status='pending'",
                               [(time.time(), ticket_id, lease_owner) for ticket_id in ticket_ids])

        if ticket_ids:
            await asyncio.to_thread(beat)

    async def release(self, ticket_id: str, lease_owner: str) -> bool:
        def release() -> bool:
            with self._transaction() as db:
                return db.execute(
                    "UPDATE tickets SET owner=NULL, heartbeat_at=NULL WHERE id=? AND owner=? AND status='pending'",
                    (ticket_id, lease_owner),
                ).rowcount == 1

        return await asyncio.to_thread(release)

    async def pending(self) -> list[Ticket]:
        return [self._row(r) for r in await asyncio.to_thread(
            self._select, "SELECT * FROM tickets WHERE status='pending' ORDER BY created_at"
        )]

    async def find_orphaned(self, *, stale_before: float, local_owner: str | None = None) -> list[Ticket]:
        return [t for t in await self.pending()
                if lease_is_orphaned(t, stale_before=stale_before, local_owner=local_owner)]

    async def finished_head(self) -> str:
        rows = await asyncio.to_thread(self._select, "SELECT COALESCE(MAX(finished_seq), 0) FROM tickets")
        return str(rows[0][0])

    async def finished_after(self, ticket_id: str, cursor: str, limit: int) -> list[Ticket]:
        rows = await asyncio.to_thread(
            self._select, "SELECT * FROM tickets WHERE id=? AND finished_seq>? LIMIT ?",
            (ticket_id, event_cursor(cursor), max(0, limit)),
        )
        return [self._row(row) for row in rows]

    async def claim_deliveries(self, *, now: float, lease_s: float, limit: int) -> list[Delivery]:
        return await asyncio.to_thread(self._claim_deliveries, now, lease_s, limit)

    def _claim_deliveries(self, now: float, lease_s: float, limit: int) -> list[Delivery]:
        with self._transaction() as db:
            rows = db.execute(
                "SELECT t.*, c.webhook_id, c.attempt FROM ticket_callbacks c JOIN tickets t ON t.id=c.ticket_id "
                "WHERE c.delivered IS NULL AND c.due_at<=? AND c.lease_until<=? "
                "ORDER BY c.due_at, t.finished_seq LIMIT ?", (now, now, max(0, limit)),
            ).fetchall()
            db.executemany("UPDATE ticket_callbacks SET attempt=attempt+1, lease_until=? WHERE ticket_id=?",
                           [(now + lease_s, row["id"]) for row in rows])
            return [Delivery(self._row(row), row["webhook_id"], row["attempt"] + 1) for row in rows]

    async def settle_delivery(self, delivery: Delivery, *, delivered: bool, retry_at: float | None = None) -> bool:
        def settle() -> bool:
            with self._transaction() as db:
                changed = db.execute(
                    "UPDATE ticket_callbacks SET delivered=?, due_at=?, lease_until=0 "
                    "WHERE ticket_id=? AND webhook_id=? AND attempt=? AND delivered IS NULL AND lease_until>0",
                    (int(delivered) if retry_at is None else None, retry_at or 0, delivery.ticket.id,
                     delivery.webhook_id, delivery.attempt),
                ).rowcount == 1
                if changed and retry_at is None:
                    db.execute("UPDATE tickets SET callback_url=NULL, callback_secret=NULL WHERE id=?",
                               (delivery.ticket.id,))
                return changed

        return await asyncio.to_thread(settle)

    @staticmethod
    def _row(row: sqlite3.Row) -> Ticket:
        return Ticket(
            id=row["id"], tool=row["tool"], args=json.loads(row["args"]), status=row["status"],
            result=json.loads(row["result"]) if row["result"] else None, error=row["error"],
            created_at=row["created_at"], updated_at=row["updated_at"],
            lease_owner=row["owner"], heartbeat_at=row["heartbeat_at"], continuation=row["continuation"],
            callback_url=row["callback_url"], callback_secret=row["callback_secret"],
            finished_seq=row["finished_seq"], principal=row["principal"], replayable=bool(row["replayable"]),
            style=row["style"], cancel_requested=bool(row["cancel_requested"]), cancelled=bool(row["cancelled"]),
            extra=json.loads(row["extra"]),
        )


def _check_admission(count: int, maximum: int) -> None:
    if count >= maximum:
        raise RuntimeError(f"server busy: at most {maximum} pending tickets; try later")


def _instance_owner(lease_owner: str) -> str:
    return lease_owner.rsplit(":", 1)[0] + ":" + lease_owner.rsplit(":", 1)[-1].split(".", 1)[0]


class MemoryTicketStore:
    """Single-event-loop store with the same contract as SQLite."""

    def __init__(self) -> None:
        self._tickets: dict[str, Ticket] = {}
        self._outbox: dict[str, tuple[str, int, float, float]] = {}  # webhook ID, attempts, due, lease expiry
        self._finished = 0

    async def create(self, record: NewTicket, *, max_pending: int | None = None) -> Ticket:
        if max_pending is not None:
            _check_admission(sum(t.status == "pending" for t in self._tickets.values()), max_pending)
        if record.id in self._tickets:
            raise ValueError("ticket ID already exists")
        self._tickets[record.id] = t = record.pending()
        return deepcopy(t)

    async def get(self, ticket_id: str) -> Ticket | None:
        return deepcopy(self._tickets.get(ticket_id))

    async def finish(self, ticket_id: str, status: TerminalStatus, *, result: Any = None, error: str | None = None,
                     lease_owner: str | None = None, cancelled: bool = False,
                     extra: dict[str, Any] | None = None) -> Ticket:
        t = self._tickets[ticket_id]
        if t.status == "pending" and t.lease_owner == lease_owner:
            t = t.terminal(status, time.time(), self._finished + 1, result=result, error=error,
                           cancelled=cancelled, extra=extra)
            self._finished += 1
            self._tickets[ticket_id] = t
            if t.callback_url:
                self._outbox[ticket_id] = ("msg_" + secrets.token_hex(16), 0, t.updated_at, 0)
        return deepcopy(t)

    async def request_cancel(self, ticket_id: str) -> Ticket | None:
        t = self._tickets.get(ticket_id)
        if t is not None and t.status == "pending":
            self._tickets[ticket_id] = t = replace(t, cancel_requested=True)
        return deepcopy(t)

    async def finished_head(self) -> str:
        return str(self._finished)

    async def finished_after(self, ticket_id: str, cursor: str, limit: int) -> list[Ticket]:
        after = event_cursor(cursor)
        t = self._tickets.get(ticket_id)
        return [deepcopy(t)] if limit > 0 and t and (t.finished_seq or 0) > after else []

    async def claim(self, observed: Ticket, lease_owner: str, *, stale_before: float) -> bool:
        t = self._tickets.get(observed.id)
        if (t is None or t.lease_owner != observed.lease_owner or t.heartbeat_at != observed.heartbeat_at
                or not lease_is_orphaned(t, stale_before=stale_before, local_owner=_instance_owner(lease_owner))):
            return False
        self._tickets[t.id] = replace(t, lease_owner=lease_owner, heartbeat_at=time.time())
        return True

    async def heartbeat(self, ticket_ids: list[str], lease_owner: str) -> None:
        for ticket_id in ticket_ids:
            t = self._tickets.get(ticket_id)
            if t and t.status == "pending" and t.lease_owner == lease_owner:
                self._tickets[t.id] = replace(t, heartbeat_at=time.time())

    async def release(self, ticket_id: str, lease_owner: str) -> bool:
        t = self._tickets.get(ticket_id)
        if not t or t.status != "pending" or t.lease_owner != lease_owner:
            return False
        self._tickets[t.id] = replace(t, lease_owner=None, heartbeat_at=None)
        return True

    async def find_orphaned(self, *, stale_before: float, local_owner: str | None = None) -> list[Ticket]:
        return deepcopy([t for t in self._tickets.values()
                         if lease_is_orphaned(t, stale_before=stale_before, local_owner=local_owner)])

    async def claim_deliveries(self, *, now: float, lease_s: float, limit: int) -> list[Delivery]:
        ready = sorted((due, self._tickets[key].finished_seq, key) for key, (_, _, due, until) in self._outbox.items()
                       if due <= now and until <= now)
        out = []
        for due, _, key in ready[:max(0, limit)]:
            webhook_id, attempt, _, _ = self._outbox[key]
            self._outbox[key] = (webhook_id, attempt + 1, due, now + lease_s)
            out.append(Delivery(deepcopy(self._tickets[key]), webhook_id, attempt + 1))
        return out

    async def settle_delivery(self, delivery: Delivery, *, delivered: bool, retry_at: float | None = None) -> bool:
        key = delivery.ticket.id
        current = self._outbox.get(key)
        if current is None or current[:2] != (delivery.webhook_id, delivery.attempt) or current[3] == 0:
            return False
        if retry_at is None:
            del self._outbox[key]
            self._tickets[key] = replace(self._tickets[key], callback_url=None, callback_secret=None)
        else:
            self._outbox[key] = (delivery.webhook_id, delivery.attempt, retry_at, 0)
        return True
