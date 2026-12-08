"""Park store: SQLite (default) or Postgres (hosted, several instances).

Single-writer per process. The front never touches the DB directly; it goes
through IPC (or HTTP, hosted). Status transitions are compare-and-swap so a
park is never woken twice even if two watcher ticks (or two hosted
instances sharing one Postgres) overlap.

Both backends run the same SQL. Statements are written with `?` placeholders;
the Postgres store rewrites them to `%s`. No statement contains a literal `?`.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable

from taskparking import models
from taskparking.models import Parked

# {REAL} is REAL in SQLite and DOUBLE PRECISION in Postgres (Postgres REAL is 4-byte and
# would round epoch timestamps to ~100 s).
SCHEMA = """
CREATE TABLE IF NOT EXISTS parked (
    id TEXT PRIMARY KEY,
    created_at {REAL} NOT NULL,
    handoff TEXT NOT NULL,
    wait_kind TEXT NOT NULL,
    status TEXT NOT NULL,
    origin_agent TEXT,
    origin_session_id TEXT,
    cwd TEXT,
    upstream_server TEXT,
    upstream_task_id TEXT,
    check_tool TEXT,
    check_args TEXT NOT NULL DEFAULT '{{}}',
    wake_at {REAL},
    webhook_token TEXT,
    webhook_secret TEXT,
    poll_interval_s {REAL} NOT NULL DEFAULT 5.0,
    next_poll_at {REAL} NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    result TEXT,
    waker TEXT NOT NULL DEFAULT 'notify',
    woken_at {REAL},
    expires_at {REAL},
    outcome TEXT,
    wake_attempt TEXT,
    tenant TEXT NOT NULL DEFAULT 'local',
    user_id TEXT NOT NULL DEFAULT 'local',
    user_email TEXT,
    label TEXT,
    notify TEXT,
    platform TEXT,
    origin_machine TEXT,
    wake_link TEXT
);
CREATE INDEX IF NOT EXISTS parked_status_idx ON parked(status, next_poll_at);
CREATE INDEX IF NOT EXISTS parked_webhook_idx ON parked(webhook_token);
CREATE INDEX IF NOT EXISTS parked_owner_idx ON parked(tenant, user_id, created_at);
CREATE TABLE IF NOT EXISTS notify_log (
    id TEXT PRIMARY KEY,
    parked_id TEXT NOT NULL,
    at {REAL} NOT NULL,
    event TEXT NOT NULL,
    contact TEXT NOT NULL,
    method TEXT NOT NULL,
    ok INTEGER NOT NULL,
    detail TEXT
);
CREATE INDEX IF NOT EXISTS notify_log_park_idx ON notify_log(parked_id, at);
CREATE TABLE IF NOT EXISTS relay_jobs (
    id TEXT PRIMARY KEY,
    tenant TEXT NOT NULL,
    user_id TEXT NOT NULL,
    machine TEXT,
    parked_id TEXT,
    kind TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at {REAL} NOT NULL,
    claimed_by TEXT,
    claimed_at {REAL},
    done_at {REAL},
    ok INTEGER,
    report TEXT
);
CREATE INDEX IF NOT EXISTS relay_jobs_owner_idx ON relay_jobs(tenant, user_id, done_at);
CREATE INDEX IF NOT EXISTS relay_jobs_park_idx ON relay_jobs(parked_id);
CREATE TABLE IF NOT EXISTS relays (
    tenant TEXT NOT NULL,
    user_id TEXT NOT NULL,
    machine TEXT NOT NULL,
    last_seen {REAL} NOT NULL,
    PRIMARY KEY (tenant, user_id, machine)
);
"""

COLUMNS = [
    "id", "created_at", "handoff", "wait_kind", "status", "origin_agent",
    "origin_session_id", "cwd", "upstream_server", "upstream_task_id",
    "check_tool", "check_args", "wake_at", "webhook_token", "poll_interval_s",
    "next_poll_at", "attempts", "last_error", "result", "waker", "woken_at",
    "expires_at", "outcome", "tenant", "user_id", "user_email", "label", "notify", "platform",
    "origin_machine", "wake_link", "webhook_secret", "wake_attempt",
]

# Columns added after v0.1's schema; older stores get them with ALTER TABLE on open.
ADDED_COLUMNS: dict[str, str] = {
    "outcome": "TEXT",
    "wake_attempt": "TEXT",
    "tenant": "TEXT NOT NULL DEFAULT 'local'",
    "user_id": "TEXT NOT NULL DEFAULT 'local'",
    "user_email": "TEXT",
    "label": "TEXT",
    "notify": "TEXT",
    "platform": "TEXT",
    "origin_machine": "TEXT",
    "wake_link": "TEXT",
    "webhook_secret": "TEXT",
}

JSON_COLUMNS = ("check_args", "result", "notify")
_ANY_ATTEMPT = object()


def _jsonify(fields: dict[str, Any]) -> dict[str, Any]:
    out = dict(fields)
    if "check_args" in out:
        out["check_args"] = json.dumps(out["check_args"] or {})
    for k in ("result", "notify"):
        if k in out:
            out[k] = json.dumps(out[k]) if out[k] is not None else None
    return out


def _row(r: Any) -> dict[str, Any]:
    return dict(r)


def _job(r: Any) -> dict[str, Any]:
    d = dict(r)
    d["payload"] = json.loads(d.get("payload") or "{}")
    if d.get("report"):
        try:
            d["report"] = json.loads(d["report"])
        except (TypeError, ValueError):
            pass
    return d


class Store:
    backend = "sqlite"
    REAL = "REAL"

    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._integrity_errors: tuple[type[BaseException], ...] = (sqlite3.IntegrityError,)
        self._conn = self._connect()
        self._init_schema()

    # -- backend hooks (overridden by PostgresStore) ---------------------------

    def _connect(self) -> Any:
        conn = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        return conn

    def _sql(self, sql: str) -> str:
        return sql

    def _existing_columns(self, table: str) -> set[str]:
        return {r[1] for r in self._conn.execute(f"PRAGMA table_info({table})")}

    def _init_schema(self) -> None:
        ddl = SCHEMA.format(REAL=self.REAL)
        statements = [s.strip() for s in ddl.split(";") if s.strip()]
        with self._lock:
            # Create/migrate the parked table first, then indexes that may use migrated columns.
            for s in statements:
                if s.startswith("CREATE TABLE"):
                    self._conn.execute(s)
            cols = self._existing_columns("parked")
            for name, decl in ADDED_COLUMNS.items():
                if name not in cols:  # stores created by an older version
                    self._conn.execute(f"ALTER TABLE parked ADD COLUMN {name} {decl}")
            for s in statements:
                if not s.startswith("CREATE TABLE"):
                    self._conn.execute(s)

    def _execute(self, sql: str, params: Iterable[Any] = ()) -> Any:
        with self._lock:
            return self._conn.execute(self._sql(sql), list(params))

    def _one(self, sql: str, params: Iterable[Any] = ()) -> Any:
        with self._lock:
            return self._conn.execute(self._sql(sql), list(params)).fetchone()

    def _all(self, sql: str, params: Iterable[Any] = ()) -> list[Any]:
        with self._lock:
            return self._conn.execute(self._sql(sql), list(params)).fetchall()

    def close(self) -> None:
        self._conn.close()

    # -- writes -------------------------------------------------------------

    def insert(self, p: Parked) -> None:
        """Insert; on an id collision, pick a new id (ids are short for the model's sake)."""
        cols = ", ".join(COLUMNS)
        qs = ", ".join("?" for _ in COLUMNS)
        for _ in range(5):
            row = p.to_row()
            try:
                self._execute(f"INSERT INTO parked ({cols}) VALUES ({qs})", [row[c] for c in COLUMNS])
                return
            except self._integrity_errors:
                p.id = models.new_id()
        raise RuntimeError("could not allocate a unique park id")

    def update(self, p: Parked) -> None:
        row = p.to_row()
        sets = ", ".join(f"{c} = ?" for c in COLUMNS if c != "id")
        self._execute(f"UPDATE parked SET {sets} WHERE id = ?", [row[c] for c in COLUMNS if c != "id"] + [p.id])

    def set_fields(self, parked_id: str, **fields: Any) -> None:
        if not fields:
            return
        bad = set(fields) - set(COLUMNS)
        if bad:
            raise ValueError(f"unknown park columns {sorted(bad)}")
        fields = _jsonify(fields)
        sets = ", ".join(f"{k} = ?" for k in fields)
        self._execute(f"UPDATE parked SET {sets} WHERE id = ?", [*fields.values(), parked_id])

    def transition(self, parked_id: str, from_status: str | Iterable[str], to_status: str, *,
                   expected_attempt: object = _ANY_ATTEMPT, **fields: Any) -> bool:
        """Compare-and-swap status, optionally limited to a particular wake attempt."""
        froms = [from_status] if isinstance(from_status, str) else list(from_status)
        placeholders = ", ".join("?" for _ in froms)
        extra = ""
        params: list[Any] = [to_status]
        if fields:
            bad = set(fields) - set(COLUMNS)
            if bad:
                raise ValueError(f"unknown park columns {sorted(bad)}")
            fields = _jsonify(fields)
            extra = ", " + ", ".join(f"{k} = ?" for k in fields)
            params += list(fields.values())
        params += [parked_id, *froms]
        attempt_clause = ""
        if expected_attempt is None:
            attempt_clause = " AND wake_attempt IS NULL"
        elif expected_attempt is not _ANY_ATTEMPT:
            attempt_clause = " AND wake_attempt = ?"
            params.append(expected_attempt)
        cur = self._execute(
            f"UPDATE parked SET status = ?{extra} WHERE id = ? AND status IN ({placeholders}){attempt_clause}", params)
        return cur.rowcount == 1

    def delete(self, parked_id: str) -> None:
        self._execute("DELETE FROM parked WHERE id = ?", [parked_id])

    # -- reads --------------------------------------------------------------

    def get(self, parked_id: str) -> Parked | None:
        row = self._one("SELECT * FROM parked WHERE id = ?", [parked_id])
        return Parked.from_row(_row(row)) if row else None

    def get_by_webhook_token(self, token: str) -> Parked | None:
        row = self._one("SELECT * FROM parked WHERE webhook_token = ?", [token])
        return Parked.from_row(_row(row)) if row else None

    def due(self, now: float) -> list[Parked]:
        """Waiting parks whose next poll time has arrived, plus any active park past its expiry
        (so blocked_auth / input_required / hourly webhook parks still expire on time)."""
        active = ", ".join("?" for _ in models.ACTIVE)
        rows = self._all(
            "SELECT * FROM parked WHERE (status = ? AND next_poll_at <= ?) "
            f"OR (status IN ({active}) AND expires_at IS NOT NULL AND expires_at <= ?) "
            "ORDER BY next_poll_at",
            [models.WAITING, now, *sorted(models.ACTIVE), now],
        )
        return [Parked.from_row(_row(r)) for r in rows]

    def stuck_waking(self) -> list[Parked]:
        rows = self._all("SELECT * FROM parked WHERE status = ?", [models.WAKING])
        return [Parked.from_row(_row(r)) for r in rows]

    def list(self, status: str | None = None, upstream_server: str | None = None, limit: int = 100,
             tenant: str | None = None, user_id: str | None = None) -> list[Parked]:
        q = "SELECT * FROM parked"
        conds, params = [], []
        if status:
            conds.append("status = ?")
            params.append(status)
        if upstream_server:
            conds.append("upstream_server = ?")
            params.append(upstream_server)
        if tenant is not None:
            conds.append("tenant = ?")
            params.append(tenant)
        if user_id is not None:
            conds.append("user_id = ?")
            params.append(user_id)
        if conds:
            q += " WHERE " + " AND ".join(conds)
        q += " ORDER BY created_at DESC LIMIT ?"
        params.append(limit)
        return [Parked.from_row(_row(r)) for r in self._all(q, params)]

    def count_open(self, tenant: str, user_id: str) -> int:
        """Parks of one owner that aren't finished (for the hosted per-user cap)."""
        open_statuses = sorted(models.ACTIVE | {models.WAKING})
        qs = ", ".join("?" for _ in open_statuses)
        row = self._one(f"SELECT COUNT(*) AS n FROM parked WHERE tenant = ? AND user_id = ? AND status IN ({qs})",
                        [tenant, user_id, *open_statuses])
        return int(dict(row)["n"])

    def active_for_upstream(self, upstream_server: str) -> int:
        row = self._one(
            # waiting, waking AND input_required: an input_required park's task handle lives on
            # this connection, so the idle reaper must not close it
            "SELECT COUNT(*) AS n FROM parked WHERE upstream_server = ? AND status IN (?, ?, ?)",
            [upstream_server, models.WAITING, models.WAKING, models.INPUT_REQUIRED],
        )
        return int(dict(row)["n"])

    # -- notification log ------------------------------------------------------

    def log_notification(self, parked_id: str, at: float, event: str, contact: str, method: str,
                         ok: bool, detail: str | None = None) -> None:
        self._execute(
            "INSERT INTO notify_log (id, parked_id, at, event, contact, method, ok, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [secrets.token_hex(8), parked_id, at, event, contact, method, int(bool(ok)), (detail or "")[:1000]],
        )

    def notifications(self, parked_id: str) -> list[dict[str, Any]]:
        rows = self._all("SELECT * FROM notify_log WHERE parked_id = ? ORDER BY at", [parked_id])
        out = []
        for r in rows:
            d = _row(r)
            d["ok"] = bool(d["ok"])
            out.append(d)
        return out

    # -- relay jobs (hosted -> a user's laptop) ----------------------------------

    def enqueue_relay_job(self, tenant: str, user_id: str, machine: str | None, parked_id: str | None,
                          kind: str, payload: dict[str, Any], now: float) -> str:
        job_id = "J-" + secrets.token_hex(8)
        self._execute(
            "INSERT INTO relay_jobs (id, tenant, user_id, machine, parked_id, kind, payload, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            [job_id, tenant, user_id, machine, parked_id, kind, json.dumps(payload, default=str), now],
        )
        return job_id

    def claim_relay_jobs(self, tenant: str, user_id: str, machine: str, now: float, lease_s: float,
                         limit: int = 10) -> list[dict[str, Any]]:
        """Jobs for this user that this machine may run (its own, or machine-less ones), not done.
        Each claim is compare-and-swap. A `notify` job whose claimer went quiet for lease_s can be
        claimed again; a `wake` job never is (a relay that crashed after starting the agent must not
        cause a second resume), so an unreported wake times out to wake_failed instead."""
        stale = now - lease_s
        rows = self._all(
            "SELECT * FROM relay_jobs WHERE tenant = ? AND user_id = ? AND done_at IS NULL "
            "AND (machine IS NULL OR machine = ?) AND (claimed_at IS NULL OR (kind = 'notify' AND claimed_at < ?)) "
            "ORDER BY created_at LIMIT ?",
            [tenant, user_id, machine, stale, limit],
        )
        claimed = []
        for r in rows:
            job = _row(r)
            cur = self._execute(
                "UPDATE relay_jobs SET claimed_by = ?, claimed_at = ? WHERE id = ? AND done_at IS NULL "
                "AND (claimed_at IS NULL OR (kind = 'notify' AND claimed_at < ?))",
                [machine, now, job["id"], stale],
            )
            if cur.rowcount == 1:
                job.update(claimed_by=machine, claimed_at=now)
                claimed.append(_job(job))
        return claimed

    def relay_jobs_since(self, tenant: str, user_id: str, machine: str, after: float,
                         limit: int = 10) -> list[dict[str, Any]]:
        """Open, unclaimed jobs this machine may run that were queued after `after` (the relay's
        event cursor). Read-only: claiming stays with claim_relay_jobs."""
        rows = self._all(
            "SELECT * FROM relay_jobs WHERE tenant = ? AND user_id = ? AND done_at IS NULL AND claimed_at IS NULL "
            "AND (machine IS NULL OR machine = ?) AND created_at > ? ORDER BY created_at LIMIT ?",
            [tenant, user_id, machine, after, limit],
        )
        return [_job(r) for r in rows]

    def finish_relay_job(self, job_id: str, tenant: str, user_id: str, ok: bool, report: Any,
                         now: float) -> dict[str, Any] | None:
        """Close a job. Scoped to its owner; returns the job, or None if not found / already closed."""
        cur = self._execute(
            "UPDATE relay_jobs SET done_at = ?, ok = ?, report = ? WHERE id = ? AND tenant = ? AND user_id = ? "
            "AND done_at IS NULL",
            [now, int(bool(ok)), json.dumps(report, default=str), job_id, tenant, user_id],
        )
        if cur.rowcount != 1:
            return None
        row = self._one("SELECT * FROM relay_jobs WHERE id = ?", [job_id])
        return _job(row) if row else None

    def open_relay_job(self, parked_id: str, kind: str = "wake") -> dict[str, Any] | None:
        row = self._one(
            "SELECT * FROM relay_jobs WHERE parked_id = ? AND kind = ? AND done_at IS NULL ORDER BY created_at DESC",
            [parked_id, kind],
        )
        return _job(row) if row else None

    def overdue_relay_jobs(self, created_before: float) -> list[dict[str, Any]]:
        rows = self._all("SELECT * FROM relay_jobs WHERE done_at IS NULL AND created_at < ?", [created_before])
        return [_job(r) for r in rows]

    def expire_relay_job(self, job_id: str, now: float, reason: str) -> bool:
        cur = self._execute(
            "UPDATE relay_jobs SET done_at = ?, ok = 0, report = ? WHERE id = ? AND done_at IS NULL",
            [now, json.dumps({"error": reason}), job_id],
        )
        return cur.rowcount == 1

    def touch_relay(self, tenant: str, user_id: str, machine: str, now: float) -> None:
        self._execute(
            "INSERT INTO relays (tenant, user_id, machine, last_seen) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (tenant, user_id, machine) DO UPDATE SET last_seen = excluded.last_seen",
            [tenant, user_id, machine, now],
        )

    def relays(self, tenant: str, user_id: str, seen_since: float) -> list[str]:
        rows = self._all(
            "SELECT machine FROM relays WHERE tenant = ? AND user_id = ? AND last_seen >= ? ORDER BY machine",
            [tenant, user_id, seen_since],
        )
        return [dict(r)["machine"] for r in rows]


class PostgresStore(Store):
    """Same API on Postgres (psycopg 3). For hosted deployments with several instances or
    managed backups. Install with `pip install 'taskparking[postgres]'`."""

    backend = "postgres"
    REAL = "DOUBLE PRECISION"

    def __init__(self, dsn: str):
        self.dsn = dsn
        self.path = "postgres"
        self._lock = threading.RLock()
        try:
            import psycopg  # type: ignore
        except ImportError as e:  # pragma: no cover — depends on the install
            raise RuntimeError("Postgres store needs psycopg: pip install 'taskparking[postgres]'") from e
        self._psycopg = psycopg
        self._integrity_errors = (psycopg.IntegrityError,)
        self._conn = self._connect()
        self._init_schema()

    def _connect(self) -> Any:
        from psycopg.rows import dict_row  # type: ignore

        return self._psycopg.connect(self.dsn, autocommit=True, row_factory=dict_row)

    def _sql(self, sql: str) -> str:
        return sql.replace("?", "%s")

    def _existing_columns(self, table: str) -> set[str]:
        rows = self._conn.execute(
            "SELECT column_name FROM information_schema.columns WHERE table_name = %s AND table_schema = current_schema()",
            [table],
        ).fetchall()
        return {r["column_name"] for r in rows}


def make_store(cfg: Any) -> Store:
    """Pick the backend from [store] in config. Default: SQLite at ~/.taskparking/parked.sqlite."""
    sc = getattr(cfg, "store", None)
    if sc is not None and sc.backend == "postgres":
        from taskparking.config import require_secret

        dsn = require_secret(sc.dsn, "[store].dsn")
        if not dsn:
            raise RuntimeError("[store] backend = \"postgres\" needs dsn (e.g. \"${TASKPARKING_PG_DSN}\")")
        return PostgresStore(dsn)
    if sc is not None and sc.backend not in ("sqlite", "postgres"):
        raise RuntimeError(f"[store].backend must be sqlite or postgres, not {sc.backend!r}")
    return Store(cfg.store_path)
