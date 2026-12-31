"""Park store: SQLite (default) or Postgres (hosted).

The front uses IPC (or HTTP, hosted) instead of touching the database directly.
Status transitions are compare-and-swap: each wake attempt has one claimant.

Both backends run the same SQL. Statements are written with `?` placeholders;
the Postgres store rewrites them to `%s`. No statement contains a literal `?`.
"""

from __future__ import annotations

import hmac
import json
import secrets
import sqlite3
import threading
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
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
    finalized_at {REAL},
    expires_at {REAL},
    outcome TEXT,
    wake_attempt TEXT,
    wake_event TEXT,
    tenant TEXT NOT NULL DEFAULT 'local',
    user_id TEXT NOT NULL DEFAULT 'local',
    user_email TEXT,
    label TEXT,
    notify TEXT,
    platform TEXT,
    origin_machine TEXT,
    wake_link TEXT,
    upstream_scope TEXT,
    upstream_cwd TEXT,
    upstream_binding TEXT,
    wake_started_at {REAL},
    wake_destination TEXT,
    notify_destinations TEXT,
    strict_expiry INTEGER NOT NULL DEFAULT 0,
    resume_instruction TEXT
);
CREATE INDEX IF NOT EXISTS parked_status_idx ON parked(status, next_poll_at);
CREATE INDEX IF NOT EXISTS parked_webhook_idx ON parked(webhook_token);
CREATE INDEX IF NOT EXISTS parked_owner_idx ON parked(tenant, user_id, created_at);
CREATE INDEX IF NOT EXISTS parked_upstream_binding_idx ON parked(upstream_binding, status);
CREATE TABLE IF NOT EXISTS notify_log (
    id TEXT PRIMARY KEY,
    parked_id TEXT NOT NULL,
    at {REAL} NOT NULL,
    event TEXT NOT NULL,
    contact TEXT NOT NULL,
    method TEXT NOT NULL,
    ok INTEGER NOT NULL,
    detail TEXT,
    state TEXT,
    relay_job_id TEXT
);
CREATE INDEX IF NOT EXISTS notify_log_park_idx ON notify_log(parked_id, at);
CREATE INDEX IF NOT EXISTS notify_log_relay_idx ON notify_log(relay_job_id);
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
    report TEXT,
    report_park_updated INTEGER
);
CREATE INDEX IF NOT EXISTS relay_jobs_owner_idx ON relay_jobs(tenant, user_id, done_at);
CREATE INDEX IF NOT EXISTS relay_jobs_park_idx ON relay_jobs(parked_id);
CREATE INDEX IF NOT EXISTS relay_jobs_cursor_idx ON relay_jobs(tenant, user_id, created_at, id);
CREATE TABLE IF NOT EXISTS relays (
    tenant TEXT NOT NULL,
    user_id TEXT NOT NULL,
    machine TEXT NOT NULL,
    last_seen {REAL} NOT NULL,
    PRIMARY KEY (tenant, user_id, machine)
);
CREATE TABLE IF NOT EXISTS users (
    tenant TEXT NOT NULL,
    user_id TEXT NOT NULL,
    email TEXT,
    status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'suspended')),
    max_open_parks INTEGER CHECK (max_open_parks >= 0),
    max_park_hours INTEGER CHECK (max_park_hours > 0),
    max_wake_targets INTEGER CHECK (max_wake_targets >= -1),
    created_at {REAL} NOT NULL,
    PRIMARY KEY (tenant, user_id)
);
CREATE TABLE IF NOT EXISTS api_tokens (
    id TEXT PRIMARY KEY,
    tenant TEXT NOT NULL,
    user_id TEXT NOT NULL,
    token_hash TEXT NOT NULL UNIQUE,
    label TEXT,
    name TEXT,
    created_at {REAL} NOT NULL,
    last_used_at {REAL},
    revoked_at {REAL}
);
CREATE INDEX IF NOT EXISTS api_tokens_owner_idx ON api_tokens(tenant, user_id);
CREATE TABLE IF NOT EXISTS store_migrations (name TEXT PRIMARY KEY);
CREATE TABLE IF NOT EXISTS destination_binding_key (id INTEGER PRIMARY KEY, secret TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS targets (
    id TEXT PRIMARY KEY,
    tenant TEXT NOT NULL,
    user_id TEXT,
    kind TEXT NOT NULL CHECK (kind IN ('target', 'notify_route')),
    name TEXT NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('power_automate', 'chatgpt', 'webhook')),
    spec_json TEXT NOT NULL,
    secret_ciphertext TEXT,
    created_at {REAL} NOT NULL,
    revision TEXT,
    CHECK (kind != 'notify_route' OR type = 'webhook')
);
CREATE UNIQUE INDEX IF NOT EXISTS targets_scope_idx ON targets (tenant, COALESCE(user_id, ''), name);
CREATE INDEX IF NOT EXISTS parked_retention_idx ON parked (status, COALESCE(finalized_at, woken_at, created_at));
"""

COLUMNS = [
    "id", "created_at", "handoff", "wait_kind", "status", "origin_agent",
    "origin_session_id", "cwd", "upstream_server", "upstream_task_id",
    "check_tool", "check_args", "wake_at", "webhook_token", "poll_interval_s",
    "next_poll_at", "attempts", "last_error", "result", "waker", "woken_at",
    "expires_at", "outcome", "tenant", "user_id", "user_email", "label", "notify", "platform",
    "origin_machine", "wake_link", "webhook_secret", "wake_attempt", "finalized_at",
    "upstream_scope", "upstream_cwd", "upstream_binding", "wake_started_at",
    "wake_destination", "notify_destinations", "wake_event", "strict_expiry",
    "resume_instruction",
]

# Columns added after v0.1's schema; older stores get them with ALTER TABLE on open.
ADDED_COLUMNS: dict[str, str] = {
    "outcome": "TEXT",
    "wake_attempt": "TEXT",
    "wake_event": "TEXT",
    "tenant": "TEXT NOT NULL DEFAULT 'local'",
    "user_id": "TEXT NOT NULL DEFAULT 'local'",
    "user_email": "TEXT",
    "label": "TEXT",
    "notify": "TEXT",
    "platform": "TEXT",
    "origin_machine": "TEXT",
    "wake_link": "TEXT",
    "webhook_secret": "TEXT",
    "finalized_at": "{REAL}",
    "upstream_scope": "TEXT",
    "upstream_cwd": "TEXT",
    "upstream_binding": "TEXT",
    "wake_started_at": "{REAL}",
    "wake_destination": "TEXT",
    "notify_destinations": "TEXT",
    "strict_expiry": "INTEGER NOT NULL DEFAULT 0",
    "resume_instruction": "TEXT",
}

ADDED_USER_COLUMNS = {
    "max_park_hours": "INTEGER CHECK (max_park_hours > 0)",
    "max_wake_targets": "INTEGER CHECK (max_wake_targets >= -1)",
}

_ANY_ATTEMPT = object()
# Delivery of a result already obtained may finish later, but a relay must not
# pick up an input request for upstream work whose waiting deadline has passed.
_LIVE_RELAY_JOB = (
    "(kind != 'wake' OR NOT EXISTS (SELECT 1 FROM parked p WHERE p.id = relay_jobs.parked_id "
    "AND p.strict_expiry = 1 AND p.outcome = 'input_required' AND p.expires_at <= ?))"
)


def _jsonify(fields: dict[str, Any]) -> dict[str, Any]:
    out = dict(fields)
    if "check_args" in out:
        out["check_args"] = json.dumps(out["check_args"] or {})
    for k in ("result", "notify", "notify_destinations"):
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


def _queued_notification_detail(job_id: str) -> str:
    return f"queued for relay as {job_id}; delivery not confirmed"


def _relay_notification_result(ok: bool, timed_out: bool) -> tuple[str, str]:
    if ok:
        return "delivered", "relay confirmed notification delivery"
    return "failed", "relay notification timed out" if timed_out else "relay could not deliver notification"


@dataclass(frozen=True)
class RelaySettlement:
    job: dict[str, Any]
    updated_park: Parked | None  # only set on the first successful transition, for notification
    expired_input: bool = False


class Store:
    backend = "sqlite"
    REAL = "REAL"

    def __init__(self, path: str | Path = ":memory:"):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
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
        with self.transaction():
            if self.backend == "postgres":
                self._one("SELECT pg_advisory_xact_lock(hashtext(?))", ["taskparking-schema"])
            # Create/migrate tables first, then indexes that may use migrated columns.
            for s in statements:
                if s.startswith("CREATE TABLE"):
                    self._conn.execute(s)
            cols = self._existing_columns("parked")
            for name, decl in ADDED_COLUMNS.items():
                if name not in cols:  # stores created by an older version
                    self._conn.execute(f"ALTER TABLE parked ADD COLUMN {name} {decl.format(REAL=self.REAL)}")
            if "wake_started_at" not in cols:
                # Old in-flight rows did not record whether dispatch had started.
                self._execute("UPDATE parked SET wake_started_at = created_at WHERE status = ?", [models.WAKING])
            user_cols = self._existing_columns("users")
            for name, decl in ADDED_USER_COLUMNS.items():
                if name not in user_cols:
                    self._conn.execute(f"ALTER TABLE users ADD COLUMN {name} {decl}")
            if "report_park_updated" not in self._existing_columns("relay_jobs"):
                self._conn.execute("ALTER TABLE relay_jobs ADD COLUMN report_park_updated INTEGER")
            if "revision" not in self._existing_columns("targets"):
                self._conn.execute("ALTER TABLE targets ADD COLUMN revision TEXT")
            notify_cols = self._existing_columns("notify_log")
            if "state" not in notify_cols:
                self._conn.execute("ALTER TABLE notify_log ADD COLUMN state TEXT")
            if "relay_job_id" not in notify_cols:
                self._conn.execute("ALTER TABLE notify_log ADD COLUMN relay_job_id TEXT")
                self._migrate_relay_notifications()
            key = self._one("SELECT secret FROM destination_binding_key WHERE id = 1")
            if key is None:
                secret = secrets.token_hex(32)
                self._execute("INSERT INTO destination_binding_key (id, secret) VALUES (1, ?)", [secret])
            else:
                secret = key["secret"]
            self._destination_binding_key = bytes.fromhex(secret)
            for s in statements:
                if not s.startswith("CREATE TABLE"):
                    self._conn.execute(s)

    def _migrate_relay_notifications(self) -> None:
        for row in self._all(
            "SELECT n.id, j.id AS job_id, j.ok, j.done_at FROM notify_log n "
            "JOIN relay_jobs j ON j.parked_id = n.parked_id AND j.kind = 'notify' "
            "WHERE n.method = 'desktop' AND n.ok = 0 "
            "AND n.detail = ('queued for relay as ' || j.id || '; delivery not confirmed')"
        ):
            ok = bool(row["ok"])
            if row["done_at"] is None:
                state, detail = "queued", _queued_notification_detail(row["job_id"])
            else:
                # Legacy reports have no reliable timeout marker; both kinds of failure stay failed.
                state, detail = _relay_notification_result(ok, timed_out=False)
            self._execute("UPDATE notify_log SET relay_job_id = ?, state = ?, ok = ?, detail = ? WHERE id = ?",
                          [row["job_id"], state, int(ok), detail, row["id"]])

    def destination_fingerprint(self, *parts: Any) -> str:
        """Keyed so exported fingerprints are not usable to guess static configuration secrets."""
        message = json.dumps(parts, sort_keys=True, default=str).encode()
        return hmac.digest(self._destination_binding_key, message, "sha256").hex()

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

    @contextmanager
    def transaction(self):
        """One unit of work on either backend; hold the connection lock to commit."""
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE" if self.backend == "sqlite" else "BEGIN")
            try:
                yield
                self._conn.execute("COMMIT")
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise

    def lock_owner(self, tenant: str, user_id: str) -> None:
        """Serialize owner mutations on shared Postgres; SQLite already locks writes."""
        if self.backend == "postgres":
            self._one("SELECT pg_advisory_xact_lock(hashtext(?), hashtext(?))", [tenant, user_id])

    # -- hosted accounts and tokens ----------------------------------------

    def get_user(self, tenant: str, user_id: str) -> dict[str, Any] | None:
        row = self._one("SELECT * FROM users WHERE tenant = ? AND user_id = ?", [tenant, user_id])
        return _row(row) if row is not None else None

    def create_user(self, tenant: str, user_id: str, email: str | None, now: float,
                    max_open_parks: int | None = None, *, max_park_hours: int | None = None,
                    max_wake_targets: int | None = None) -> bool:
        return self._execute(
            "INSERT INTO users (tenant, user_id, email, max_open_parks, max_park_hours, max_wake_targets, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (tenant, user_id) DO NOTHING",
            [tenant, user_id, email, max_open_parks, max_park_hours, max_wake_targets, now],
        ).rowcount == 1

    def update_user(self, tenant: str, user_id: str, **fields: Any) -> dict[str, Any] | None:
        if not fields.keys() <= {"email", "status", "max_open_parks", "max_park_hours", "max_wake_targets"}:
            raise ValueError("unknown user fields")
        if fields:
            sets = ", ".join(f"{key} = ?" for key in fields)
            self._execute(f"UPDATE users SET {sets} WHERE tenant = ? AND user_id = ?",
                          [*fields.values(), tenant, user_id])
        return self.get_user(tenant, user_id)

    def add_api_token(self, token: dict[str, Any], *, legacy: bool = False) -> bool:
        sql = ("INSERT INTO api_tokens (id, tenant, user_id, token_hash, label, name, created_at) "
               "VALUES (?, ?, ?, ?, ?, ?, ?)")
        if legacy:
            sql += " ON CONFLICT DO NOTHING"
        return self._execute(sql, [token[k] for k in ("id", "tenant", "user_id", "token_hash", "label",
                                                      "name", "created_at")]).rowcount == 1

    def api_token_by_hash(self, token_hash: str) -> dict[str, Any] | None:
        row = self._one(
            "SELECT t.id, t.tenant, t.user_id, t.name, t.last_used_at, t.revoked_at, u.email, u.status "
            "FROM api_tokens t JOIN users u ON u.tenant = t.tenant AND u.user_id = t.user_id "
            "WHERE t.token_hash = ?", [token_hash],
        )
        return _row(row) if row is not None else None

    def touch_api_token(self, token_id: str, now: float) -> None:
        self._execute(
            "UPDATE api_tokens SET last_used_at = ? WHERE id = ? AND revoked_at IS NULL "
            "AND (last_used_at IS NULL OR last_used_at <= ?)", [now, token_id, now - 60],
        )

    def list_api_tokens(self, tenant: str | None = None, user_id: str | None = None) -> list[dict[str, Any]]:
        sql = ("SELECT t.id, t.tenant, t.user_id, t.name, t.label, t.created_at, t.last_used_at, "
               "t.revoked_at, u.email FROM api_tokens t JOIN users u "
               "ON u.tenant = t.tenant AND u.user_id = t.user_id")
        params = []
        if tenant is not None and user_id is not None:
            sql += " WHERE t.tenant = ? AND t.user_id = ?"
            params = [tenant, user_id]
        return [_row(row) for row in self._all(sql + " ORDER BY t.created_at, t.id", params)]

    def revoke_api_token(self, token_id: str, now: float) -> bool:
        return self._execute("UPDATE api_tokens SET revoked_at = COALESCE(revoked_at, ?) WHERE id = ?",
                             [now, token_id]).rowcount == 1

    def migration_done(self, name: str) -> bool:
        return self._one("SELECT name FROM store_migrations WHERE name = ?", [name]) is not None

    def claim_migration(self, name: str) -> bool:
        return self._execute("INSERT INTO store_migrations (name) VALUES (?) ON CONFLICT DO NOTHING",
                             [name]).rowcount == 1

    def list_targets(self, tenant: str, user_id: str | None, *, inherit: bool = False) -> list[dict[str, Any]]:
        owner = "user_id IS NULL" if user_id is None else "user_id = ?"
        if inherit:
            owner = f"({owner} OR user_id IS NULL)"
        args = [tenant] if user_id is None else [tenant, user_id]
        rows = self._all(f"SELECT * FROM targets WHERE tenant = ? AND {owner} "
                         "ORDER BY CASE WHEN user_id IS NULL THEN 0 ELSE 1 END, name", args)
        return [_row(row) for row in rows]

    def put_target(self, row: dict[str, Any]) -> None:
        self._execute(
            "INSERT INTO targets (id, tenant, user_id, kind, name, type, spec_json, secret_ciphertext, created_at, revision) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (tenant, COALESCE(user_id, ''), name) DO UPDATE SET "
            "kind = excluded.kind, type = excluded.type, spec_json = excluded.spec_json, "
            "secret_ciphertext = excluded.secret_ciphertext, revision = excluded.revision",
            [*(row[k] for k in ("id", "tenant", "user_id", "kind", "name", "type", "spec_json",
                               "secret_ciphertext", "created_at")), secrets.token_hex(16)],
        )

    def count_wake_targets(self, tenant: str, user_id: str) -> int:
        return self._one("SELECT COUNT(*) AS n FROM targets WHERE tenant = ? AND user_id = ? AND kind = 'target'",
                         [tenant, user_id])["n"]

    def delete_target(self, tenant: str, user_id: str, name: str) -> bool:
        return self._execute("DELETE FROM targets WHERE tenant = ? AND user_id = ? AND name = ?",
                             [tenant, user_id, name]).rowcount == 1

    def owner_parks(self, tenant: str, user_id: str) -> list[Parked]:
        return [Parked.from_row(_row(row)) for row in self._all(
            "SELECT * FROM parked WHERE tenant = ? AND user_id = ? ORDER BY created_at, id", [tenant, user_id])]

    def owner_counts(self, tenant: str, user_id: str) -> dict[str, int]:
        row = self._one("SELECT COUNT(*) AS n FROM parked WHERE tenant = ? AND user_id = ?", [tenant, user_id])
        return {"parks": row["n"], "open_parks": self.count_open(tenant, user_id)}

    def owner_notifications(self, tenant: str, user_id: str) -> list[dict[str, Any]]:
        return [{**_row(row), "ok": bool(row["ok"])} for row in self._all(
            "SELECT n.* FROM notify_log n JOIN parked p ON n.parked_id = p.id "
            "WHERE p.tenant = ? AND p.user_id = ? ORDER BY n.at, n.id", [tenant, user_id])]

    def owner_relay_data(self, tenant: str, user_id: str) -> dict[str, Any]:
        jobs = self._all("SELECT * FROM relay_jobs WHERE tenant = ? AND user_id = ? ORDER BY created_at, id",
                         [tenant, user_id])
        relays = self._all("SELECT * FROM relays WHERE tenant = ? AND user_id = ? ORDER BY machine", [tenant, user_id])
        return {"relay_jobs": [_job(row) for row in jobs], "relays": [_row(row) for row in relays]}

    def delete_account(self, tenant: str, user_id: str) -> list[Parked] | None:
        """Purge an account in one transaction; return snapshots for upstream cancellation."""
        with self.transaction():
            self.lock_owner(tenant, user_id)
            if self.get_user(tenant, user_id) is None:
                return None
            owner = [tenant, user_id]
            where = "tenant = ? AND user_id = ?"
            locked = " FOR UPDATE" if self.backend == "postgres" else ""
            parks = [Parked.from_row(_row(row)) for row in self._all(
                f"SELECT * FROM parked WHERE {where}{locked}", owner)]
            self._execute(f"DELETE FROM notify_log WHERE parked_id IN (SELECT id FROM parked WHERE {where})", owner)
            for table in ("relay_jobs", "relays", "parked", "targets", "api_tokens", "users"):
                self._execute(f"DELETE FROM {table} WHERE {where}", owner)
            return parks

    def admin_stats(self, now: float) -> dict[str, int]:
        statuses = sorted(models.ACTIVE | {models.WAKING})
        qs = ", ".join("?" for _ in statuses)
        return {
            "users": self._one("SELECT COUNT(*) AS n FROM users")["n"],
            "open_parks": self._one(f"SELECT COUNT(*) AS n FROM parked WHERE status IN ({qs})", statuses)["n"],
            "wakes_last_24h": self._one("SELECT COUNT(*) AS n FROM parked WHERE woken_at >= ?", [now - 86400])["n"],
        }

    def prune_finished(self, before: float) -> int:
        """Purge old final parks in bounded batches, including their delivery records."""
        count = 0
        locking = " FOR UPDATE" if self.backend == "postgres" else ""
        while True:
            with self.transaction():
                rows = self._all(
                    "SELECT id FROM parked WHERE status IN (?, ?, ?, ?, ?) "
                    "AND COALESCE(finalized_at, woken_at, created_at) < ? "
                    "ORDER BY COALESCE(finalized_at, woken_at, created_at), id LIMIT 500" + locking,
                    [models.DONE, models.FAILED, models.EXPIRED, models.CANCELLED, models.WAKE_UNCERTAIN, before],
                )
                if not rows:
                    return count
                ids = [row["id"] for row in rows]
                qs = ", ".join("?" for _ in ids)
                self._execute(f"DELETE FROM notify_log WHERE parked_id IN ({qs})", ids)
                self._execute(f"DELETE FROM relay_jobs WHERE parked_id IN ({qs})", ids)
                count += self._execute(f"DELETE FROM parked WHERE id IN ({qs})", ids).rowcount

    # -- writes -------------------------------------------------------------

    def check_live_token(self, tenant: str, user_id: str, token_id: str) -> None:
        from taskparking.identity import AccessDenied

        row = self._one("SELECT revoked_at FROM api_tokens WHERE tenant = ? AND user_id = ? AND id = ?",
                        [tenant, user_id, token_id])
        if row is None or row["revoked_at"] is not None:
            raise AccessDenied("API token is no longer active")
        user = self.get_user(tenant, user_id)
        if not user or user["status"] == "suspended":
            raise AccessDenied("user is suspended")

    def check_hosted_park_capacity(self, tenant: str, user_id: str, default_limit: int,
                                   token_id: str | None = None) -> dict[str, Any] | None:
        """Check eligibility without reserving a slot; insertion repeats this under the owner lock."""
        if token_id:
            self.check_live_token(tenant, user_id, token_id)
        user = self.get_user(tenant, user_id)
        if user and user["status"] == "suspended":
            from taskparking.identity import AccessDenied

            raise AccessDenied("user is suspended")
        limit = user["max_open_parks"] if user and user["max_open_parks"] is not None else default_limit
        if self.count_open(tenant, user_id) >= limit:
            raise ValueError(f"you have reached your limit of {limit} unfinished parks; "
                             "cancel some with cancel_parked")
        return user

    def insert_hosted(self, p: Parked, default_limit: int, token_id: str | None = None, *,
                      default_max_hours: int | None = None, expires_in_hours: float | None = None,
                      default_expiry_hours: float | None = None) -> None:
        with self.transaction():
            self.lock_owner(p.tenant, p.user_id)
            user = self.check_hosted_park_capacity(p.tenant, p.user_id, default_limit, token_id)
            max_hours = user["max_park_hours"] if user and user["max_park_hours"] is not None else default_max_hours
            if expires_in_hours is not None or default_expiry_hours is not None:
                p.set_expiry(expires_in_hours, default_expiry_hours, max_hours)
            elif max_hours is not None:
                # Direct store callers may provide an already prepared expiry.
                requested = (p.expires_at - p.created_at) / 3600 if p.expires_at is not None else None
                p.set_expiry(requested, None, max_hours)
            self.insert(p)

    def insert(self, p: Parked) -> None:
        """Insert; on an id collision, pick a new id (ids are short for the model's sake)."""
        cols = ", ".join(COLUMNS)
        qs = ", ".join("?" for _ in COLUMNS)
        for _ in range(5):
            row = p.to_row()
            if self._execute(f"INSERT INTO parked ({cols}) VALUES ({qs}) ON CONFLICT (id) DO NOTHING",
                             [row[c] for c in COLUMNS]).rowcount == 1:
                return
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

    def pin_upstream_binding(self, parked_id: str, scope: str, cwd: str | None, binding: str) -> bool:
        """A legacy row can adopt its recorded scope's current binding exactly once."""
        return self._execute(
            "UPDATE parked SET upstream_scope = ?, upstream_cwd = ?, upstream_binding = ? "
            "WHERE id = ? AND upstream_binding IS NULL AND upstream_scope IS NULL AND upstream_cwd IS NULL",
            [scope, cwd, binding, parked_id],
        ).rowcount == 1

    def transition(self, parked_id: str, from_status: str | Iterable[str], to_status: str, *,
                   expected_attempt: object = _ANY_ATTEMPT, before_expiry: float | None = None,
                   **fields: Any) -> bool:
        """Compare-and-swap status, optionally limited by wake attempt and deadline."""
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
        deadline_clause = ""
        if before_expiry is not None:
            deadline_clause = " AND (expires_at IS NULL OR expires_at > ?)"
            params.append(before_expiry)
        cur = self._execute(
            f"UPDATE parked SET status = ?{extra} WHERE id = ? AND status IN ({placeholders})"
            f"{attempt_clause}{deadline_clause}", params)
        return cur.rowcount == 1

    def delete(self, parked_id: str, *, only_status: str | None = None) -> None:
        if only_status is None:
            self._execute("DELETE FROM parked WHERE id = ?", [parked_id])
        else:
            self._execute("DELETE FROM parked WHERE id = ? AND status = ?", [parked_id, only_status])

    def shorten_task_expiry(self, parked_id: str, deadline: float, check_args: dict[str, Any]) -> bool:
        return self._execute("UPDATE parked SET expires_at = ?, check_args = ? WHERE id = ? AND status = ? "
                             "AND (expires_at IS NULL OR expires_at > ?)",
                             [deadline, json.dumps(check_args), parked_id, models.WAITING, deadline]).rowcount == 1

    def expire_deferred_input(self, p: Parked, now: float, result: dict[str, Any]) -> bool:
        """Retire an overdue upstream input wake and any queued delivery together."""
        with self.transaction():
            changed = self._expire_input(p, now, result)
            if changed:
                self._execute("UPDATE relay_jobs SET done_at = ?, ok = 0, report = ? "
                              "WHERE parked_id = ? AND kind = 'wake' AND done_at IS NULL",
                              [now, json.dumps({"error": "park expired before receiving input"}), p.id])
            return changed

    def _expire_input(self, p: Parked, now: float, result: dict[str, Any]) -> bool:
        return self.transition(p.id, p.status, models.EXPIRED, expected_attempt=p.wake_attempt,
                               outcome=models.EXPIRED, result=result, last_error=None, finalized_at=now)

    # -- reads --------------------------------------------------------------

    def get(self, parked_id: str) -> Parked | None:
        row = self._one("SELECT * FROM parked WHERE id = ?", [parked_id])
        return Parked.from_row(_row(row)) if row else None

    def get_by_webhook_token(self, token: str) -> Parked | None:
        row = self._one("SELECT * FROM parked WHERE webhook_token = ?", [token])
        return Parked.from_row(_row(row)) if row else None

    def due(self, now: float) -> list[Parked]:
        """Waiting parks whose next poll time has arrived, plus any active park past its expiry
        (including capped waits that are still delivering an input request or an answer)."""
        expirable = sorted(models.ACTIVE - {models.INITIALIZING})
        active = ", ".join("?" for _ in expirable)
        rows = self._all(
            "SELECT * FROM parked WHERE (status = ? AND next_poll_at <= ?) "
            f"OR (expires_at <= ? AND (status IN ({active}) OR "
            "(strict_expiry = 1 AND (status = ? OR (outcome = ? AND status IN (?, ?, ?)))))) "
            "ORDER BY next_poll_at",
            [models.WAITING, now, now, *expirable, models.ANSWERING, models.INPUT_REQUIRED,
             models.WAKING, models.WAKE_FAILED, models.WAKE_UNCERTAIN],
        )
        return [Parked.from_row(_row(r)) for r in rows]

    def stuck_waking(self) -> list[Parked]:
        rows = self._all("SELECT * FROM parked WHERE status = ?", [models.WAKING])
        return [Parked.from_row(_row(r)) for r in rows]

    def initializing_events(self) -> list[Parked]:
        rows = self._all("SELECT * FROM parked WHERE status = ? AND wait_kind = ?",
                         [models.INITIALIZING, models.WAIT_EVENT])
        return [Parked.from_row(_row(r)) for r in rows]

    def recover_answers(self, error: str) -> int:
        """Only on startup: an interrupted tasks/update must not be sent again."""
        return self._execute(
            "UPDATE parked SET status = ?, last_error = ? WHERE status = ?",
            [models.ANSWER_UNCERTAIN, error, models.ANSWERING],
        ).rowcount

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

    def count_by_status(self, status: str) -> int:
        row = self._one("SELECT COUNT(*) AS n FROM parked WHERE status = ?", [status])
        return int(dict(row)["n"])

    def count_open(self, tenant: str, user_id: str) -> int:
        """Parks of one owner that aren't finished (for the hosted per-user cap)."""
        open_statuses = sorted(models.ACTIVE | {models.WAKING, models.ANSWERING})
        qs = ", ".join("?" for _ in open_statuses)
        row = self._one(f"SELECT COUNT(*) AS n FROM parked WHERE tenant = ? AND user_id = ? AND status IN ({qs})",
                        [tenant, user_id, *open_statuses])
        return int(dict(row)["n"])

    def active_for_upstream(self, upstream_server: str) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM parked WHERE upstream_server = ? AND status IN (?, ?, ?, ?)",
            [upstream_server, models.WAITING, models.WAKING, models.INPUT_REQUIRED, models.ANSWERING],
        )
        return int(dict(row)["n"])

    def active_for_upstream_binding(self, binding: str) -> int:
        row = self._one(
            "SELECT COUNT(*) AS n FROM parked WHERE upstream_binding = ? AND status IN (?, ?, ?, ?, ?)",
            [binding, models.INITIALIZING, models.WAITING, models.WAKING, models.INPUT_REQUIRED, models.ANSWERING],
        )
        return int(dict(row)["n"])

    # -- notification log ------------------------------------------------------

    @contextmanager
    def _existing_park(self, parked_id: str | None):
        if parked_id is None:
            yield True
        else:
            with self.transaction():
                lock = " FOR UPDATE" if self.backend == "postgres" else ""
                yield self._one("SELECT id FROM parked WHERE id = ?" + lock, [parked_id]) is not None

    def log_notification(self, parked_id: str, at: float, event: str, contact: str, method: str,
                         ok: bool, detail: str | None = None, *, require_park: bool = False,
                         relay_job_id: str | None = None) -> None:
        with self._existing_park(parked_id if require_park else None) as exists:
            if exists:
                state = "queued" if relay_job_id else "delivered" if ok else "failed"
                self._execute(
                    "INSERT INTO notify_log (id, parked_id, at, event, contact, method, ok, detail, state, relay_job_id) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    [secrets.token_hex(8), parked_id, at, event, contact, method, int(bool(ok)), (detail or "")[:1000],
                     state, relay_job_id],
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
                          kind: str, payload: dict[str, Any], now: float, *, require_park: bool = False) -> str:
        job_id = "J-" + secrets.token_hex(8)
        with self._existing_park(parked_id if require_park else None) as exists:
            if not exists:
                raise KeyError("park was deleted before relay delivery")
            if require_park and kind == "wake" and payload.get("outcome") == models.INPUT_REQUIRED:
                park = self.get(parked_id)
                if park is not None and park.strict_expiry and (
                    park.status != models.WAKING or park.wake_attempt != payload.get("wake_attempt")
                    or (park.expires_at is not None and now >= park.expires_at)
                ):
                    raise ValueError("input wake is no longer active")
            self._execute(
                "INSERT INTO relay_jobs (id, tenant, user_id, machine, parked_id, kind, payload, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                [job_id, tenant, user_id, machine, parked_id, kind, json.dumps(payload, default=str), now],
            )
        return job_id

    def enqueue_relay_notification(self, p: Parked, machine: str | None, payload: dict[str, Any],
                                   event: str, contact: str, now: float) -> tuple[str, str]:
        """Make the relay job and its queued log entry visible together."""
        with self._existing_park(p.id) as exists:
            if not exists:
                raise KeyError("park was deleted before relay delivery")
            job_id = self.enqueue_relay_job(p.tenant, p.user_id, machine, p.id, "notify", payload, now)
            detail = _queued_notification_detail(job_id)
            self.log_notification(p.id, now, event, contact, "desktop", False, detail, relay_job_id=job_id)
        return job_id, detail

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
            f"AND {_LIVE_RELAY_JOB} ORDER BY created_at, id LIMIT ?",
            [tenant, user_id, machine, stale, now, limit],
        )
        claimed = []
        for r in rows:
            job = _row(r)
            cur = self._execute(
                "UPDATE relay_jobs SET claimed_by = ?, claimed_at = ? WHERE id = ? AND done_at IS NULL "
                f"AND (claimed_at IS NULL OR (kind = 'notify' AND claimed_at < ?)) AND {_LIVE_RELAY_JOB}",
                [machine, now, job["id"], stale, now],
            )
            if cur.rowcount == 1:
                job.update(claimed_by=machine, claimed_at=now)
                claimed.append(_job(job))
        return claimed

    def relay_jobs_since(self, tenant: str, user_id: str, machine: str, after: float,
                         limit: int = 10, *, after_id: str | None = None,
                         now: float | None = None) -> list[dict[str, Any]]:
        """Read only: a full cursor disambiguates jobs queued at the same time."""
        cursor = "created_at >= ?" if after_id is None else "(created_at, id) > (?, ?)"
        boundary = [after] if after_id is None else [after, after_id]
        check_deadline = f"AND {_LIVE_RELAY_JOB} " if now is not None else ""
        rows = self._all(
            "SELECT * FROM relay_jobs WHERE tenant = ? AND user_id = ? AND done_at IS NULL AND claimed_at IS NULL "
            f"AND (machine IS NULL OR machine = ?) AND {cursor} {check_deadline}ORDER BY created_at, id LIMIT ?",
            [tenant, user_id, machine, *boundary, *([now] if now is not None else []), limit],
        )
        return [_job(r) for r in rows]

    def finish_relay_job(self, job_id: str, tenant: str, user_id: str, ok: bool, report: Any,
                         now: float) -> dict[str, Any] | None:
        settled = self.report_relay_job(job_id, tenant, user_id, ok, report, now)
        return settled.job if settled is not None else None

    def report_relay_job(self, job_id: str, tenant: str, user_id: str, ok: bool, report: Any,
                         now: float) -> RelaySettlement | None:
        """Close a job and settle its wake or notification in one transaction; accept exact report replays."""
        if type(ok) is not bool:
            raise ValueError("relay report needs a boolean ok field")
        return self._settle_relay_job(job_id, now, owner=(tenant, user_id), ok=ok, report=report)

    def open_relay_job(self, parked_id: str, kind: str = "wake", *,
                       wake_attempt: object = _ANY_ATTEMPT) -> dict[str, Any] | None:
        rows = self._all(
            "SELECT * FROM relay_jobs WHERE parked_id = ? AND kind = ? AND done_at IS NULL ORDER BY created_at DESC",
            [parked_id, kind],
        )
        for row in rows:
            job = _job(row)
            if wake_attempt is _ANY_ATTEMPT or job["payload"].get("wake_attempt") == wake_attempt:
                return job
        return None

    def overdue_relay_jobs(self, created_before: float) -> list[dict[str, Any]]:
        rows = self._all("SELECT * FROM relay_jobs WHERE done_at IS NULL AND created_at < ?", [created_before])
        return [_job(r) for r in rows]

    def expire_relay_job(self, job_id: str, now: float, reason: str) -> bool:
        return self._settle_relay_job(job_id, now, report={"error": reason}) is not None

    def timeout_relay_job(self, job_id: str, now: float, timeout_s: float) -> RelaySettlement | None:
        return self._settle_relay_job(job_id, now, timeout_s=timeout_s)

    def _settle_relay_job(self, job_id: str, now: float, *, owner: tuple[str, str] | None = None,
                          ok: bool = False, report: Any = None, timeout_s: float | None = None
                          ) -> RelaySettlement | None:
        locking = " FOR UPDATE" if self.backend == "postgres" else ""
        sql, params = "SELECT * FROM relay_jobs WHERE id = ?", [job_id]
        if owner is not None:
            sql += " AND tenant = ? AND user_id = ?"
            params.extend(owner)
        with self.transaction():
            seed = self._one(sql, params)
            if seed is None:
                return None
            p = None
            if seed["parked_id"]:
                # Account and retention cleanup lock parks before touching jobs.
                row = self._one("SELECT * FROM parked WHERE id = ? AND tenant = ? AND user_id = ?" + locking,
                                [seed["parked_id"], seed["tenant"], seed["user_id"]])
                if row is not None and seed["kind"] == "wake":
                    p = Parked.from_row(_row(row))
            row = self._one(sql + locking, params)
            if row is None:
                return None
            job = _job(row)
            if timeout_s is not None:
                claimed = job["claimed_at"] is not None
                action = "wake" if job["kind"] == "wake" else "notification"
                reason = f"relay did not finish the {action}" if claimed else "no relay picked up the job"
                report = {"error": f"{reason} within {timeout_s / 3600:g} h "
                                   f"(is `taskparking relay` running on {job['machine']}?)"}
                if claimed and job["kind"] == "wake":
                    report["error"] += "; the relay claimed this wake and may already have run it"
            encoded = json.dumps(report, sort_keys=True, default=str)
            if job["done_at"] is not None:
                if (owner is not None and job["report_park_updated"] is not None
                        and row["report"] == encoded and job["ok"] == int(ok)):
                    return RelaySettlement(job, None)
                return None

            updated_park = None
            expired_input = False
            if p is not None and p.status == models.WAKING and p.wake_attempt == job["payload"].get("wake_attempt"):
                fields: dict[str, Any] = {}
                if ok:
                    final = p.outcome or models.DONE
                    fields["woken_at"] = now
                    if final in {models.DONE, models.FAILED, models.EXPIRED, models.CANCELLED}:
                        fields["finalized_at"] = now
                else:
                    final = models.WAKE_FAILED
                    err = report.get("error") if isinstance(report, dict) else report
                    fields["last_error"] = (f"relay could not resume the agent: {err}" if owner is not None
                                            else str(err))[:1000]
                expired_input = bool(p.strict_expiry and p.needs_input and p.expires_at is not None
                                     and now >= p.expires_at)
                if expired_input:
                    changed = self._expire_input(p, now, p.expiry_result(now))
                else:
                    changed = self.transition(p.id, models.WAKING, final, expected_attempt=p.wake_attempt, **fields)
                if changed:
                    updated_park = self.get(p.id)
            applied = int(updated_park is not None) if owner is not None else None
            self._execute("UPDATE relay_jobs SET done_at = ?, ok = ?, report = ?, report_park_updated = ? WHERE id = ?",
                          [now, int(ok), encoded, applied, job_id])
            if job["kind"] == "notify":
                state, detail = _relay_notification_result(ok, timed_out=timeout_s is not None)
                self._execute("UPDATE notify_log SET state = ?, ok = ?, detail = ? "
                              "WHERE relay_job_id = ? AND parked_id = ? AND state = 'queued'",
                              [state, int(ok), detail, job_id, job["parked_id"]])
            job.update(done_at=now, ok=int(ok), report=report, report_park_updated=applied)
            return RelaySettlement(job, updated_park, expired_input)

    def touch_relay(self, tenant: str, user_id: str, machine: str, now: float, *, token_id: str | None = None) -> None:
        with self.transaction() if token_id else nullcontext():
            if token_id:
                self.lock_owner(tenant, user_id)
                self.check_live_token(tenant, user_id, token_id)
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
    """Same API on Postgres (psycopg 3). Install with `pip install 'taskparking[postgres]'`."""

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
