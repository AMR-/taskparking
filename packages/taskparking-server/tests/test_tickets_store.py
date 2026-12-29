"""Shared async ticket store contract and SQLite-specific regression tests."""

import asyncio
import multiprocessing
import os
import sqlite3
import time
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from dataclasses import replace

import pytest

from examples.approval_desk.store import ApprovalStore
from taskparking_server.store import LeasedTicketStore, NewTicket
from taskparking_server.tickets import MemoryTicketStore, SQLiteTicketStore, make_owner_id

CALLBACK = {"callback_url": "https://example.test/ticket", "callback_secret": "fixture secret"}


@pytest.fixture(params=["memory", "sqlite", "approval"])
async def store(request, tmp_path):
    if request.param == "memory":
        yield MemoryTicketStore()
    elif request.param == "sqlite":
        backend = SQLiteTicketStore(tmp_path / "tickets.sqlite")
        try:
            yield backend
        finally:
            await backend.close()
    else:
        backend = ApprovalStore(tmp_path / "approval.sqlite")
        await backend.initialize()
        yield backend


async def test_finish_requires_existing_ticket_terminal_status_and_bounded_cursor(store):
    t = await store.create(NewTicket("work", {}))
    with pytest.raises(KeyError) as err:
        await store.finish("T-missing", "done")
    assert err.value.args == ("T-missing",)
    assert await store.request_cancel("T-missing") is None
    with pytest.raises(ValueError, match="terminal"):
        await store.finish(t.id, "pending")
    assert await store.get(t.id) == t
    assert await store.finished_head() == "0"
    for bad in ("not-a-cursor", "-1", str(1 << 63)):
        with pytest.raises(ValueError, match="cursor"):
            await store.finished_after(t.id, bad, 1)


async def test_event_cursor_follows_finish_order_not_creation_order(store):
    first = await store.create(NewTicket("work", {}))
    second = await store.create(NewTicket("work", {}))
    start = await store.finished_head()
    assert await store.finished_after(first.id, start, 1) == []
    b = await store.finish(second.id, "done", result={"second": True})
    middle = await store.finished_head()
    a = await store.finish(first.id, "failed", error="failed first-created ticket")
    end = await store.finished_head()
    assert int(start) < int(middle) == b.finished_seq < int(end) == a.finished_seq
    assert await store.finished_after(first.id, middle, 1) == [a]
    assert await store.finished_after(second.id, start, 1) == [b]
    assert await store.finished_after(second.id, middle, 1) == []
    assert await store.finished_after(first.id, end, 1) == []
    assert await store.finished_after(first.id, start, 0) == []


async def test_finish_and_cancel_compete_for_one_terminal_snapshot(store):
    ticket = await store.create(NewTicket("work", {}, **CALLBACK))
    requested = await store.request_cancel(ticket.id)
    assert requested.status == "pending" and requested.cancel_requested
    assert await store.finished_head() == "0"
    assert await store.claim_deliveries(now=time.time(), lease_s=10, limit=2) == []

    done, cancelled = await asyncio.gather(
        store.finish(ticket.id, "done", result={"ok": True}, extra={"origin": "finish"}),
        store.finish(ticket.id, "failed", error="cancelled", cancelled=True, extra={"origin": "cancel"}),
    )
    saved = await store.get(ticket.id)
    assert done == cancelled == saved
    if saved.status == "done":
        assert (saved.result, saved.error, saved.cancelled, saved.extra) == (
            {"ok": True}, None, False, {"origin": "finish"},
        )
    else:
        assert (saved.status, saved.result, saved.error, saved.cancelled, saved.extra) == (
            "failed", None, "cancelled", True, {"origin": "cancel"},
        )
    assert await store.request_cancel(ticket.id) == saved
    assert await store.finish(ticket.id, "failed", error="cannot overwrite", extra={"origin": "late"}) == saved
    assert await store.finished_head() == str(saved.finished_seq) == "1"
    assert await store.finished_after(ticket.id, "0", 2) == [saved]
    delivery, = await store.claim_deliveries(now=time.time(), lease_s=10, limit=2)
    assert delivery.ticket == saved


async def test_finish_snapshots_result_and_extra(store):
    ticket = await store.create(NewTicket("work", {}))
    result, extra = {"items": ("old",)}, {"details": {"count": 1}}
    done = await store.finish(ticket.id, "done", result=result, extra=extra)
    result["items"] = ("new",)
    extra["details"]["count"] = 2
    done.result["items"].append("local edit")
    done.extra["details"]["count"] = 3
    saved = await store.get(ticket.id)
    assert saved.result == {"items": ["old"]}
    assert saved.extra == {"details": {"count": 1}}


