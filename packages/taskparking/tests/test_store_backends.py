"""Store: v0.1 databases migrate in place; the same tests run on Postgres when
TASKPARKING_TEST_PG_DSN is set (e.g. postgresql://postgres:pw@localhost:5432/postgres)."""

from __future__ import annotations

import os
import sqlite3

import pytest

from taskparking import models
from taskparking.identity import AccessDenied, StoredTokens, _hash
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
    for _ in range(2):  # assert the same data after migration and after reopening
        s = Store(path)
        try:
            p = s.get("P-00000001")
            assert (p.id, p.created_at, p.handoff, p.wait_kind, p.status) == ("P-00000001", 1.0, "h", "timer", "done")
            assert (p.tenant, p.user_id, p.label, p.notify, p.outcome, p.result) == (
                "local", "local", None, None, None, {"a": 1},
            )
        finally:
            s.close()




@pytest.fixture(params=["sqlite", "postgres"])
def store(request, tmp_path):
    if request.param == "sqlite":
        s = Store(tmp_path / "s.sqlite")
    else:
        dsn = os.environ.get("TASKPARKING_TEST_PG_DSN")
        if not dsn:
            pytest.skip("set TASKPARKING_TEST_PG_DSN to run the Postgres store tests")
        s = PostgresStore(dsn)
        for t in ("parked", "notify_log", "relay_jobs", "relays", "targets", "api_tokens", "users", "store_migrations"):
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
    assert store.count_by_status(models.WAITING) == 1
    assert store.transition(p.id, models.WAITING, models.WAKING, result={"r": 1}, outcome="done")
    assert not store.transition(p.id, models.WAITING, models.WAKING)  # CAS: second claim loses
    assert store.count_by_status(models.WAITING) == 0
    assert store.count_by_status(models.WAKING) == 1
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


def test_accounts_import_usage_and_caps(store, tmp_path, clock):
    import json

    token = "tp_legacy"
    legacy = tmp_path / "tokens.json"
    legacy.write_text(json.dumps([{"id": "T-old", "hash": _hash(token), "tenant": "acme", "user": "alice",
                                   "email": "alice@example.org", "name": "Alice"}]))
    original = legacy.read_bytes()
    tokens = StoredTokens(store, clock.now)
    tokens.import_legacy(legacy)
    assert tokens.verify(token).name == "Alice"
    first = store.list_api_tokens()[0]["last_used_at"]
    clock.advance(59)
    assert tokens.verify(token).email == "alice@example.org"
    assert store.list_api_tokens()[0]["last_used_at"] == first
    clock.advance(1)
    tokens.verify(token)
    assert store.list_api_tokens()[0]["last_used_at"] == first + 60
    store.update_user("acme", "alice", max_open_parks=1)
    store.insert_hosted(Parked(id="P-one", created_at=1, handoff="h", wait_kind="timer",
                               tenant="acme", user_id="alice"), 0)
    with pytest.raises(ValueError, match="limit of 1"):
        store.insert_hosted(Parked(id="P-two", created_at=1, handoff="h", wait_kind="timer",
                                   tenant="acme", user_id="alice"), 99)
    store.update_user("acme", "alice", status="suspended")
    with pytest.raises(AccessDenied, match="suspended"):
        tokens.verify(token)
    assert tokens.revoke("T-old")
    tokens.import_legacy(legacy)
    with pytest.raises(AccessDenied, match="revoked"):
        tokens.verify(token)
    store._execute("DELETE FROM api_tokens")
    store._execute("DELETE FROM users")
    tokens.import_legacy(legacy)
    assert tokens.verify(token) is None
    assert legacy.read_bytes() == original


