"""Approval Desk owns its SQLite schema and implements the async store contract."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from pathlib import Path
from typing import Any, TypeVar

from taskparking_server.store import Delivery, NewTicket, TerminalStatus, Ticket, event_cursor
from taskparking_server.tickets import lease_is_orphaned

SCHEMA = """
CREATE TABLE IF NOT EXISTS tickets (
    id TEXT PRIMARY KEY NOT NULL,
    tool TEXT NOT NULL,
    args TEXT NOT NULL,
    style TEXT NOT NULL CHECK (style IN ('managed', 'external')),
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'failed')),
    result TEXT,
    error TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    lease_owner TEXT,
    heartbeat_at REAL,
    continuation TEXT,
    callback_url TEXT,
    callback_secret TEXT,
    finished_seq INTEGER UNIQUE,
    principal TEXT,
    replayable INTEGER NOT NULL,
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    cancelled INTEGER NOT NULL DEFAULT 0,
    extra TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS tickets_pending ON tickets(style, created_at) WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS approvals (
    ticket_id TEXT PRIMARY KEY NOT NULL REFERENCES tickets(id),
    item TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'pending' CHECK (state IN ('pending', 'approved', 'failed', 'cancelled'))
);
CREATE INDEX IF NOT EXISTS approvals_pending ON approvals(item) WHERE state = 'pending';