async def test_store_admission_is_atomic_and_terminal_tickets_free_capacity(store):
    attempts = await asyncio.gather(
        *(store.create(NewTicket("work", {"n": n}), max_pending=1) for n in range(3)),
        return_exceptions=True,
    )
    winner, = [attempt for attempt in attempts if not isinstance(attempt, Exception)]
    rejected = [attempt for attempt in attempts if isinstance(attempt, Exception)]
    assert len(rejected) == 2
    assert all(isinstance(exc, RuntimeError) and "at most 1 pending tickets" in str(exc) for exc in rejected)
    await store.finish(winner.id, "done")
    assert (await store.create(NewTicket("work", {}), max_pending=1)).status == "pending"


async def test_managed_lease_fences_heartbeat_takeover_finish_and_release(store):
    assert isinstance(store, LeasedTicketStore)
    now = time.time()
    live_owner, new_owner, rival = make_owner_id(), make_owner_id(), make_owner_id()
    remote = "taskparking-fixture.invalid:42:remote"
    live = await store.create(NewTicket("work", {}, style="managed", lease_owner=live_owner, created_at=1))
    stale = await store.create(NewTicket("work", {}, style="managed", lease_owner=remote, created_at=1))
    fresh = await store.create(NewTicket("work", {}, style="managed", lease_owner=remote, created_at=now))
    external = await store.create(NewTicket("work", {}, created_at=1))
    stale_before = now - 60
    assert {t.id for t in await store.find_orphaned(stale_before=stale_before)} == {stale.id}
    assert {t.id for t in await store.find_orphaned(
        stale_before=stale_before, local_owner=live_owner,
    )} == {stale.id, live.id}
    for not_orphaned in (live, fresh, external):
        assert not await store.claim(not_orphaned, new_owner, stale_before=stale_before)

    await store.heartbeat([stale.id, live.id], remote)
    refreshed = await store.get(stale.id)
    assert refreshed.heartbeat_at > stale.heartbeat_at
    assert await store.get(live.id) == live
    # Even if the new heartbeat would also be stale, the old observation cannot claim it.
    cutoff = refreshed.heartbeat_at + 1
    assert not await store.claim(stale, new_owner, stale_before=cutoff)
    claims = await asyncio.gather(
        store.claim(refreshed, new_owner, stale_before=cutoff),
        store.claim(refreshed, rival, stale_before=cutoff),
    )
    assert claims.count(True) == 1
    owner = new_owner if claims[0] else rival
    owned = await store.get(stale.id)
    assert owned.lease_owner == owner
    assert await store.finish(stale.id, "done", result=0, lease_owner=remote) == owned
    assert not await store.release(stale.id, remote)
    assert await store.release(stale.id, owner)
    released = await store.get(stale.id)
    assert released.lease_owner is released.heartbeat_at is None
    assert not await store.claim(owned, rival, stale_before=cutoff)
    assert await store.claim(released, rival, stale_before=stale_before)
    terminal = await store.finish(stale.id, "done", result=1, lease_owner=rival)
    assert terminal.status == "done" and terminal.result == 1
    assert not await store.release(stale.id, rival)
    await store.heartbeat([stale.id], rival)
    assert await store.get(stale.id) == terminal


async def test_outbox_reclaim_fences_stale_worker_and_keeps_delivery_id(store):
    ticket = await store.create(NewTicket("work", {}, **CALLBACK))
    finished = await store.finish(ticket.id, "done", result=42)
    now = finished.updated_at + 1
    assert await store.claim_deliveries(now=now, lease_s=10, limit=0) == []
    first, = await store.claim_deliveries(now=now, lease_s=10, limit=2)
    assert first.ticket == finished and first.attempt == 1 and first.webhook_id.startswith("msg_")
    assert not await store.settle_delivery(replace(first, webhook_id="msg_unrelated"), delivered=True)
    assert await store.claim_deliveries(now=now + 9, lease_s=10, limit=2) == []
    second, = await store.claim_deliveries(now=now + 10, lease_s=10, limit=2)
    assert second.ticket == first.ticket and second.attempt == first.attempt + 1
    assert second.webhook_id == first.webhook_id
    assert not await store.settle_delivery(first, delivered=True)
    assert await store.get(ticket.id) == finished
    assert await store.settle_delivery(second, delivered=False, retry_at=now + 30)
    assert not await store.settle_delivery(second, delivered=True)
    assert await store.claim_deliveries(now=now + 29, lease_s=10, limit=2) == []
    third, = await store.claim_deliveries(now=now + 30, lease_s=10, limit=2)
    assert third.webhook_id == first.webhook_id and third.attempt == second.attempt + 1
    assert await store.settle_delivery(third, delivered=True)
    stored = await store.get(ticket.id)
    assert stored.callback_url is stored.callback_secret is None
    assert stored.check_response() == finished.check_response()
    assert await store.claim_deliveries(now=now + 100, lease_s=10, limit=2) == []


