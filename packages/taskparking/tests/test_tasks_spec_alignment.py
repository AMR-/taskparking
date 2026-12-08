"""Alignment with the official Tasks extension (SEP-2663):
  - polls respect the server's pollIntervalMs;
  - a park never outwaits the task's ttlMs (servers may discard tasks after it);
  - a task id is a durable handle: after a restart we resume polling it with tasks/get, and can
    still answer (tasks/update) and cancel (tasks/cancel) it.
No FastMCP needed: fake handles and tasksfake stand in for the upstream; the last test checks
the real fastmcp_tasks request models when they're installed."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
import tasksfake
from taskparking import models, tasks_adapter
from taskparking.tasks_adapter import timing_hints, tool_result_value
from taskparking.upstream import UpstreamToolError
from tasksfake import FakeSession


def test_timing_hints_all_spellings():
    created = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc).timestamp()
    assert timing_hints({"pollIntervalMs": 30000, "ttlMs": 600000, "createdAt": "2026-12-08T10:00:00Z"}) == \
        (30.0, 600.0, created)
    assert timing_hints({"poll_interval_ms": 1500, "ttl_ms": None}) == (1.5, None, None)
    assert timing_hints({"ttlMs": 0, "pollIntervalMs": -5}) == (None, None, None)
    assert timing_hints(object()) == (None, None, None)


def test_tool_result_value_reads_inline_results():
    assert tool_result_value({"structuredContent": {"result": 42}, "content": []}) == 42
    assert tool_result_value({"structuredContent": {"a": 1}}) == {"a": 1}
    assert tool_result_value({"content": [{"type": "text", "text": "hi"}]}) == "hi"
    with pytest.raises(UpstreamToolError, match="boom"):
        tool_result_value({"isError": True, "content": [{"type": "text", "text": "boom"}]})


class Status:
    def __init__(self, status, **kw):
        self.status = status
        self.status_message = None
        for k, v in kw.items():
            setattr(self, k, v)


class Handle:
    task_id = "task-1"

    def __init__(self, *statuses):
        self.statuses = list(statuses)

    async def status(self):
        return self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]

    async def result(self):
        return {"value": 1}

    async def cancel(self):
        pass


async def _task_park(d, handoff, origin, handle):
    out = await d.park(handoff, {"kind": "task", "server": "up", "task_id": "task-1"}, origin=origin)
    d.watcher.handles[out["parked_id"]] = handle
    return out["parked_id"]


async def test_poll_respects_server_poll_interval(make_daemon, clock, handoff, origin):
    d = make_daemon()
    pid = await _task_park(d, handoff, origin, Handle(Status("working", poll_interval_ms=30000)))
    clock.advance(10)
    await d.tick()
    p = d.store.get(pid)
    assert p.next_poll_at == pytest.approx(clock.now() + 30)  # not the park's own 5 s
    pid2 = await _task_park(d, handoff, origin, Handle(Status("working", poll_interval_ms=100)))
    clock.advance(10)
    await d.tick()
    p2 = d.store.get(pid2)
    assert p2.next_poll_at == pytest.approx(clock.now() + p2.poll_interval_s)  # never faster than our own


async def test_park_never_outwaits_the_task_ttl(make_daemon, clock, handoff, origin):
    d = make_daemon()
    created = clock.now()
    pid = await _task_park(d, handoff, origin, Handle(Status("working", ttl_ms=120_000, created_at=created)))
    assert d.store.get(pid).expires_at > created + 3600  # the default expiry is much longer
    clock.advance(10)
    await d.tick()
    p = d.store.get(pid)
    assert p.expires_at == pytest.approx(created + 120)
    assert p.check_args["task_ttl_s"] == 120
    clock.advance(200)
    await d.tick()
    p = d.store.get(pid)
    assert p.status != models.WAITING and p.outcome == models.EXPIRED
    assert "ttlMs" in p.result["reason"]
    # a longer task lifetime never extends the park
    pid2 = await _task_park(d, handoff, origin, Handle(Status("working", ttl_ms=10**12)))
    before = d.store.get(pid2).expires_at
    clock.advance(10)
    await d.tick()
    assert d.store.get(pid2).expires_at == before


async def test_restart_resumes_polling_by_task_id(make_daemon, clock, fake_waker, handoff, origin, monkeypatch):
    d = make_daemon()
    out = await d.park(handoff, {"kind": "task", "server": "up", "task_id": "task-1"}, origin=origin)
    pid = out["parked_id"]
    assert pid not in d.watcher.handles  # as after a daemon restart
    session = FakeSession(
        tasksfake.Status("working", poll_interval_ms=30000),
        tasksfake.Status("completed", result={"content": [], "structuredContent": {"result": 42}}),
    )
    tasksfake.install(monkeypatch, d, session)
    clock.advance(10)
    assert await d.tick() == 0
    assert isinstance(d.watcher.handles[pid], tasks_adapter.TaskRef)
    assert d.store.get(pid).next_poll_at == pytest.approx(clock.now() + 30)
    clock.advance(31)
    assert await d.tick() == 1
    p = d.store.get(pid)
    assert p.status == models.DONE and p.result == 42
    assert session.sent == [("tasks/get", {"taskId": "task-1"})] * 2  # the inline result: no extra request
    assert fake_waker.calls[0]["parked_id"] == pid


async def test_restart_task_error_result_fails_the_park(make_daemon, clock, handoff, origin, monkeypatch):
    d = make_daemon()
    out = await d.park(handoff, {"kind": "task", "server": "up", "task_id": "task-1"}, origin=origin)
    tasksfake.install(monkeypatch, d, FakeSession(tasksfake.Status(
        "completed", result={"isError": True, "content": [{"type": "text", "text": "detector saturated"}]})))
    clock.advance(10)
    await d.tick()
    p = d.store.get(out["parked_id"])
    assert p.outcome == models.FAILED and "detector saturated" in p.result["message"]


async def test_restart_then_input_required_answer_and_cancel(make_daemon, clock, handoff, origin, monkeypatch):
    d = make_daemon()
    out = await d.park(handoff, {"kind": "task", "server": "up", "task_id": "task-1"}, origin=origin)
    pid = out["parked_id"]
    session = FakeSession(tasksfake.Status("input_required", input_requests={"ok": {"method": "elicitation/create"}}),
                          tasksfake.Status("working"))
    tasksfake.install(monkeypatch, d, session)
    clock.advance(10)
    await d.tick()
    assert d.store.get(pid).status == models.INPUT_REQUIRED
    d.watcher.handles.clear()  # a second restart while the agent is answering
    await d.answer(pid, {"ok": {"proceed": True}})
    assert session.sent[-1] == ("tasks/update", {"taskId": "task-1", "inputResponses": {
        "ok": {"action": "accept", "content": {"proceed": True}}}})
    assert d.store.get(pid).status == models.WAITING
    d.watcher.handles.clear()
    await d.cancel(pid)  # no in-process handle: cancelled upstream by task id
    assert session.sent[-1] == ("tasks/cancel", {"taskId": "task-1"})
    assert d.store.get(pid).status == models.CANCELLED


async def test_reattach_without_fastmcp_tasks_fails_clearly(make_daemon, clock, handoff, origin, monkeypatch):
    d = make_daemon()
    out = await d.park(handoff, {"kind": "task", "server": "up", "task_id": "task-1"}, origin=origin)
    tasksfake.install(monkeypatch, d, FakeSession(tasksfake.Status("working")))

    def missing():
        raise ImportError("No module named 'fastmcp_tasks'")

    monkeypatch.setattr(tasks_adapter, "_wire", missing)
    clock.advance(10)
    await d.tick()
    p = d.store.get(out["parked_id"])
    assert p.outcome == models.FAILED and p.result["kind"] == "reattach_unsupported"
    assert "fastmcp-tasks is not installed" in p.result["error"]
    with pytest.raises(tasks_adapter.AnswerUnsupported):
        await tasks_adapter.answer(object(), "task-1", {"ok": {}})


def test_requests_match_the_spec_wire_format():
    """The real fastmcp_tasks request models, as sent: SEP-2663 method and param names."""
    pytest.importorskip("fastmcp_tasks")
    cm, _ = tasks_adapter._wire()

    def dump(r):
        return r.model_dump(by_alias=True, mode="json", exclude_none=True)

    assert dump(cm.GetTaskRequest(params=cm.GetTaskRequestParams(task_id="t1"))) == \
        {"method": "tasks/get", "params": {"taskId": "t1"}}
    assert dump(cm.CancelTaskRequest(params=cm.CancelTaskRequestParams(task_id="t1"))) == \
        {"method": "tasks/cancel", "params": {"taskId": "t1"}}
    ans = {"ok": {"action": "accept", "content": {"proceed": True}}}
    assert dump(cm.UpdateTaskRequest(params=cm.UpdateTaskRequestParams(task_id="t1", input_responses=ans))) == \
        {"method": "tasks/update", "params": {"taskId": "t1", "inputResponses": ans}}
    st = cm.ClientGetTaskResult.model_validate(
        {"resultType": "complete", "taskId": "t1", "status": "completed", "createdAt": "2026-12-08T10:00:00Z",
         "lastUpdatedAt": "2026-12-08T10:01:00Z", "pollIntervalMs": 5000, "ttlMs": 60000,
         "result": {"content": [], "structuredContent": {"result": 42}}}, by_name=False)
    assert timing_hints(st)[:2] == (5.0, 60.0)
    assert tool_result_value(st.result) == 42
