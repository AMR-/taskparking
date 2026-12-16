"""Wake claims and acknowledgements across cancellation and partial failure."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx2
import pytest

from taskparking import events_adapter, models, stdwebhooks
from taskparking.config import WebhookReceiverConfig
from taskparking.identity import Identity
from taskparking.relay_client import Relay
from taskparking.relay_events import read_relay_jobs
from taskparking.remote import RemoteError
from taskparking.store import Store
from taskparking.wakers.webhook import sign
from taskparking.webhook_receiver import process_delivery

from test_store_backends import store as _backend_store

OWNER = Identity("acme", "alice", source="token")
MACHINE = "laptop"
backend_store = (
    _backend_store  # expose the parametrized SQLite/PostgreSQL fixture to pytest
)


class GatedWaker:
    name = "fake"

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def fire(self, ctx):
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return {"ok": True}


async def _post(
    daemon, token, body, *, headers=None, signature=None, query="", secret=None
):
    return await process_delivery(
        secret,
        daemon.deliver_webhook,
        daemon._webhook_status,
        token,
        body,
        signature,
        query,
        headers=headers,
        park_secret=daemon._webhook_secret,
    )


async def test_webhook_acknowledges_durable_result_before_dispatch_finishes(
    make_daemon, cfg, registry, handoff, tmp_path
):
    cfg.webhook_receiver = WebhookReceiverConfig(enabled=True, host="127.0.0.1", port=0)
    waker = GatedWaker()
    registry.register(waker)
    db = tmp_path / "parks.sqlite"
    daemon = make_daemon(store=Store(db))
    await daemon.webhooks.start()
    try:
        park = await daemon.park(handoff, {"kind": "webhook"})
        pid, token = park["parked_id"], park["webhook_token"]
        async with asyncio.timeout(2):
            async with httpx2.AsyncClient(trust_env=False) as client:
                reply = await client.post(park["webhook_url"], json={"work": "done"})
                assert reply.status_code == 200 and reply.json() == {
                    "parked_id": pid,
                    "completed": True,
                }
            await waker.started.wait()
            reader = Store(db)
            try:
                durable = reader.get(pid)
                assert (durable.status, durable.result) == (
                    models.WAKING,
                    {"work": "done"},
                )
            finally:
                reader.close()
            assert (await _post(daemon, token, b'{"different": true}'))[0] == 409
            assert (await daemon.cancel(pid))["status"] == models.WAKING
    finally:
        waker.release.set()
        await daemon.watcher.drain(timeout=2)
        await daemon.webhooks.stop()
    assert daemon.store.get(pid).status == models.DONE
    assert waker.calls == 1


async def test_cancelled_wake_waiter_cannot_fail_or_retry_dispatch(
    make_daemon, registry, handoff
):
    waker = GatedWaker()
    registry.register(waker)
    daemon = make_daemon()
    park = await daemon.park(handoff, {"kind": "webhook"})
    pid = park["parked_id"]
    waiter = asyncio.create_task(
        daemon.deliver_webhook(park["webhook_token"], {"result": True})
    )
    try:
        await asyncio.wait_for(waker.started.wait(), 2)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        assert daemon.store.get(pid).status == models.WAKING
        with pytest.raises(RuntimeError, match="not wake_failed"):
            await daemon.retry_wake(pid)
    finally:
        waker.release.set()
        await daemon.watcher.drain(timeout=2)
    assert daemon.store.get(pid).status == models.DONE
    assert waker.calls == 1


async def test_interrupted_dispatch_is_not_retryable(make_daemon, registry, handoff):
    waker = GatedWaker()
    registry.register(waker)
    daemon = make_daemon()
    park = await daemon.park(handoff, {"kind": "webhook"})
    await _post(daemon, park["webhook_token"], b'{"result": true}')
    await asyncio.wait_for(waker.started.wait(), 2)
    await daemon.watcher.stop_wakes(timeout=0)
    pid = park["parked_id"]
    assert (await daemon.resume(pid))["status"] == models.WAKE_UNCERTAIN
    with pytest.raises(RuntimeError, match="not wake_failed"):
        await daemon.retry_wake(pid)


async def test_restart_distinguishes_unstarted_wake_and_interrupted_dispatch(
    make_daemon, handoff, tmp_path
):
    db = tmp_path / "parks.sqlite"
    daemon = make_daemon(store=Store(db))
    for pid, started in (("P-unstarted", None), ("P-started", daemon.clock.now())):
        daemon.store.insert(
            models.Parked(
                pid,
                daemon.clock.now(),
                handoff,
                models.WAIT_WEBHOOK,
                status=models.WAKING,
                wake_attempt=pid,
                wake_started_at=started,
            )
        )
    daemon.store.close()
    restarted = make_daemon(store=Store(db))
    assert restarted.watcher.recover_stuck() == 2
    assert restarted.store.get("P-unstarted").status == models.WAKE_FAILED
    assert restarted.store.get("P-started").status == models.WAKE_UNCERTAIN
    restarted.store.close()


async def _queue_wake(daemon, handoff):
    park = await daemon.park(
        handoff,
        {"kind": "timer", "in_seconds": 0},
        waker="command",
        identity=OWNER,
        origin={"agent": "claude", "machine": MACHINE},
        notify=[],
    )
    await daemon.tick()
    return park["parked_id"], daemon.store.open_relay_job(park["parked_id"])["id"]


@pytest.mark.parametrize("timeout", [False, True])
async def test_relay_job_and_park_roll_back_together(
    make_daemon, backend_store, handoff, clock, monkeypatch, timeout
):
    daemon = make_daemon(store=backend_store)
    pid, job = await _queue_wake(daemon, handoff)
    execute = daemon.store._execute
    attempted_status = []

    def fail_job_commit(sql, params=()):
        if sql.startswith("UPDATE relay_jobs SET done_at"):
            attempted_status.append(daemon.store.get(pid).status)
            raise RuntimeError("artificial store write failure")
        return execute(sql, params)

    monkeypatch.setattr(daemon.store, "_execute", fail_job_commit)
    clock.advance(daemon.watcher.relay_timeout_s + 1)

    async def settle():
        if timeout:
            return daemon.watcher.sweep_relay_jobs(clock.now())
        return await daemon.relay_done(job, True, {"state": "exited_0"}, identity=OWNER)

    with pytest.raises(RuntimeError, match="artificial store write failure"):
        await settle()
    assert attempted_status == [models.WAKE_FAILED if timeout else models.DONE]
    assert daemon.store.get(pid).status == models.WAKING
    assert daemon.store.open_relay_job(pid)["id"] == job
    monkeypatch.setattr(daemon.store, "_execute", execute)
    result = await settle()
    assert daemon.store.open_relay_job(pid) is None
    assert daemon.store.get(pid).status == attempted_status[0]
    clock.advance(1)
    if timeout:
        assert result == 1
        with pytest.raises(KeyError):
            await daemon.relay_done(job, True, {"state": "exited_0"}, identity=OWNER)
    else:
        assert (
            result
            == await settle()
            == {"job": job, "closed": True, "park_updated": True}
        )
        assert daemon.store.get(pid).woken_at == clock.now() - 1
    await daemon.watcher.drain(timeout=2)


async def test_retry_lost_relay_ack_without_running_job_again(
    make_daemon, cfg, handoff
):
    daemon = make_daemon()
    pid, job_id = await _queue_wake(daemon, handoff)
    cfg.remote.machine = MACHINE
    attempts, executions, replies = [], [], []

    class Client:
        async def relay_jobs(self, machine, wait):
            return (await daemon.relay_poll(machine, wait, identity=OWNER))["jobs"]

        async def relay_done(self, job, ok, report):
            attempts.append((job, ok, report))
            replies.append(await daemon.relay_done(job, ok, report, identity=OWNER))
            if len(attempts) == 1:
                raise RemoteError("artificial response loss")

    relay = Relay(cfg, client=Client())

    async def run(job):
        executions.append(job["id"])
        return True, {"state": "exited_0"}

    relay.run_job = run
    async with asyncio.timeout(4):
        assert await relay.once(0) == 1
    assert executions == [job_id]
    assert attempts == [(job_id, True, {"state": "exited_0"})] * 2
    assert replies == [{"job": job_id, "closed": True, "park_updated": True}] * 2
    assert daemon.store.get(pid).status == models.DONE
    await daemon.watcher.drain(timeout=2)


def test_relay_cursor_pages_identical_timestamps(make_daemon, clock):
    daemon = make_daemon()
    _, cursor = read_relay_jobs(daemon, OWNER, MACHINE, None)
    jobs = [
        daemon.store.enqueue_relay_job(
            OWNER.tenant, OWNER.user, MACHINE, None, "notify", {}, clock.now()
        )
        for _ in range(3)
    ]
    seen = []
    for _ in jobs:
        events, cursor = read_relay_jobs(daemon, OWNER, MACHINE, cursor, 1)
        seen.extend(event["event_id"] for event in events)
    assert seen == sorted(jobs)
    assert read_relay_jobs(daemon, OWNER, MACHINE, cursor, 1) == ([], cursor)


async def test_events_require_signatures_and_skip_polling_until_subscription_is_ready(
    make_daemon,
    cfg,
    clock,
    handoff,
    monkeypatch,
):
    cfg.webhook_receiver = WebhookReceiverConfig(
        enabled=True, public_url="https://tp.example"
    )
    daemon = make_daemon(in_memory={"ci": object()})
    started, release = asyncio.Event(), asyncio.Event()
    unsubscribed = []
    monkeypatch.setattr(daemon.upstream, "client", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        events_adapter, "delivery_modes", AsyncMock(return_value=["webhook"])
    )

    async def subscribe(*_):
        started.set()
        await release.wait()
        return SimpleNamespace(
            id="subscription", cursor="0", refresh_before=clock.now() + 3600
        )

    async def unsubscribe(*args):
        unsubscribed.append(args[-1])

    monkeypatch.setattr(events_adapter, "subscribe_webhook", subscribe)
    monkeypatch.setattr(events_adapter, "unsubscribe_webhook", unsubscribe)
    task = asyncio.create_task(
        daemon.park(
            handoff, {"kind": "event", "server": "ci", "name": "build.finished"}
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        (pending,) = daemon.store.list()
        assert pending.status == models.INITIALIZING
        clock.advance(60)
        assert await daemon.tick() == 0
        token = pending.webhook_token
        verify = b'{"type": "verification", "challenge": "nonce"}'
        event = json.dumps(
            {"eventId": "1", "name": "build.finished", "data": {"ok": True}}
        ).encode()

        async def signed(body):
            headers = stdwebhooks.signed_headers(
                pending.webhook_secret, "test-msg", body
            )
            return await _post(daemon, token, body, headers=headers)

        assert await signed(verify) == (200, {"challenge": "nonce"})
        assert (await signed(event))[0] == 503
        release.set()
        assert (await task)["status"] == models.WAITING
        assert (await _post(daemon, token, event))[0] == 401
        assert daemon.store.get(pending.id).status == models.WAITING
        assert (await signed(event))[0] == 200
        await daemon.watcher.drain(timeout=2)
        assert daemon.store.get(pending.id).status == models.DONE
        assert unsubscribed == [pending.check_args["webhook_url"]]
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("cancel_request", [False, True])
async def test_cancel_event_subscription_during_initialization(
    make_daemon, cfg, handoff, monkeypatch, cancel_request
):
    cfg.webhook_receiver = WebhookReceiverConfig(
        enabled=True, public_url="https://tp.example"
    )
    daemon = make_daemon(in_memory={"ci": object()})
    started, release = asyncio.Event(), asyncio.Event()
    unsubscribed = []
    monkeypatch.setattr(daemon.upstream, "client", AsyncMock(return_value=object()))
    monkeypatch.setattr(
        events_adapter, "delivery_modes", AsyncMock(return_value=["webhook"])
    )

    async def subscribe(*_):
        started.set()
        await release.wait()
        return SimpleNamespace(id="subscription", cursor="0", refresh_before=None)

    async def unsubscribe(*args):
        unsubscribed.append(args[-1])

    monkeypatch.setattr(events_adapter, "subscribe_webhook", subscribe)
    monkeypatch.setattr(events_adapter, "unsubscribe_webhook", unsubscribe)
    task = asyncio.create_task(
        daemon.park(
            handoff, {"kind": "event", "server": "ci", "name": "build.finished"}
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        (pending,) = daemon.store.list()
        if cancel_request:
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert daemon.store.get(pending.id) is None
            assert (
                unsubscribed == []
            )  # cleanup waits for the upstream grant, not the request
            release.set()
        else:
            assert (await daemon.cancel(pending.id))["status"] == models.CANCELLED
            release.set()
            with pytest.raises(ValueError, match="cancelled or deleted"):
                await task
            assert daemon.store.get(pending.id).status == models.CANCELLED
        await daemon._stop_event_setups()
        await daemon.watcher.drain(timeout=2)
        assert unsubscribed == [pending.check_args["webhook_url"]]
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await daemon._stop_event_setups()


async def test_legacy_signed_completion_takes_outcome_from_body(make_daemon, handoff):
    daemon = make_daemon()
    secret = "local-test-secret"
    park = await daemon.park(handoff, {"kind": "webhook"})
    body = b'{"status":"done","result":"ready"}'
    assert (
        await _post(
            daemon,
            park["webhook_token"],
            body,
            secret=secret,
            signature=sign(secret, body),
            query="outcome=failed",
        )
    )[0] == 200
    await daemon.watcher.drain(timeout=2)
    assert daemon.store.get(park["parked_id"]).status == models.DONE
