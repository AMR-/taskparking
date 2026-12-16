"""Durable ticket store (SQLite). A ticket must be resolvable by a fresh process.

Ownership: several processes may serve the same store (the agent's instance of
a server and TaskParking's daemon instance). Each ticket records its `owner`
("host:pid:nonce") and a `heartbeat_at` the owner refreshes while working.
Another process may take over a pending ticket only when the owner is
provably gone: same host and the PID is dead, or the heartbeat is stale.
Takeover compares the observed owner and heartbeat. The process lease is
independent of the authenticated principal that may see the ticket.
"""

from __future__ import annotations

import json
import logging
import math
import os
import secrets
import socket
import sqlite3
import stat
import sys
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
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
    finished_seq INTEGER,
    principal TEXT,
    replayable INTEGER NOT NULL DEFAULT 0
);
"""
log = logging.getLogger(__name__)
HOSTNAME = socket.gethostname()
_OPEN_LOCK = threading.Lock()
_FINISH_LEASE: ContextVar[tuple["TicketStore", str, str] | None] = ContextVar("ticket_finish_lease", default=None)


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


def owner_is_dead(owner: str | None) -> bool:
    return owner_liveness(owner) == "dead"


@dataclass
class Ticket:
    id: str
    tool: str
    args: dict[str, Any] = field(repr=False)
    status: str  # pending | done | failed
    result: Any = None
    error: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    owner: str | None = None
    heartbeat_at: float | None = None
    continuation: str | None = None  # convention v1.1: stored and returned verbatim, never interpreted
    callback_url: str | None = field(default=None, repr=False)
    callback_secret: str | None = field(default=None, repr=False)
    finished_seq: int | None = None  # order in which tickets finished (the ticket.finished event cursor)
    principal: str | None = field(default=None, repr=False)
    replayable: bool = False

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
CALLBACK_RETENTION_S = 3600
BUSY_TIMEOUT_S = 2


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


class TicketStore:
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
                             ("replayable", "INTEGER NOT NULL DEFAULT 0")):
                if col not in cols:
                    self._conn.execute(f"ALTER TABLE tickets ADD COLUMN {col} {typ}")
            self._conn.execute("CREATE INDEX IF NOT EXISTS tickets_status_idx ON tickets(status)")
            self._conn.execute("CREATE INDEX IF NOT EXISTS tickets_finished_idx ON tickets(finished_seq)")
            self._conn.execute("COMMIT")
        except BaseException:
            self._conn.close()
            raise
        self._lock = threading.RLock()
        # Called with the ticket id after every successful finish() (Parkable sends callbacks from it).
        self.on_finish: Callable[[str], None] | None = None
        self.expire_callbacks()

    def create(self, tool: str, args: dict[str, Any], owner: str | None = None,
               continuation: str | None = None, callback_url: str | None = None,
               callback_secret: str | None = None, *, principal: str | None = None,
               max_pending: int | None = None) -> Ticket:
        if continuation is not None:
            continuation = str(continuation)
            if len(continuation.encode()) > CONTINUATION_MAX:
                raise ValueError(f"continuation is larger than {CONTINUATION_MAX} bytes")
        now = time.time()
        args_json = json.dumps(args, default=str)
        replayable = _json_value(args)
        with self._lock:
            if max_pending is not None:
                self._conn.execute("BEGIN IMMEDIATE")
            try:
                if max_pending is not None:
                    pending = self._conn.execute("SELECT COUNT(*) FROM tickets WHERE status = 'pending'").fetchone()[0]
                    if pending >= max_pending:
                        raise RuntimeError(f"server busy: at most {max_pending} pending tickets; try later")
                for _ in range(8):
                    ticket_id = "T-" + secrets.token_hex(16)
                    cur = self._conn.execute(
                        "INSERT INTO tickets (id, tool, args, status, created_at, updated_at, owner, heartbeat_at, "
                        "continuation, callback_url, callback_secret, principal, replayable) "
                        "VALUES (?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO NOTHING",
                        [ticket_id, tool, args_json, now, now, owner, now, continuation,
                         callback_url, callback_secret, principal, replayable],
                    )
                    if cur.rowcount == 1:
                        if max_pending is not None:
                            self._conn.execute("COMMIT")
                        return Ticket(id=ticket_id, tool=tool, args=args, status="pending",
                                      created_at=now, updated_at=now, owner=owner, heartbeat_at=now,
                                      continuation=continuation, callback_url=callback_url,
                                      callback_secret=callback_secret, principal=principal, replayable=replayable)
                raise RuntimeError("could not allocate a unique ticket ID")
            except BaseException:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
                raise

    def finish(self, ticket_id: str, status: str, result: Any = None, error: str | None = None,
               owner: str | None = None) -> bool:
        """Finish a pending ticket under its current lease (or an unowned standalone ticket)."""
        if status not in {"done", "failed"}:
            raise ValueError("finish requires terminal status 'done' or 'failed'")
        lease = _FINISH_LEASE.get()
        if lease is not None and lease[0] is self and lease[1] == ticket_id:
            if owner is not None and owner != lease[2]:
                return False
            owner = lease[2]
        # finished_seq numbers finishes in order (one statement, so it's atomic under SQLite's write lock):
        # it is the cursor of the ticket.finished event.
        q = ("UPDATE tickets SET status = ?, result = ?, error = ?, updated_at = ?, "
             "finished_seq = (SELECT COALESCE(MAX(finished_seq), 0) + 1 FROM tickets) "
             "WHERE id = ? AND status = 'pending' AND owner IS ?")
        params = [status, json.dumps(result, default=str, allow_nan=False) if result is not None else None,
                  error, time.time(), ticket_id, owner]
        with self._lock:
            cur = self._conn.execute(q, params)
            done = cur.rowcount == 1
        if done and self.on_finish is not None:
            try:
                self.on_finish(ticket_id)
            except Exception:
                log.exception("finish hook failed for ticket %s", ticket_id)
        return done

    def heartbeat(self, ticket_ids: list[str], owner: str) -> None:
        if not ticket_ids:
            return
        now = time.time()
        with self._lock:
            size = self._conn.getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER) - 2
            for start in range(0, len(ticket_ids), size):
                group = ticket_ids[start : start + size]
                qs = ", ".join("?" for _ in group)
                self._conn.execute(
                    f"UPDATE tickets SET heartbeat_at = ? WHERE owner = ? AND status = 'pending' AND id IN ({qs})",
                    [now, owner, *group],
                )

    def claim(self, observed: Ticket, new_owner: str) -> bool:
        """Take over a pending ticket only if the observed lease is still current."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE tickets SET owner = ?, heartbeat_at = ? "
                "WHERE id = ? AND status = 'pending' AND owner IS ? AND heartbeat_at IS ?",
                [new_owner, time.time(), observed.id, observed.owner, observed.heartbeat_at],
            )
            return cur.rowcount == 1

    def get(self, ticket_id: str) -> Ticket | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM tickets WHERE id = ?", [ticket_id]).fetchone()
        return self._row(row) if row else None

    def get_visible(self, ticket_id: str, principal: str | None) -> Ticket | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM tickets WHERE id = ? AND principal IS ?", [ticket_id, principal]
            ).fetchone()
        return self._row(row) if row else None

    def migrate_callback_arguments(self, *tools: str) -> None:
        """Upgrade tools that used to store their own callback credentials in args.

        Call at startup for tools that now delegate callbacks to Parkable, after
        stopping workers running the old tool implementations.
        """
        if not tools:
            return
        placeholders = ", ".join("?" for _ in tools)
        candidates = (
            f"SELECT id, args, status, callback_url, callback_secret FROM tickets WHERE tool IN ({placeholders}) "
            """AND (instr(args, '"callback_url"') > 0 OR instr(args, '"callback_secret"') > 0)"""
        )
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                for row in self._conn.execute(candidates, tools).fetchall():
                    args = json.loads(row["args"])
                    if "callback_url" not in args and "callback_secret" not in args:
                        continue
                    url = args.pop("callback_url", None)
                    secret = args.pop("callback_secret", None)
                    if row["status"] != "pending" or row["callback_url"] is not None:
                        url, secret = row["callback_url"], row["callback_secret"]
                    elif not isinstance(url, str) or not url or (secret is not None and not isinstance(secret, str)):
                        url = secret = None
                    self._conn.execute(
                        "UPDATE tickets SET args = ?, callback_url = ?, callback_secret = ? WHERE id = ?",
                        [json.dumps(args), url, secret, row["id"]],
                    )
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def clear_callback(self, ticket_id: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE tickets SET callback_url = NULL, callback_secret = NULL WHERE id = ? AND status != 'pending'",
                [ticket_id],
            )

    def expire_callbacks(self) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE tickets SET callback_url = NULL, callback_secret = NULL "
                "WHERE status != 'pending' AND updated_at < ? AND callback_url IS NOT NULL",
                [time.time() - CALLBACK_RETENTION_S],
            )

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
            raise ValueError("invalid ticket event cursor") from None
        if not 0 <= after <= (1 << 63) - 1:
            raise ValueError("invalid ticket event cursor")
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
        return Ticket(
            id=row["id"], tool=row["tool"], args=json.loads(row["args"]), status=row["status"],
            result=json.loads(row["result"]) if row["result"] else None, error=row["error"],
            created_at=row["created_at"], updated_at=row["updated_at"],
            owner=row["owner"], heartbeat_at=row["heartbeat_at"], continuation=row["continuation"],
            callback_url=row["callback_url"], callback_secret=row["callback_secret"],
            finished_seq=row["finished_seq"], principal=row["principal"], replayable=bool(row["replayable"]),
        )
