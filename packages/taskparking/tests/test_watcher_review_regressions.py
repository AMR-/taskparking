import asyncio
import json
from datetime import date
from types import SimpleNamespace

import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from mcp.shared.exceptions import MCPError
from mcp_types import CONNECTION_CLOSED

from taskparking import events_adapter, models, stdwebhooks, upstream
from taskparking.store import Store
from taskparking.webhook_receiver import process_delivery


async def input_park(daemon, handoff):
    p = await daemon.park(handoff, {"kind": "task", "server": "work", "task_id": "job"})
    pid = p["parked_id"]
    assert daemon.store.transition(
        pid, models.WAITING, models.INPUT_REQUIRED,
        outcome=models.INPUT_REQUIRED, wake_attempt="input-round", result={"input_requests": {"q": {}}},
    )
    return pid


async def test_two_answers_send_only_one_update(make_daemon, handoff, monkeypatch):
    d = make_daemon()
    pid = await input_park(d, handoff)
    entered, finish = asyncio.Event(), asyncio.Event()
    updates = []

    async def send(request, result_type):
        updates.append(request.model_dump(by_alias=True, exclude_none=True))
        entered.set()
        await finish.wait()
        return result_type()

    async def client(route):
        return SimpleNamespace(session=SimpleNamespace(send_request=send))

    monkeypatch.setattr(d.upstream, "client", client)
    first = asyncio.create_task(d.answer(pid, {"q": {"value": "a"}}))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert d.store.get(pid).status == models.ANSWERING
        assert (await d.answer(pid, {"q": {"value": "b"}}))["status"] == models.ANSWERING
        assert (await d.resume(pid))["status"] == models.ANSWERING
        assert (await d.cancel(pid))["status"] == models.ANSWERING
    finally:
        finish.set()
        outcome = await first
    assert outcome["status"] == models.WAITING
    assert updates == [{
        "method": "tasks/update",
        "params": {"taskId": "job", "inputResponses": {"q": {"action": "accept", "content": {"value": "a"}}}},
    }]


@pytest.mark.parametrize("interrupt", ["lost_ack", "cancelled"])
async def test_unacknowledged_answer_is_never_replayed(make_daemon, handoff, monkeypatch, interrupt):
    d = make_daemon()
    pid = await input_park(d, handoff)
    entered = asyncio.Event()
    updates = []

    async def send(request, _result_type):
        updates.append(request.method)
        entered.set()
        if interrupt == "cancelled":
            await asyncio.Future()
        raise ConnectionResetError("lost reply")

    async def client(route):
        return SimpleNamespace(session=SimpleNamespace(send_request=send))

    monkeypatch.setattr(d.upstream, "client", client)
    answer = asyncio.create_task(d.answer(pid, {"q": {"value": "a"}}))
    await asyncio.wait_for(entered.wait(), 2)
    if interrupt == "cancelled":
        answer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await answer
    else:
        assert (await answer)["status"] == models.ANSWER_UNCERTAIN
    result = await d.resume(pid)
    assert result["status"] == models.ANSWER_UNCERTAIN
    assert result["result"]["input_requests"] == {"q": {}}
    assert "Do not send it again" in result["hint"]
    assert (await d.answer(pid, {"q": {"value": "a"}}))["status"] == models.ANSWER_UNCERTAIN
    assert updates == ["tasks/update"]


async def test_restart_recovers_answer_claim_without_replay(make_daemon, handoff, tmp_path):
    db = tmp_path / "parks.sqlite"
    d = make_daemon(store=Store(db))
    pid = await input_park(d, handoff)
    assert d.store.transition(pid, models.INPUT_REQUIRED, models.ANSWERING, expected_attempt="input-round")
    d.store.close()
    restarted = make_daemon(store=Store(db))
    try:
        assert restarted.watcher.recover_answers() == 1
        assert restarted.watcher.recover_answers() == 0
        assert (await restarted.answer(pid, {"q": True}))["status"] == models.ANSWER_UNCERTAIN
    finally:
        restarted.store.close()


