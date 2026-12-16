"""Timer parks, expiry, the double-wake rule, wake_failed/retry. No fastmcp needed."""

import asyncio
import shlex
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from mcp.types import CallToolResult

from taskparking import models
from taskparking.wakers.command import CommandWaker
from taskparking.wakers.fake import FakeWaker


async def test_timer_park_wakes_once(make_daemon, clock, fake_waker, handoff, origin):
    d = make_daemon()
    out = await d.park(handoff, {"kind": "timer", "in_seconds": 3600}, origin=origin)
    pid = out["parked_id"]
    assert out["status"] == models.WAITING and out["warnings"] == []

    assert await d.tick() == 0
    clock.advance(3599)
    assert await d.tick() == 0
    clock.advance(2)
    assert await d.tick() == 1
    assert await d.tick() == 0  # not again

    p = d.store.get(pid)
    assert p.status == models.DONE and p.woken_at is not None
    assert len(fake_waker.calls) == 1
    assert fake_waker.calls[0]["parked_id"] == pid and "resume" in fake_waker.calls[0]["prompt"]

    r = await d.resume(pid)
    assert r["result"]["kind"] == "timer" and r["handoff"] == handoff


async def test_timer_at_iso_and_expiry_after_wake_time(make_daemon, clock, handoff, origin):
    d = make_daemon()
    import datetime as dt
    at = dt.datetime.fromtimestamp(clock.now() + 60, tz=dt.timezone.utc).isoformat()
    out = await d.park(handoff, {"kind": "timer", "at": at}, origin=origin, expires_in_hours=0.001)
    p = d.store.get(out["parked_id"])
    assert p.wake_at == pytest.approx(clock.now() + 60, abs=1)
    assert p.expires_at > p.wake_at  # expiry pushed past wake time


async def test_expiry_wakes_with_expired_status(make_daemon, clock, fake_waker, handoff, origin):
    d = make_daemon()
    # a webhook park that nobody ever delivers; it polls hourly, and expiry is checked on each poll
    out = await d.park(handoff, {"kind": "webhook"}, origin=origin, expires_in_hours=1)
    clock.advance(3601)
    assert await d.tick() == 1
    assert d.store.get(out["parked_id"]).status == models.EXPIRED
    assert fake_waker.calls[0]["outcome"] == models.EXPIRED


async def test_concurrent_ticks_wake_exactly_once(make_daemon, clock, registry, handoff, origin):
    """The waker awaits, so the three ticks genuinely interleave between claim and finish."""

    class SlowWaker(FakeWaker):
        async def fire(self, ctx):
            await asyncio.sleep(0.05)
            return await super().fire(ctx)

    slow = SlowWaker()
    registry.register(slow)  # replaces "fake"
    d = make_daemon()
    for _ in range(3):
        await d.park(handoff, {"kind": "timer", "in_seconds": 1}, origin=origin)
    clock.advance(5)
    results = await asyncio.gather(d.tick(), d.tick(), d.tick())
    assert sum(results) == 3
    assert len(slow.calls) == 3 and len({c["parked_id"] for c in slow.calls}) == 3


async def test_waker_failure_keeps_result_and_can_retry(make_daemon, clock, registry, handoff, origin):
    failing = FakeWaker(fail=True)
    failing.name = "fake"  # replace the registry's fake waker with a failing one
    registry.register(failing)
    d = make_daemon()
    out = await d.park(handoff, {"kind": "timer", "in_seconds": 1}, origin=origin)
    clock.advance(5)
    await d.tick()
    p = d.store.get(out["parked_id"])
    assert p.status == models.WAKE_FAILED and p.result["kind"] == "timer" and "fake waker" in p.last_error
    r = await d.resume(out["parked_id"])
    assert r["result"]["kind"] == "timer" and "waker failed" in r["hint"]

    failing.fail = False
    rep = await d.retry_wake(out["parked_id"])
    assert rep["ok"] is True
    assert d.store.get(out["parked_id"]).status == models.DONE


