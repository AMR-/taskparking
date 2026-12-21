import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest

from taskparking import events_adapter, models, tasks_adapter
from taskparking.config import HostedConfig, UpstreamSpec, load_config
from taskparking.hosted import rpc_dispatch
from taskparking.identity import Identity
from taskparking.relay_events import read_relay_jobs
from taskparking.upstream import ToolSubmission

OWNER = Identity("company", "alex", source="oidc")
HOUR = 3600


@pytest.fixture
def hosted_upstream(cfg):
    cfg.hosted.ticket_upstreams = ["exp"]
    cfg.hosted.max_park_hours = 1
    cfg.upstreams["exp"] = UpstreamSpec("exp", url="https://unused.example/mcp")


def test_hosted_limit_config(tmp_path):
    p = tmp_path / "hosted.toml"
    p.write_text("[hosted]\nmax_park_hours = 72\nmax_wake_targets = 0\n")
    cfg = load_config(p)
    assert (cfg.hosted.max_park_hours, cfg.hosted.max_wake_targets) == (72, 0)
    assert HostedConfig().max_park_hours is HostedConfig().max_wake_targets is None
    for fields in ({"max_park_hours": 0}, {"max_park_hours": 1.5}, {"max_wake_targets": -1},
                   {"max_wake_targets": True}):
        with pytest.raises(ValueError, match=r"\[hosted\].max_"):
            HostedConfig(**fields)


async def test_hosted_expiry_defaults_overrides_and_timer_boundary(make_daemon, cfg, clock, handoff):
    d = make_daemon()
    cfg.hosted.max_park_hours = 2
    cfg.daemon.default_expiry_hours = 4
    now = clock.now()

    async def park(identity=OWNER, hours=None, wait_on=None):
        out = await d.park(handoff, wait_on or {"kind": "webhook"}, expires_in_hours=hours, identity=identity)
        return d.store.get(out["parked_id"])

    assert (await park()).expires_at == now + 2 * HOUR
    assert (await park(identity=None)).expires_at == now + 4 * HOUR
    cfg.daemon.default_expiry_hours = 1
    assert (await park()).expires_at == now + HOUR
    assert (await park(hours=2)).expires_at == now + 2 * HOUR
    cfg.daemon.default_expiry_hours = 0
    assert (await park(hours=0)).expires_at == now + 2 * HOUR
    assert (await park(identity=None)).expires_at is None
    d.store.create_user("company", "alex", None, now, max_park_hours=3)
    cfg.daemon.default_expiry_hours = float("inf")
    assert (await park()).expires_at == now + 3 * HOUR
    for hours in (float("inf"), float("nan"), -1, 3.01, True, 10**400):
        with pytest.raises(ValueError, match="expires_in_hours"):
            await park(hours=hours)
    for when in (3 * HOUR + 1, float("inf"), float("-inf"), float("nan"), 10**400):
        with pytest.raises(ValueError, match="timer wake"):
            await park(wait_on={"kind": "timer", "in_seconds": when})
    timer = await park(wait_on={"kind": "timer", "in_seconds": 3 * HOUR})
    assert timer.expires_at == timer.wake_at == now + 3 * HOUR
    clock.advance(3 * HOUR + 1)  # scheduler tick can follow a timer exactly at the cap
    await d.tick()
    assert d.store.get(timer.id).status == models.DONE


async def test_late_webhook_cannot_beat_expiry_tick(make_daemon, cfg, clock, handoff):
    d = make_daemon()
    cfg.hosted.max_park_hours = 1
    capped = await d.park(handoff, {"kind": "webhook"}, identity=OWNER)
    cfg.hosted.max_park_hours = None
    legacy = await d.park(handoff, {"kind": "webhook"}, expires_in_hours=1, identity=OWNER)
    clock.advance(HOUR)
    for reply, completed, status in ((capped, False, models.EXPIRED), (legacy, True, models.DONE)):
        delivered = await d.deliver_webhook(reply["webhook_token"], {"result": "too late"})
        assert delivered["completed"] is completed
        assert d.store.get(reply["parked_id"]).status == status


async def test_hosted_call_result_finishing_after_deadline_is_not_accepted(make_daemon, clock, handoff,
                                                                      monkeypatch, hosted_upstream):
    d = make_daemon()
    start = clock.now()

    async def late_result():
        clock.advance(HOUR)
        return {"result": "too late"}

    handle = AsyncMock()
    handle.task_id = "exp-1"
    handle.wait.return_value = tasks_adapter.WORKING
    handle.status.return_value = {"status": tasks_adapter.COMPLETED, "ttl_ms": 4 * HOUR * 1000}
    handle.result.side_effect = late_result
    monkeypatch.setattr(d.upstream, "submit_tool", AsyncMock(return_value=ToolSubmission(task=handle)))
    code, response = await rpc_dispatch(d, OWNER, {"method": "call", "params": {
        "server": "exp", "tool": "run", "handoff": handoff, "inline_wait_s": 0,
    }})
    assert code == 200 and response["result"]["parked"]
    pid = response["result"]["parked_id"]
    assert d.store.get(pid).expires_at == start + HOUR
    clock.advance(10)
    assert await d.tick() == 1
    assert d.store.get(pid).status == models.EXPIRED
    assert d.store.get(pid).result["kind"] == "expired"
    assert pid not in d.watcher.handles