async def test_stale_answer_cannot_send_for_a_new_input_round(make_daemon, handoff, monkeypatch):
    d = make_daemon()
    pid = await input_park(d, handoff)
    entered, finish = asyncio.Event(), asyncio.Event()
    clients = 0
    updates = []

    async def send(request, result_type):
        updates.append(request.params.input_responses)
        return result_type()

    async def client(route):
        nonlocal clients
        clients += 1
        if clients == 1:
            entered.set()
            await finish.wait()
        return SimpleNamespace(session=SimpleNamespace(send_request=send))

    monkeypatch.setattr(d.upstream, "client", client)
    stale = asyncio.create_task(d.answer(pid, {"q": {"value": "stale"}}))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert (await d.answer(pid, {"q": {"value": "accepted"}}))["status"] == models.WAITING
        # A new upstream prompt may use the same request key.
        assert d.store.transition(pid, models.WAITING, models.INPUT_REQUIRED,
                                  outcome=models.INPUT_REQUIRED, result={"input_requests": {"q": {}}},
                                  wake_attempt="next-input-round")
    finally:
        finish.set()
        await stale
    assert d.store.get(pid).status == models.INPUT_REQUIRED
    assert updates == [{"q": {"action": "accept", "content": {"value": "accepted"}}}]


async def test_saturated_upstream_does_not_block_new_timer_or_shorten_poll_interval(
    make_daemon, handoff, clock, monkeypatch,
):
    monkeypatch.setattr("taskparking.watcher.MAX_UPSTREAM_CHECKS", 1)
    d = make_daemon()
    checked, finish = asyncio.Event(), asyncio.Event()
    calls = []

    class Handle:
        async def status(self):
            calls.append(clock.now())
            checked.set()
            await finish.wait()
            return SimpleNamespace(status="working", poll_interval_ms=30000)

    task = await d.park(handoff, {"kind": "task", "server": "work", "task_id": "job", "poll_interval_s": 1})
    pid = task["parked_id"]
    d.watcher.handles[pid] = Handle()
    clock.advance(1)
    await d._tick(wait_for_checks=False)  # same non-joining tick as the daemon loop
    check = d.watcher._checks[pid]
    try:
        await asyncio.wait_for(checked.wait(), 2)
        timer = await d.park(handoff, {"kind": "timer", "in_seconds": 1})
        clock.advance(20)
        assert await asyncio.wait_for(d.tick(), 2) == 1
        assert not check.done()
        assert d.store.get(timer["parked_id"]).status == models.DONE
        assert len(calls) == 1
    finally:
        finish.set()
        await check
    assert d.store.get(pid).next_poll_at == clock.now() + 30


@pytest.mark.parametrize("kind", [models.WAIT_EVENT, models.WAIT_TASK])
async def test_closed_session_is_evicted_and_park_reattaches(
    make_daemon, handoff, clock, monkeypatch, kind,
):
    d = make_daemon(in_memory={"work": object()})
    clients, requests = [], []

    class Client:
        def __init__(self):
            self.session = self
            self.closed = False

        async def __aenter__(self):
            clients.append(self)
            return self

        async def __aexit__(self, *_):
            self.closed = True

        def is_connected(self):
            return not self.closed

        async def send_request(self, request, _result_type):
            requests.append((self, request.method, request.params.task_id))
            if self is clients[0] and len(requests) > 1:
                raise MCPError(CONNECTION_CLOSED, "Connection closed")
            return SimpleNamespace(status="working" if self is clients[0] else "completed",
                                   result={"structuredContent": {"result": 42}})

    async def event_list(client):
        return [SimpleNamespace(name="build.finished", delivery=["poll"])]

    async def event_poll(client, name, arguments, *, cursor, max_events):
        requests.append((client, name, cursor))
        if client is clients[0] and cursor is not None:
            raise MCPError(CONNECTION_CLOSED, "Connection closed")
        return SimpleNamespace(events=[] if not cursor else [OCCURRENCE], cursor="c1",
                               truncated=False, has_more=False, next_poll_ms=None)

    monkeypatch.setattr(upstream, "_make_client", lambda target: Client())
    monkeypatch.setattr(events_adapter, "_api", lambda: SimpleNamespace(
        list_events=event_list, poll_events_mcp=event_poll,
    ))
    wait = {"kind": kind, "server": "work", "poll_interval_s": 1}
    wait.update({"name": "build.finished"} if kind == models.WAIT_EVENT else {"task_id": "job"})
    parked = await d.park(handoff, wait)
    pid = parked["parked_id"]
    try:
        clock.advance(1)
        assert await d.tick() == 0
        if kind == models.WAIT_TASK:
            assert d.watcher.handles[pid].client is clients[0]
            clock.advance(1)
            assert await d.tick() == 0
        assert clients[0].closed and len(clients) == 1
        assert d.store.get(pid).status == models.WAITING
        clock.advance(2)
        assert await d.tick() == 1
        assert len(clients) == 2
        assert requests[-1][0] is clients[1]
        assert requests[-1][1:] == requests[-2][1:]  # same task ID or same cursor; no resubmission
        assert d.store.get(pid).result == (42 if kind == models.WAIT_TASK else OCCURRENCE)
    finally:
        await d.upstream.close_all()