CREATE TABLE IF NOT EXISTS outbox (
    ticket_id TEXT PRIMARY KEY NOT NULL REFERENCES tickets(id),
    webhook_id TEXT NOT NULL UNIQUE,
    ready_at REAL NOT NULL,
    lease_until REAL,
    attempt INTEGER NOT NULL DEFAULT 0,
    outcome TEXT CHECK (outcome IN ('delivered', 'exhausted'))
);
CREATE INDEX IF NOT EXISTS outbox_ready ON outbox(ready_at, ticket_id) WHERE outcome IS NULL;
"""

_T = TypeVar("_T")


def _encode(value: Any) -> str:
    return json.dumps(value, allow_nan=False)


def _ticket(row: sqlite3.Row) -> Ticket:
    values = dict(row)
    for key in ("args", "result", "extra"):
        if values[key] is not None:
            values[key] = json.loads(values[key])
    for key in ("replayable", "cancel_requested", "cancelled"):
        values[key] = bool(values[key])
    return Ticket(**values)


def _get(db: sqlite3.Connection, ticket_id: str) -> Ticket | None:
    row = db.execute("SELECT * FROM tickets WHERE id = ?", (ticket_id,)).fetchone()
    return _ticket(row) if row is not None else None


class ApprovalStore:
    """Short transactions on per-operation connections; no event-loop I/O."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser().absolute()

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, isolation_level=None, timeout=5.0)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
        return db

    async def initialize(self) -> None:
        def init() -> None:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            # Ticket rows can contain webhook credentials. Create the DB with private permissions.
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass
            else:
                os.close(fd)
            with closing(self._connect()) as db:
                db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "\nCOMMIT;")

        await asyncio.to_thread(init)

    async def _run(self, operation: Callable[[sqlite3.Connection], _T], *, write: bool = False) -> _T:
        def run() -> _T:
            with closing(self._connect()) as db, db:
                if write:
                    db.execute("BEGIN IMMEDIATE")
                return operation(db)

        return await asyncio.to_thread(run)

    async def create(self, record: NewTicket, *, max_pending: int | None = None) -> Ticket:
        return await self._create(record, max_pending)

    async def create_approval(self, record: NewTicket, *, max_pending: int | None = None) -> Ticket:
        item = record.args.get("item")
        if record.style != "external" or not isinstance(item, str) or not item.strip():
            raise ValueError("an approval requires an external ticket and a non-blank item")
        return await self._create(record, max_pending, item=item)

    async def _create(self, record: NewTicket, max_pending: int | None, *, item: str | None = None) -> Ticket:
        ticket = record.pending()

        def insert(db: sqlite3.Connection) -> Ticket:
            if max_pending is not None:
                pending = db.execute("SELECT COUNT(*) FROM tickets WHERE status = 'pending'").fetchone()[0]
                if pending >= max_pending:
                    raise RuntimeError(f"server busy: at most {max_pending} pending tickets; try later")
            db.execute(
                """INSERT INTO tickets (id, tool, args, style, created_at, updated_at, lease_owner, heartbeat_at,
                                        continuation, callback_url, callback_secret, principal, replayable)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (ticket.id, ticket.tool, _encode(ticket.args), ticket.style, ticket.created_at, ticket.updated_at,
                 ticket.lease_owner, ticket.heartbeat_at, ticket.continuation, ticket.callback_url,
                 ticket.callback_secret, ticket.principal, ticket.replayable),
            )
            if item is not None:
                db.execute("INSERT INTO approvals (ticket_id, item) VALUES (?, ?)", (ticket.id, item))
            return ticket

        return await self._run(insert, write=True)

    async def get(self, ticket_id: str) -> Ticket | None:
        return await self._run(lambda db: _get(db, ticket_id))

    async def approval_item(self, ticket_id: str) -> str | None:
        def lookup(db: sqlite3.Connection) -> str | None:
            row = db.execute("SELECT item FROM approvals WHERE ticket_id = ?", (ticket_id,)).fetchone()
            return row["item"] if row is not None else None

        return await self._run(lookup)

    async def pending_approval(self, item: str) -> Ticket | None:
        def lookup(db: sqlite3.Connection) -> Ticket | None:
            row = db.execute(
                """SELECT t.* FROM tickets t JOIN approvals a ON a.ticket_id = t.id
                   WHERE a.state = 'pending' AND a.item = ? ORDER BY t.created_at, t.id LIMIT 1""",
                (item,),
            ).fetchone()
            return _ticket(row) if row is not None else None

        return await self._run(lookup)

    async def finish(
        self, ticket_id: str, status: TerminalStatus, *, result: Any = None, error: str | None = None,
        lease_owner: str | None = None, cancelled: bool = False, extra: dict[str, Any] | None = None,
    ) -> Ticket:
        def finish(db: sqlite3.Connection) -> Ticket:
            current = _get(db, ticket_id)
            if current is None:
                raise KeyError(ticket_id)
            if current.status != "pending" or current.lease_owner != lease_owner:
                return current
            seq = db.execute("SELECT COALESCE(MAX(finished_seq), 0) + 1 FROM tickets").fetchone()[0]
            terminal = current.terminal(status, time.time(), seq, result=result, error=error,
                                        cancelled=cancelled, extra=extra)
            db.execute(
                """UPDATE tickets SET status = ?, result = ?, error = ?, updated_at = ?,
                   finished_seq = ?, cancelled = ?, extra = ? WHERE id = ?""",
                (terminal.status, _encode(terminal.result) if status == "done" else None,
                 terminal.error, terminal.updated_at, seq, terminal.cancelled, _encode(terminal.extra), ticket_id),
            )
            state = "approved" if status == "done" else "cancelled" if cancelled else "failed"
            db.execute("UPDATE approvals SET state = ? WHERE ticket_id = ?", (state, ticket_id))
            if terminal.callback_url:
                db.execute(
                    "INSERT INTO outbox (ticket_id, webhook_id, ready_at) VALUES (?, ?, ?)",
                    (ticket_id, "msg_" + secrets.token_hex(16), terminal.updated_at),
                )
            return terminal

        return await self._run(finish, write=True)

    async def request_cancel(self, ticket_id: str) -> Ticket | None:
        def request(db: sqlite3.Connection) -> Ticket | None:
            db.execute(
                """UPDATE tickets SET cancel_requested = 1, updated_at = ?
                   WHERE id = ? AND status = 'pending' AND cancel_requested = 0""",
                (time.time(), ticket_id),
            )
            return _get(db, ticket_id)

        return await self._run(request, write=True)

    async def finished_head(self) -> str:
        return await self._run(
            lambda db: str(db.execute("SELECT COALESCE(MAX(finished_seq), 0) FROM tickets").fetchone()[0]),
        )

    async def finished_after(self, ticket_id: str, cursor: str, limit: int) -> list[Ticket]:
        after = event_cursor(cursor)
        # A given ticket can finish once, so a positive limit allows a single row.
        if limit <= 0:
            return []
        return await self._run(lambda db: [
            _ticket(row) for row in db.execute(
                "SELECT * FROM tickets WHERE id = ? AND finished_seq > ?", (ticket_id, after),
            )
        ])

    async def claim_deliveries(self, *, now: float, lease_s: float, limit: int) -> list[Delivery]:
        if limit <= 0:
            return []

        def claim(db: sqlite3.Connection) -> list[Delivery]:
            rows = db.execute(
                """SELECT ticket_id, webhook_id, attempt FROM outbox
                   WHERE outcome IS NULL AND ready_at <= ? AND (lease_until IS NULL OR lease_until <= ?)
                   ORDER BY ready_at, ticket_id LIMIT ?""",
                (now, now, limit),
            ).fetchall()
            claimed = []
            for row in rows:
                ticket = _get(db, row["ticket_id"])
                assert ticket is not None  # enforced by the outbox foreign key
                attempt = row["attempt"] + 1
                db.execute(
                    "UPDATE outbox SET attempt = ?, lease_until = ? WHERE ticket_id = ?",
                    (attempt, now + lease_s, ticket.id),
                )
                claimed.append(Delivery(ticket, row["webhook_id"], attempt))
            return claimed

        return await self._run(claim, write=True)

    async def settle_delivery(self, delivery: Delivery, *, delivered: bool, retry_at: float | None = None) -> bool:
        def settle(db: sqlite3.Connection) -> bool:
            outcome = ("delivered" if delivered else "exhausted") if retry_at is None else None
            cursor = db.execute(
                """UPDATE outbox SET lease_until = NULL, outcome = ?, ready_at = COALESCE(?, ready_at)
                   WHERE ticket_id = ? AND webhook_id = ? AND attempt = ?
                   AND lease_until IS NOT NULL AND outcome IS NULL""",
                (outcome, retry_at, delivery.ticket.id, delivery.webhook_id, delivery.attempt),
            )
            if cursor.rowcount != 1:
                return False
            if retry_at is None:
                db.execute("UPDATE tickets SET callback_url = NULL, callback_secret = NULL WHERE id = ?",
                           (delivery.ticket.id,))
            return True

        return await self._run(settle, write=True)

    async def claim(self, observed: Ticket, lease_owner: str, *, stale_before: float) -> bool:
        def claim(db: sqlite3.Connection) -> bool:
            current = _get(db, observed.id)
            if (current is None or current.style != "managed" or current.status != "pending"
                    or current.lease_owner != observed.lease_owner or current.heartbeat_at != observed.heartbeat_at):
                return False
            # Parkable labels takeover attempts '<process owner>.<attempt>'; a host may contain dots.
            prefix, sep, nonce = lease_owner.rpartition(":")
            local_owner = prefix + sep + nonce.split(".", 1)[0]
            if not lease_is_orphaned(current, stale_before=stale_before, local_owner=local_owner):
                return False
            db.execute("UPDATE tickets SET lease_owner = ?, heartbeat_at = ? WHERE id = ?",
                       (lease_owner, time.time(), current.id))
            return True

        return await self._run(claim, write=True)

    async def heartbeat(self, ticket_ids: list[str], lease_owner: str) -> None:
        if not ticket_ids:
            return

        def touch(db: sqlite3.Connection) -> None:
            now = time.time()
            db.executemany(
                """UPDATE tickets SET heartbeat_at = ?
                   WHERE id = ? AND style = 'managed' AND status = 'pending' AND lease_owner = ?""",
                [(now, ticket_id, lease_owner) for ticket_id in ticket_ids],
            )

        await self._run(touch, write=True)

    async def release(self, ticket_id: str, lease_owner: str) -> bool:
        def release(db: sqlite3.Connection) -> bool:
            cursor = db.execute(
                """UPDATE tickets SET lease_owner = NULL, heartbeat_at = NULL
                   WHERE id = ? AND style = 'managed' AND status = 'pending' AND lease_owner = ?""",
                (ticket_id, lease_owner),
            )
            return cursor.rowcount == 1

        return await self._run(release, write=True)

    async def find_orphaned(self, *, stale_before: float, local_owner: str | None = None) -> list[Ticket]:
        return await self._run(lambda db: [
            ticket for ticket in map(_ticket, db.execute(
                "SELECT * FROM tickets WHERE status = 'pending' AND style = 'managed' ORDER BY created_at, id",
            )) if lease_is_orphaned(ticket, stale_before=stale_before, local_owner=local_owner)
        ])