async def test_approval_creator_rolls_back_ticket_when_domain_insert_fails(tmp_path):
    path = tmp_path / "approval.sqlite"
    store = ApprovalStore(path)
    await store.initialize()
    record = NewTicket("request_approval", {"item": "Fence permit"})
    with closing(sqlite3.connect(path)) as db:
        db.execute("""CREATE TRIGGER reject_approval BEFORE INSERT ON approvals
                      BEGIN SELECT RAISE(ABORT, 'approval insert fault'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="approval insert fault"):
            await store.create_approval(record, max_pending=1)
        assert await store.get(record.id) is None
        assert await store.approval_item(record.id) is None
        db.execute("DROP TRIGGER reject_approval")
    assert (await store.create_approval(record, max_pending=1)).id == record.id
    assert await store.approval_item(record.id) == "Fence permit"


async def test_approval_finish_rolls_back_ticket_and_domain_state_when_outbox_insert_fails(tmp_path):
    path = tmp_path / "approval.sqlite"
    store = ApprovalStore(path)
    await store.initialize()
    ticket = await store.create_approval(NewTicket("request_approval", {"item": "Permit"}, **CALLBACK))
    with closing(sqlite3.connect(path)) as db:
        db.execute("""CREATE TRIGGER reject_delivery BEFORE INSERT ON outbox
                      BEGIN SELECT RAISE(ABORT, 'outbox insert fault'); END""")
        with pytest.raises(sqlite3.IntegrityError, match="outbox insert fault"):
            await store.finish(ticket.id, "done", result={"approved": True})
        assert await store.get(ticket.id) == ticket
        assert await store.pending_approval("Permit") == ticket
        assert await store.finished_head() == "0"
        assert await store.claim_deliveries(now=time.time(), lease_s=10, limit=1) == []
        db.execute("DROP TRIGGER reject_delivery")
    finished = await store.finish(ticket.id, "done", result={"approved": True})
    assert finished.status == "done" and finished.finished_seq == 1
    assert await store.pending_approval("Permit") is None
    delivery, = await store.claim_deliveries(now=time.time(), lease_s=10, limit=1)
    assert delivery.ticket == finished


def _legacy_store(path):
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript(
            "CREATE TABLE tickets (id TEXT PRIMARY KEY, tool TEXT NOT NULL, args TEXT NOT NULL, status TEXT NOT NULL, "
            "result TEXT, error TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL);"
            """INSERT INTO tickets VALUES ('T-legacy', 'work', '{}', 'done', '{"old": true}', NULL, 1, 2);"""
        )


def _process_barrier(barrier):
    barrier.wait()


def _reopen_and_admit(path):
    async def run():
        store = SQLiteTicketStore(path)
        try:
            legacy = await store.get("T-legacy")
            assert legacy.check_response()["result"] == {"old": True}
            assert legacy.style == "managed" and not legacy.replayable
            assert legacy.lease_owner is legacy.heartbeat_at is legacy.principal is None
            try:
                return (await store.create(NewTicket("work", {"n": 1}), max_pending=1)).id
            except RuntimeError as err:
                assert "at most 1 pending tickets" in str(err)
                return None
        finally:
            await store.close()

    return asyncio.run(run())


async def test_concurrent_processes_can_migrate_and_observe_same_admission_limit(tmp_path):
    path = tmp_path / "shared-legacy.sqlite"
    _legacy_store(path)
    ctx = multiprocessing.get_context("spawn")
    with ProcessPoolExecutor(3, mp_context=ctx, initializer=_process_barrier,
                             initargs=(ctx.Barrier(3, timeout=20),)) as pool:
        admitted = [ticket_id for ticket_id in pool.map(_reopen_and_admit, [path] * 3) if ticket_id is not None]
    assert len(admitted) == 1
    reopened = SQLiteTicketStore(path)
    try:
        assert [ticket.id for ticket in await reopened.pending()] == admitted
    finally:
        await reopened.close()


@pytest.mark.skipif(os.name != "posix", reason="POSIX filesystem permission bits")
async def test_store_and_sidecars_have_owner_only_permissions(tmp_path):
    path = tmp_path / "store.sqlite"
    store = SQLiteTicketStore(path)
    try:
        ticket = await store.create(NewTicket("work", {}))
        assert (path.stat().st_mode & 0o777) == 0o600
        for suffix in ("-wal", "-shm"):
            assert (path.with_name(path.name + suffix).stat().st_mode & 0o777) == 0o600
        path.chmod(0o644)
        reopened = SQLiteTicketStore(path)
        try:
            assert (path.stat().st_mode & 0o777) == 0o600
            assert await reopened.get(ticket.id) == ticket
        finally:
            await reopened.close()
    finally:
        await store.close()
