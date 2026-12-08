"""Store: v0.1 databases migrate in place; the same tests run on Postgres when
TASKPARKING_TEST_PG_DSN is set (e.g. postgresql://postgres:pw@localhost:5432/postgres)."""

from __future__ import annotations

import os
import sqlite3

import pytest

from taskparking import models
from taskparking.models import Parked
from taskparking.store import PostgresStore, Store

V01_SCHEMA = """
CREATE TABLE parked (
    id TEXT PRIMARY KEY, created_at REAL NOT NULL, handoff TEXT NOT NULL, wait_kind TEXT NOT NULL,
    status TEXT NOT NULL, origin_agent TEXT, origin_session_id TEXT, cwd TEXT, upstream_server TEXT,
    upstream_task_id TEXT, check_tool TEXT, check_args TEXT NOT NULL DEFAULT '{}', wake_at REAL,
    webhook_token TEXT, poll_interval_s REAL NOT NULL DEFAULT 5.0, next_poll_at REAL NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, result TEXT, waker TEXT NOT NULL DEFAULT 'notify',
    woken_at REAL, expires_at REAL
);
"""


def test_v01_store_migrates_in_place(tmp_path):
    path = tmp_path / "parked.sqlite"
    con = sqlite3.connect(path)
    con.executescript(V01_SCHEMA)
    con.execute("INSERT INTO parked (id, created_at, handoff, wait_kind, status, result) VALUES "
                "('P-00000001', 1.0, 'h', 'timer', 'done', '{\"a\": 1}')")
    con.commit()
    con.close()
    s = Store(path)
    p = s.get("P-00000001")
    assert (p.tenant, p.user_id, p.label, p.notify, p.outcome, p.result) == ("local", "local", None, None, None, {"a": 1})
    Store(path).close()  # idempotent on a migrated store




@pytest.fixture(params=["sqlite", "postgres"])
def store(request, tmp_path):
    if request.param == "sqlite":
        s = Store(tmp_path / "s.sqlite")
    else:
        dsn = os.environ.get("TASKPARKING_TEST_PG_DSN")
        if not dsn:
            pytest.skip("set TASKPARKING_TEST_PG_DSN to run the Postgres store tests")
        s = PostgresStore(dsn)
        for t in ("parked", "notify_log", "relay_jobs", "relays"):
            s._execute(f"DELETE FROM {t}")
    yield s
    s.close()


def test_store_round_trip_and_cas(store):
    p = Parked(id="P-0000000a", created_at=1_700_000_000.123, handoff="h", wait_kind="webhook",
               webhook_token="tok", tenant="acme", user_id="alice", notify=["me", "team"], label="L",
               check_args={"ticket_id": "T-1"})
    store.insert(p)
    q = store.get(p.id)
    assert q.created_at == pytest.approx(1_700_000_000.123, abs=1e-6)  # DOUBLE PRECISION, not 4-byte REAL
    assert (q.notify, q.label, q.check_args, q.tenant) == (["me", "team"], "L", {"ticket_id": "T-1"}, "acme")
    assert store.get_by_webhook_token("tok").id == p.id
    assert store.transition(p.id, models.WAITING, models.WAKING, result={"r": 1}, outcome="done")
    assert not store.transition(p.id, models.WAITING, models.WAKING)  # CAS: second claim loses
    store.set_fields(p.id, notify=None, wake_link="https://x")
    q = store.get(p.id)
    assert (q.status, q.result, q.notify, q.wake_link) == (models.WAKING, {"r": 1}, None, "https://x")
    with pytest.raises(ValueError):
        store.set_fields(p.id, **{"status = 'done'; --": 1})
    # id collision -> new id
    dup = Parked(id=p.id, created_at=2, handoff="h", wait_kind="timer")
    store.insert(dup)
    assert dup.id != p.id
    assert [x.id for x in store.list(tenant="acme", user_id="alice")] == [p.id]
    assert store.active_for_upstream("nothing") == 0


def test_store_notifications_and_relay_jobs(store):
    store.log_notification("P-1", 1.0, "done", "me", "desktop", True, "shown")
    assert store.notifications("P-1")[0]["ok"] is True
    j = store.enqueue_relay_job("acme", "alice", "lap", "P-1", "wake", {"a": 1}, 10.0)
    assert store.claim_relay_jobs("acme", "bob", "lap", 11.0, 60) == []
    got = store.claim_relay_jobs("acme", "alice", "lap", 11.0, 60)
    assert [x["id"] for x in got] == [j] and got[0]["payload"] == {"a": 1}
    assert store.claim_relay_jobs("acme", "alice", "lap", 12.0, 60) == []  # claimed
    assert store.claim_relay_jobs("acme", "alice", "lap", 100.0, 60) == []  # a wake is never claimed twice
    n = store.enqueue_relay_job("acme", "alice", None, "P-1", "notify", {}, 10.0)
    assert [x["id"] for x in store.claim_relay_jobs("acme", "alice", "lap", 11.0, 60)] == [n]
    assert [x["id"] for x in store.claim_relay_jobs("acme", "alice", "lap2", 100.0, 60)] == [n]  # toast lease expired
    assert store.finish_relay_job(n, "acme", "alice", True, {}, 101.0) is not None
    assert store.open_relay_job("P-1")["id"] == j
    assert store.finish_relay_job(j, "acme", "bob", True, {}, 101.0) is None
    assert store.finish_relay_job(j, "acme", "alice", True, {"ok": 1}, 101.0)["report"] == {"ok": 1}
    assert store.open_relay_job("P-1") is None
    j2 = store.enqueue_relay_job("acme", "alice", None, None, "notify", {}, 10.0)
    assert [x["id"] for x in store.overdue_relay_jobs(50.0)] == [j2]
    assert store.expire_relay_job(j2, 51.0, "late") and not store.expire_relay_job(j2, 52.0, "late")
    store.touch_relay("acme", "alice", "lap", 5.0)
    store.touch_relay("acme", "alice", "lap", 9.0)
    assert store.relays("acme", "alice", 8.0) == ["lap"] and store.relays("acme", "alice", 10.0) == []