OCCURRENCE = {
    "eventId": "e1", "name": "ticket.finished", "timestamp": "2026-12-01T10:00:00Z",
    "data": {"ticket_id": "job", "status": "failed", "error": "job failed"}, "_meta": {"source": "build"},
}


async def test_ticket_checks_save_wire_values_and_do_not_retry_tool_errors(make_daemon, handoff, clock):
    server = FastMCP("work")
    calls = []

    @server.tool
    def check(ticket: str) -> dict:
        calls.append(ticket)
        if ticket == "missing":
            raise ToolError("ticket unavailable")
        return {"status": "done", "result": {"ready_on": date(2026, 12, 16)}}

    d = make_daemon(in_memory={"work": server})
    ids = []
    try:
        for ticket in ("missing", "ready"):
            p = await d.park(handoff, {"kind": "ticket", "server": "work", "tool": "check",
                                       "args": {"ticket": ticket}, "poll_interval_s": 1})
            ids.append(p["parked_id"])
        clock.advance(1)
        assert await d.tick() == 2
        missing, ready = (d.store.get(pid) for pid in ids)
        assert missing.status == models.FAILED
        assert missing.result["kind"] == "upstream_tool_error"
        assert "ticket unavailable" in missing.result["error"]
        assert ready.status == models.DONE and ready.result == {"ready_on": "2026-12-16"}
        clock.advance(60)
        assert await d.tick() == 0
        assert sorted(calls) == ["missing", "ready"]
    finally:
        await d.upstream.close_all()


async def test_negotiated_event_parks_keep_same_occurrence_and_gap_in_both_modes(make_daemon, handoff, clock, monkeypatch):
    d = make_daemon()
    secret = stdwebhooks.new_secret()
    for pid, delivery in (("poll", "poll"), ("push", "webhook")):
        d.store.insert(models.Parked(
            id=pid, created_at=clock.now(), handoff=handoff, wait_kind=models.WAIT_EVENT, waker="fake",
            upstream_server="work", check_tool=OCCURRENCE["name"], check_args={"delivery": delivery},
            webhook_token="token" if delivery == "webhook" else None,
            webhook_secret=secret if delivery == "webhook" else None,
            next_poll_at=clock.now() if delivery == "poll" else clock.now() + 600,
        ))

    async def client(route):
        return object()

    async def poll(*args, **kwargs):
        return events_adapter.PollResult(events=[OCCURRENCE], truncated=True)

    async def deliver(body, message_id):
        raw = json.dumps(body).encode()
        return await process_delivery(
            None, d.deliver_webhook, d._webhook_status, "token", raw, None, "",
            headers=stdwebhooks.signed_headers(secret, message_id, raw), park_secret=d._webhook_secret,
        )

    monkeypatch.setattr(d.upstream, "client", client)
    monkeypatch.setattr(events_adapter, "poll", poll)
    assert await d.tick() == 1
    assert await deliver({"type": "gap", "cursor": "c1"}, "msg-gap") == (200, {"ok": True})
    assert d.store.get("push").check_args["cursor"] == "c1"
    assert (await deliver(OCCURRENCE, "msg-event"))[0] == 200
    await d.watcher.drain(timeout=2)
    polled, pushed = d.store.get("poll"), d.store.get("push")
    assert polled.status == pushed.status == models.DONE
    assert polled.result == pushed.result
    assert polled.result == events_adapter.event_result(OCCURRENCE, truncated=True)
