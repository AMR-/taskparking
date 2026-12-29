import asyncio
import sqlite3
import time
from contextlib import closing

import pytest
from taskparking_server.store import LeasedTicketStore, NewTicket, Ticket
from taskparking_server.tickets import make_owner_id

from .store import ApprovalStore


@pytest.fixture
async def store(tmp_path):
    store = ApprovalStore(tmp_path / "desk.sqlite")
    await store.initialize()
    return store


async def test_approval_and_ticket_commit_together(store):
    assert isinstance(store, LeasedTicketStore)
    record = NewTicket("request_approval", {"item": "order"})
    with closing(sqlite3.connect(store.path)) as db:
        db.execute(
            """CREATE TRIGGER reject_approvals BEFORE INSERT ON approvals
               BEGIN SELECT RAISE(ABORT, 'fixture rejected'); END""",
        )
    with pytest.raises(sqlite3.IntegrityError, match="fixture rejected"):
        await store.create_approval(record)
    assert await store.get(record.id) is None
    with closing(sqlite3.connect(store.path)) as db:
        db.execute("DROP TRIGGER reject_approvals")

    other_store = ApprovalStore(store.path)
    await other_store.initialize()
    outcomes = await asyncio.gather(
        store.create_approval(record, max_pending=1),
        other_store.create_approval(NewTicket("request_approval", {"item": "other"}), max_pending=1),
        return_exceptions=True,
    )
    assert sum(isinstance(outcome, RuntimeError) for outcome in outcomes) == 1
    accepted = next(outcome for outcome in outcomes if isinstance(outcome, Ticket))
    assert await other_store.get(accepted.id) == accepted
    assert await other_store.pending_approval(accepted.args["item"]) == accepted
    assert await other_store.pending_approval("other" if accepted.args["item"] == "order" else "order") is None


async def test_cancel_intent_and_first_terminal_result_survive_reopen(store):
    request = await store.create_approval(
        NewTicket("request_approval", {"item": "order"}, principal="owner", continuation="opaque\nstate"),
    )
    assert await store.request_cancel("absent") is None
    marked = await store.request_cancel(request.id)
    assert marked.cancel_requested and marked.status == "pending"
    assert await store.request_cancel(request.id) == marked
    assert await store.finished_head() == "0"
    with pytest.raises(KeyError):
        await store.finish("absent", "done")
    with pytest.raises(ValueError):
        await store.finish(request.id, "done", extra={"tool": "spoofed"})
    assert await store.get(request.id) == marked

    observer = ApprovalStore(store.path)
    failed = await observer.finish(request.id, "failed", error="cancelled", cancelled=True, extra={"stopped": True})
    assert failed.cancelled and failed.cancel_requested
    assert await observer.pending_approval("order") is None
    with closing(sqlite3.connect(store.path)) as db:
        assert db.execute("SELECT state FROM approvals WHERE ticket_id = ?", (request.id,)).fetchone() == ("cancelled",)
    assert await store.finish(request.id, "done", result={"new": True}) == failed
    assert await store.request_cancel(request.id) == failed
    assert await store.finished_after(request.id, "0", 10) == [failed]
    assert await store.finished_after(request.id, "1", 10) == []
    assert await store.finished_after("unrelated", "0", 10) == []
    with pytest.raises(ValueError, match="invalid ticket event cursor"):
        await store.finished_after(request.id, "-1", 10)
    another = await store.create(NewTicket("other", {}))
    done = await store.finish(another.id, "done", result=None)
    assert done.check_response()["result"] is None
    assert await observer.finished_head() == "2"
    assert done.finished_seq == 2 and failed.finished_seq == 1
    assert failed.principal == "owner" and failed.check_response()["continuation"] == "opaque\nstate"


async def test_callback_claim_recovery_and_fenced_settlement(store):
    external = await store.create_approval(NewTicket(
        "request_approval", {"item": "order"}, callback_url="https://example.com/cb", callback_secret="secret",
    ))
    finished = await store.finish(external.id, "done", result={"approved": True})
    now = finished.updated_at
    other = ApprovalStore(store.path)
    claims = await asyncio.gather(*(
        worker.claim_deliveries(now=now, lease_s=2, limit=1) for worker in (store, other)
    ))
    assert sorted(map(len, claims)) == [0, 1]
    first = (claims[0] or claims[1])[0]
    assert first.attempt == 1
    assert await other.claim_deliveries(now=now + 1, lease_s=2, limit=1) == []
    second, = await other.claim_deliveries(now=now + 2, lease_s=2, limit=1)
    assert second.webhook_id == first.webhook_id and second.attempt == first.attempt + 1
    assert not await store.settle_delivery(first, delivered=True)
    assert await other.settle_delivery(second, delivered=False, retry_at=now + 10)
    assert not await other.settle_delivery(second, delivered=True)
    assert (await store.get(external.id)).callback_secret == "secret"
    assert await store.claim_deliveries(now=now + 9, lease_s=2, limit=1) == []
    third, = await store.claim_deliveries(now=now + 10, lease_s=2, limit=1)
    assert third.webhook_id == first.webhook_id and third.attempt == 3
    assert await store.settle_delivery(third, delivered=True)
    after = await other.get(external.id)
    assert after.callback_url is None and after.callback_secret is None
    assert after.check_response() == finished.check_response()
    assert await store.claim_deliveries(now=now + 100, lease_s=2, limit=1) == []


async def test_managed_discovery_rechecks_heartbeat_and_fences_old_owner(store):
    live = make_owner_id()
    external = await store.create(NewTicket("request_approval", {}))
    local = await store.create(NewTicket("build_summary", {}, style="managed", lease_owner=live, created_at=1))
    remote = await store.create(NewTicket("build_summary", {}, style="managed", lease_owner="foreign:1:nonce",
                                          created_at=1))
    stale_before = time.time() - 10
    assert await store.find_orphaned(stale_before=stale_before) == [remote]
    assert await store.find_orphaned(stale_before=stale_before, local_owner=live) == sorted(
        (local, remote), key=lambda ticket: ticket.id,
    )
    await store.heartbeat([remote.id, external.id], remote.lease_owner)
    assert not await store.claim(remote, live, stale_before=stale_before)
    assert not await store.claim(await store.get(remote.id), live, stale_before=stale_before)
    assert not await store.claim(external, live, stale_before=stale_before)
    assert (await store.get(external.id)).heartbeat_at is None

    observer = ApprovalStore(store.path)
    new_owner = live + ".attempt"
    assert await observer.claim(local, new_owner, stale_before=stale_before)
    assert not await store.claim(local, live + ".other", stale_before=stale_before)
    assert (await store.finish(local.id, "done", lease_owner=live)).status == "pending"
    assert not await store.release(local.id, live)
    assert await store.release(local.id, new_owner)
    assert not await store.release(local.id, new_owner)
    released = await store.get(local.id)
    assert released.lease_owner is None and released.heartbeat_at is None
    assert await observer.find_orphaned(stale_before=stale_before) == [released]
    assert await observer.claim(released, new_owner, stale_before=stale_before)
    assert (await store.finish(local.id, "done", lease_owner=new_owner)).status == "done"