async def test_stored_destinations_scope_encryption_and_delivery(store, cfg, monkeypatch):
    from cryptography.fernet import Fernet

    import taskparking.stored_targets as managed
    from taskparking.tenants import Tenants
    from taskparking.wakers.base import WakeContext
    from taskparking.wakers.targets import TargetWaker

    monkeypatch.setattr(managed, "validate_public_https", lambda *_: None)
    monkeypatch.delenv("TASKPARKING_SECRETS_KEY", raising=False)
    data = {"kind": "target", "type": "webhook", "spec": {"url": "https://example.org/capability"},
            "secret": "sensitive"}
    with pytest.raises(ValueError, match="SECRETS_KEY"):
        await managed.prepare_target(cfg.hosted.targets, "acme", "alice", "run", data, 1)
    monkeypatch.setenv("TASKPARKING_SECRETS_KEY", Fernet.generate_key().decode())
    row = await managed.prepare_target(cfg.hosted.targets, "acme", "alice", "run", data, 1)
    store.put_target(row)
    tenant = await managed.prepare_target(cfg.hosted.targets, "acme", None, "run",
                                          {**data, "spec": {"url": "https://example.net"}}, 1)
    store.put_target(tenant)
    store.put_target({**tenant, "id": "different", "created_at": 2})
    assert len(store.list_targets("acme", None)) == 1
    assert "capability" not in repr(row) and "sensitive" not in repr(row)
    assert managed.public_target(row)["set"] is True
    settings = Tenants(cfg, store)
    assert settings.get("acme", "bob").targets["run"]["_stored"].row["id"] == tenant["id"]
    assert settings.get("other", "alice").targets == {}
    sent = []

    def post(url, body, headers, **options):
        sent.append((url, headers, options))
        return 202

    monkeypatch.setattr(managed, "post_public_https", post)
    waker = TargetWaker("run", settings.get("acme", "alice").targets["run"])
    p = Parked(id="P-1", created_at=1, handoff="", wait_kind="timer", tenant="acme", user_id="alice")
    assert (await waker.fire(WakeContext(parked=p, outcome="done", prompt="sample")))["status"] == 202
    assert sent[0][0] == data["spec"]["url"]
    assert sent[0][1]["X-TaskParking-Signature"].startswith("sha256=")


async def test_retention_uses_completion_time_and_sweeps_daily(store, make_daemon, cfg, clock):
    day = 86_400
    now = clock.now()
    daemon = make_daemon(store=store)
    samples = {
        "old-done": (models.DONE, now - 2 * day),
        "old-failed": (models.FAILED, now - 2 * day),
        "old-expired": (models.EXPIRED, now - 2 * day),
        "old-cancelled": (models.CANCELLED, now - 2 * day),
        "recent": (models.DONE, now - 100),
        "retryable": (models.WAKE_FAILED, now - 2 * day),
        "open": (models.WAITING, None),
        "legacy": (models.DONE, None),
    }
    for pid, (status, finished) in samples.items():
        store.insert(Parked(id=pid, created_at=now - 3 * day, finalized_at=finished, handoff="test",
                            wait_kind=models.WAIT_WEBHOOK, status=status, next_poll_at=now + 10 * day))
        store.log_notification(pid, now, "done", "log", "log", True)
    await daemon.tick()
    assert len(store.list()) == len(samples)  # default keeps everything
    cfg.store.retention_days = 1
    await daemon.tick()
    assert {p.id for p in store.list()} == {"recent", "retryable", "open"}
    assert not store.notifications("old-done") and store.notifications("recent")
    clock.advance(day - 1)
    await daemon.tick()
    assert store.get("recent") is not None
    clock.advance(1)
    await daemon.tick()
    assert store.get("recent") is None


def test_delete_account_does_not_leave_rows_or_accept_stale_token(store, clock):
    tokens = StoredTokens(store, clock.now)
    one, _ = tokens.create("company", "alex")
    other, _ = tokens.create("other-company", "alex")
    ident = tokens.verify(one)
    p = Parked(id="p", created_at=clock.now(), handoff="test", wait_kind=models.WAIT_WEBHOOK,
               tenant=ident.tenant, user_id=ident.user)
    store.insert_hosted(p, 1, ident.token_id)
    store.log_notification(p.id, clock.now(), "done", "log", "log", True, require_park=True)
    assert [park.id for park in store.delete_account(ident.tenant, ident.user)] == [p.id]
    assert tokens.verify(one) is None and tokens.verify(other) is not None
    tokens.create(ident.tenant, ident.user)
    with pytest.raises(AccessDenied):
        store.insert_hosted(p, 1, ident.token_id)
    with pytest.raises(AccessDenied):
        store.touch_relay(ident.tenant, ident.user, "machine", clock.now(), token_id=ident.token_id)
    store.log_notification(p.id, clock.now(), "done", "log", "log", True, require_park=True)
    assert not store.notifications(p.id)
    with pytest.raises(KeyError):
        store.enqueue_relay_job(ident.tenant, ident.user, None, p.id, "notify", {}, clock.now(), require_park=True)
