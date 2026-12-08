"""input_required round trip with a fake task handle (no fastmcp needed):
task asks -> agent woken -> answer() -> task resumes -> agent woken again with the result."""

import pytest
import tasksfake
from taskparking import models
from taskparking.tasks_adapter import normalize_responses


class _Status:
    def __init__(self, status, input_requests=None):
        self.status = status
        self.status_message = None
        self.input_requests = input_requests


class FakeHandle:
    def __init__(self):
        self.task_id = "T-fake"
        self.state = "working"
        self.updates = []

    async def status(self):
        if self.state == "input_required":
            return _Status("input_required", {"seed_ok": {"message": "proceed with seed=42?"}})
        return _Status(self.state)

    async def result(self):
        return {"value": 0.42}

    async def cancel(self):
        self.state = "cancelled"


async def test_input_required_round_trip(make_daemon, fake_waker, handoff, origin, monkeypatch):
    d = make_daemon()
    out = await d.park(handoff, {"kind": "task", "server": "exp", "task_id": "T-fake", "poll_interval_s": 1}, origin=origin)
    pid = out["parked_id"]
    h = FakeHandle()
    d.watcher.handles[pid] = h
    session = tasksfake.FakeSession(tasksfake.Status("working"))  # answer() sends tasks/update on the upstream

    def on_update(responses):
        h.updates.append(responses)
        h.state = "working"

    session.on_update = on_update
    tasksfake.install(monkeypatch, d, session)

    d.clock.advance(2)
    assert await d.tick() == 0  # working

    h.state = "input_required"
    d.clock.advance(2)
    assert await d.tick() == 1
    p = d.store.get(pid)
    assert p.status == models.INPUT_REQUIRED
    assert p.result["kind"] == "input_required" and "seed_ok" in p.result["input_requests"]
    assert fake_waker.calls[-1]["outcome"] == models.INPUT_REQUIRED
    assert pid in d.watcher.handles  # handle kept
    r = await d.resume(pid)
    assert "answer(" in r["hint"]
    w = await d.wait(pid, max_seconds=1)
    assert w["still_waiting"] is False and w["status"] == models.INPUT_REQUIRED

    # the resumed agent answers
    res = await d.answer(pid, {"seed_ok": {"proceed": True}})
    assert res["status"] == models.WAITING
    assert h.updates == [{"seed_ok": {"action": "accept", "content": {"proceed": True}}}]
    assert session.methods() == ["tasks/update"]
    assert d.store.get(pid).status == models.WAITING and d.store.get(pid).result is None

    d.clock.advance(2)
    assert await d.tick() == 0  # working again
    h.state = "completed"
    d.clock.advance(2)
    assert await d.tick() == 1
    p = d.store.get(pid)
    assert p.status == models.DONE and p.result == {"value": 0.42}
    assert [c["outcome"] for c in fake_waker.calls] == [models.INPUT_REQUIRED, models.DONE]
    assert pid not in d.watcher.handles


async def test_answer_rejects_wrong_state(make_daemon, handoff, origin):
    d = make_daemon()
    out = await d.park(handoff, {"kind": "timer", "in_seconds": 10}, origin=origin)
    with pytest.raises(RuntimeError, match="not input_required"):
        await d.answer(out["parked_id"], {"x": {}})
    with pytest.raises(KeyError):
        await d.answer("P-nope", {})


def test_normalize_responses():
    assert normalize_responses({"a": {"action": "decline"}}) == {"a": {"action": "decline"}}
    assert normalize_responses({"a": {"proceed": True}}) == {"a": {"action": "accept", "content": {"proceed": True}}}
    assert normalize_responses({"a": "yes"}) == {"a": {"action": "accept", "content": {"value": "yes"}}}