async def test_unresponsive_upstream_poll_is_bounded_by_park_expiry(make_daemon, clock, handoff, monkeypatch,
                                                                   hosted_upstream):
    d = make_daemon()
    loop = asyncio.get_running_loop()
    base = clock.now() - loop.time()
    monkeypatch.setattr(clock, "now", lambda: base + loop.time())
    out = await d.park(handoff, {"kind": "task", "server": "exp", "task_id": "exp-1"}, identity=OWNER)
    pid = out["parked_id"]
    started = asyncio.Event()

    async def hang():
        started.set()
        await asyncio.Future()

    d.watcher.handles[pid] = AsyncMock(status=AsyncMock(side_effect=hang))
    now = clock.now()
    d.store.set_fields(pid, expires_at=now + 0.1, next_poll_at=now)
    assert await asyncio.wait_for(d.tick(), timeout=1) == 1
    assert started.is_set()
    assert d.store.get(pid).status == models.EXPIRED


@pytest.mark.parametrize("claimed", [False, True])
async def test_deferred_task_input_cannot_keep_a_capped_park_open(make_daemon, clock, handoff, claimed,
                                                                  hosted_upstream):
    d = make_daemon()
    out = await d.park(handoff, {"kind": "task", "server": "exp", "task_id": "exp-1"},
                       waker="relay", origin={"machine": "laptop", "agent": "claude"}, identity=OWNER)
    pid = out["parked_id"]
    handle = AsyncMock()
    handle.status.return_value = {"status": tasks_adapter.INPUT_REQUIRED, "input_requests": {"confirm": {}}}
    d.watcher.handles[pid] = handle
    clock.advance(10)
    assert await d.tick() == 1
    assert d.store.get(pid).status == models.WAKING
    job = d.store.open_relay_job(pid)
    if claimed:
        assert d.store.claim_relay_jobs("company", "alex", "laptop", clock.now(), 60)[0]["id"] == job["id"]
    else:
        hints, _ = read_relay_jobs(d, OWNER, "laptop", repr(clock.now()))
        assert [hint["event_id"] for hint in hints] == [job["id"]]
    clock.advance(HOUR)
    assert not d.store.claim_relay_jobs("company", "alex", "laptop", clock.now(), 60)
    assert not read_relay_jobs(d, OWNER, "laptop", repr(job["created_at"]))[0]
    if claimed:
        settled = await d.relay_done(job["id"], True, identity=OWNER)
        assert settled["park_updated"]
        assert await d.relay_done(job["id"], True, identity=OWNER) == settled
    else:
        assert await d.tick() == 1
    assert d.store.get(pid).status == models.EXPIRED
    assert d.store.open_relay_job(pid) is None
    assert d.store.count_open("company", "alex") == 0
    assert pid not in d.watcher.handles


async def test_relay_can_deliver_a_result_obtained_before_expiry(make_daemon, cfg, clock, handoff):
    d = make_daemon()
    cfg.hosted.max_park_hours = 1
    out = await d.park(handoff, {"kind": "webhook"}, waker="relay",
                       origin={"machine": "laptop", "agent": "claude"}, identity=OWNER)
    assert (await d.deliver_webhook(out["webhook_token"], {"ok": True}))["completed"]
    clock.advance(HOUR)
    job, = d.store.claim_relay_jobs("company", "alex", "laptop", clock.now(), 60)
    assert (await d.relay_done(job["id"], True, identity=OWNER))["park_updated"]
    assert d.store.get(out["parked_id"]).status == models.DONE


async def test_answer_that_crosses_deadline_cannot_reopen_task_park(make_daemon, clock, handoff, monkeypatch,
                                                                   hosted_upstream):
    d = make_daemon()
    out = await d.park(handoff, {"kind": "task", "server": "exp", "task_id": "exp-1"}, identity=OWNER)
    pid = out["parked_id"]
    d.store.set_fields(pid, status=models.INPUT_REQUIRED)

    @asynccontextmanager
    async def operation(route):
        assert route.scope == "hosted"
        yield object()

    async def slow_answer():
        assert d.store.get(pid).status == models.ANSWERING
        clock.advance(HOUR)

    monkeypatch.setattr(d.upstream, "operation", operation)
    monkeypatch.setattr(tasks_adapter, "prepare_answer", lambda *_: slow_answer)
    with pytest.raises(ValueError, match="has expired"):
        await d.answer(pid, {"confirm": {}}, identity=OWNER)
    assert d.store.get(pid).status == models.EXPIRED


async def test_task_ttl_can_only_shorten_account_deadline(make_daemon, clock, handoff, hosted_upstream):
    d = make_daemon()
    start = clock.now()
    out = await d.park(handoff, {"kind": "task", "server": "exp", "task_id": "exp-1"}, identity=OWNER)
    pid = out["parked_id"]
    handle = AsyncMock()
    d.watcher.handles[pid] = handle
    for ttl, deadline in ((2 * HOUR, HOUR), (60, 60), (120, 60)):
        handle.status.return_value = {"status": tasks_adapter.WORKING, "ttl_ms": ttl * 1000}
        clock.advance(10)
        assert await d.tick() == 0
        assert d.store.get(pid).expires_at == start + deadline
    clock.advance(30)
    assert await d.tick() == 1
    assert "ttlMs" in d.store.get(pid).result["reason"]


async def test_event_initialization_cannot_publish_after_deadline(make_daemon, clock, handoff, monkeypatch,
                                                                hosted_upstream):
    d = make_daemon()

    @asynccontextmanager
    async def operation(route):
        yield object()

    async def late_poll(*_):
        assert d.store.count_by_status(models.INITIALIZING) == 1
        clock.advance(HOUR)
        return events_adapter.PollResult([], "from-now")

    monkeypatch.setattr(d.upstream, "operation", operation)
    monkeypatch.setattr(events_adapter, "delivery_modes", AsyncMock(return_value=["poll"]))
    monkeypatch.setattr(events_adapter, "poll", late_poll)
    with pytest.raises(ValueError, match="park expired"):
        await d.park(handoff, {"kind": "event", "server": "exp", "name": "done"}, identity=OWNER)
    assert d.store.count_open("company", "alex") == 0