@pytest.mark.parametrize(("exit_code", "error"), [(0, None), (7, "exited 7"), (None, "timed out")])
async def test_local_command_wake_tracks_exit(make_daemon, clock, registry, handoff, origin,
                                              tmp_path, exit_code, error):
    gate = tmp_path / "finish"
    script = ("import sys,time; from pathlib import Path\n"
              "while not Path(sys.argv[1]).exists(): time.sleep(0.01)\n"
              "sys.exit(int(sys.argv[2]))")
    template = shlex.join([sys.executable, "-c", script, str(gate), str(exit_code or 0)])
    registry.register(CommandWaker({"claude": template, "grace_seconds": 0,
                                    "timeout_seconds": 0.25 if exit_code is None else 5}))
    d = make_daemon()
    out = await d.park(handoff, {"kind": "timer", "in_seconds": 1},
                       origin={**origin, "cwd": str(tmp_path)}, waker="command")
    other = await d.park(handoff, {"kind": "timer", "in_seconds": 2})
    clock.advance(3)
    await d.tick()
    pid = out["parked_id"]
    try:
        assert d.store.get(other["parked_id"]).status == models.DONE
        assert (await d.resume(pid))["status"] == models.WAKING
        if exit_code is not None:
            gate.touch()
        resumed = await d.wait(pid, max_seconds=4)
        assert resumed["result"]["kind"] == "timer"
        if error:
            assert resumed["status"] == models.WAKE_FAILED and error in resumed["last_error"]
        else:
            assert resumed["status"] == models.DONE and resumed["woken_at"] is not None
    finally:
        await d.watcher.stop_commands()


async def test_cancel_and_list(make_daemon, clock, handoff, origin):
    d = make_daemon()
    a = await d.park(handoff, {"kind": "timer", "in_seconds": 100}, origin=origin)
    b = await d.park(handoff, {"kind": "timer", "in_seconds": 100}, origin=origin)
    await d.cancel(a["parked_id"])
    assert d.store.get(a["parked_id"]).status == models.CANCELLED
    waiting = await d.list(status=models.WAITING)
    assert [x["parked_id"] for x in waiting] == [b["parked_id"]]
    assert (await d.ping())["waiting"] == 1
    clock.advance(1000)
    assert await d.tick() == 1  # cancelled one is not woken


async def test_cancel_claims_park_before_waiting_on_upstream(make_daemon, handoff, monkeypatch):
    d = make_daemon(in_memory={"slow": object()})
    out = await d.park(handoff, {"kind": "task", "server": "slow", "task_id": "task-1"})
    attempted = []

    async def cancel_upstream(parked, *, forget):
        attempted.append((parked.id, parked.status, forget))
        # A concurrent watcher must lose its wake claim while upstream cancellation runs.
        completed = await d.watcher.complete(parked, models.DONE, {"finished": True})
        assert not completed

    monkeypatch.setattr(d.watcher, "cancel_upstream_task", cancel_upstream)
    cancelled = await d.cancel(out["parked_id"])
    assert cancelled["status"] == models.CANCELLED
    assert attempted == [(out["parked_id"], models.WAITING, True)]


async def test_temporary_upstream_connection_failure_is_retried(make_daemon, clock, handoff, monkeypatch):
    client = SimpleNamespace(
        __aenter__=AsyncMock(side_effect=[ConnectionRefusedError("listener restarting"), None]),
        call_tool_mcp=AsyncMock(return_value=CallToolResult(
            content=[], structuredContent={"status": "done", "result": {"ready": True}},
        )),
    )
    monkeypatch.setattr("taskparking.upstream._make_client", lambda _: client)
    d = make_daemon(in_memory={"test": object()})
    out = await d.park(handoff, {"kind": "ticket", "server": "test", "tool": "check_ticket",
                                "poll_interval_s": 1})
    pid = out["parked_id"]
    clock.advance(1)
    assert await d.tick() == 0
    assert d.store.get(pid).status == models.WAITING
    assert "ConnectionRefusedError" in d.store.get(pid).last_error
    clock.advance(2)
    assert await d.tick() == 1
    assert (await d.resume(pid))["result"] == {"ready": True}


async def test_webhook_park_completes_on_delivery(make_daemon, clock, fake_waker, handoff, origin):
    d = make_daemon()
    out = await d.park(handoff, {"kind": "webhook"}, origin=origin)
    token = out["webhook_token"]
    assert await d.tick() == 0
    res = await d.deliver_webhook(token, {"answer": "yes"})
    assert res["completed"] is True
    assert d.store.get(out["parked_id"]).result == {"answer": "yes"}
    with pytest.raises(KeyError):
        await d.deliver_webhook("bogus", {})


async def test_park_validation_errors(make_daemon, handoff, origin):
    d = make_daemon()
    with pytest.raises(ValueError):
        await d.park(handoff, {"kind": "nope"}, origin=origin)
    with pytest.raises(ValueError):
        await d.park(handoff, {"kind": "ticket", "server": "unknown-server", "tool": "check"}, origin=origin)
    with pytest.raises(KeyError):
        await d.park(handoff, {"kind": "timer", "in_seconds": 1}, origin=origin, waker="nonexistent")
