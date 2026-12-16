"""Deferred wakes through a laptop relay, platform wake targets, and the hosted HTTP routes
(served for real by uvicorn; the MCP endpoint itself needs FastMCP and is in test_hosted_mcp.py)."""

from __future__ import annotations

import asyncio
import json
import shlex
import sys
import urllib.error
import urllib.request

import pytest

import tasksfake
from taskparking import models
from taskparking.identity import Identity, StoredTokens
from taskparking.relay_client import Relay, cwd_allowed
from taskparking.remote import RemoteClient, RemoteError, check_url
from taskparking.wakers.command import CommandWaker

from httpstub import Stub

ALICE = Identity("acme", "alice", email="alice@acme.example", source="token")
LAPTOP = {"agent": "claude", "session_id": "sess-1", "cwd": "/home/alice/proj", "machine": "lap-1"}


async def _relay_park(d, handoff, clock):
    out = await d.park(handoff, {"kind": "timer", "in_seconds": 5}, origin=LAPTOP, waker="command", identity=ALICE)
    clock.advance(6)
    await d.tick()
    await d.watcher.drain()
    return out["parked_id"]


async def test_relay_wake_is_deferred_until_the_laptop_reports(make_daemon, clock, handoff):
    d = make_daemon()
    pid = await _relay_park(d, handoff, clock)
    assert d.store.get(pid).status == models.WAKING
    assert [r["event"] for r in d.store.notifications(pid)] == ["done"]  # the human is told right away
    assert d.watcher.recover_stuck() == 0  # a daemon restart must not fail a wake the relay owns
    jobs = (await d.relay_poll("lap-1", 0, identity=ALICE))["jobs"]
    assert [(j["kind"], j["parked_id"]) for j in jobs] == [("wake", pid)]
    assert set(jobs[0]["payload"]) == {"parked_id", "outcome", "wake_attempt", "agent", "session_id", "cwd", "prompt"}
    assert (await d.relay_poll("lap-1", 0, identity=ALICE))["jobs"] == []  # leased
    assert (await d.relay_poll("other", 0, identity=ALICE))["jobs"] == []  # another machine's job
    with pytest.raises(KeyError):
        await d.relay_done(jobs[0]["id"], True, {}, identity=Identity("acme", "bob", source="token"))
    out = await d.relay_done(jobs[0]["id"], True, {"state": "exited_0"}, identity=ALICE)
    assert out["park_updated"] and d.store.get(pid).status == models.DONE
    with pytest.raises(KeyError):
        await d.relay_done(jobs[0]["id"], True, {}, identity=ALICE)  # already closed


async def test_relay_failure_and_timeout_go_to_wake_failed(make_daemon, clock, handoff):
    d = make_daemon()
    pid = await _relay_park(d, handoff, clock)
    job = (await d.relay_poll("lap-1", 0, identity=ALICE))["jobs"][0]
    await d.relay_done(job["id"], False, {"error": "claude not found"}, identity=ALICE)
    await d.watcher.drain()
    p = d.store.get(pid)
    assert p.status == models.WAKE_FAILED and "claude not found" in p.last_error
    assert [r["event"] for r in d.store.notifications(pid)] == ["done", "wake_failed"]

    pid2 = await _relay_park(d, handoff, clock)
    clock.advance(25 * 3600)
    await d.tick()
    await d.watcher.drain()
    p2 = d.store.get(pid2)
    assert p2.status == models.WAKE_FAILED and "no relay picked up" in p2.last_error
    assert (await d.resume(pid2, identity=ALICE))["result"]["kind"] == "timer"  # still resumable


async def test_old_relay_report_does_not_finish_next_wake(make_daemon, cfg, handoff, monkeypatch):
    cfg.hosted.ticket_upstreams = ["test"]
    d = make_daemon()
    session = tasksfake.FakeSession(tasksfake.Status("working"))
    tasksfake.install(monkeypatch, d, session)
    park = await d.park(handoff, {"kind": "task", "server": "test", "task_id": "T-1"},
                        origin=LAPTOP, waker="command", identity=ALICE)
    pid = park["parked_id"]
    question = {"kind": "input_required", "input_requests": {"request-1": {"message": "Proceed?"}}}
    await d.watcher.complete(d.store.get(pid), models.INPUT_REQUIRED, question, final=models.INPUT_REQUIRED)
    first, = (await d.relay_poll("lap-1", 0, identity=ALICE))["jobs"]
    assert d.store.get(pid).status == models.WAKING
    result = await d.resume(pid, identity=ALICE)
    assert result["status"] == models.INPUT_REQUIRED and result["wake_pending"]
    with pytest.raises(ValueError, match="result.input_requests"):
        await d.answer(pid, {"wrong": {"proceed": True}}, identity=ALICE)
    assert session.methods() == []
    assert (await d.answer(pid, {"request-1": {"proceed": True}}, identity=ALICE))["status"] == models.WAITING
    assert session.methods() == ["tasks/update"]

    await d.watcher.complete(d.store.get(pid), models.DONE, {"finished": True})
    second, = (await d.relay_poll("lap-1", 0, identity=ALICE))["jobs"]
    late = await d.relay_done(first["id"], False, {"error": "old command failed"}, identity=ALICE)
    assert not late["park_updated"]
    assert d.store.get(pid).status == models.WAKING
    assert (await d.relay_done(second["id"], True, {"state": "exited_0"}, identity=ALICE))["park_updated"]
    assert d.store.get(pid).status == models.DONE
    await d.watcher.drain()


async def test_relay_finishes_a_job_queued_before_wake_attempt_tracking(make_daemon, clock, handoff):
    d = make_daemon()
    out = await d.park(handoff, {"kind": "timer", "in_seconds": 5}, origin=LAPTOP, waker="command", identity=ALICE)
    pid = out["parked_id"]
    assert d.store.transition(pid, models.WAITING, models.WAKING, outcome=models.DONE)
    job = d.store.enqueue_relay_job(ALICE.tenant, ALICE.user, "lap-1", pid, "wake",
                                    {"parked_id": pid}, clock.now())
    assert d.watcher.recover_stuck() == 0
    assert (await d.relay_done(job, True, {"state": "exited_0"}, identity=ALICE))["park_updated"]
    assert d.store.get(pid).status == models.DONE


async def test_relay_poll_needs_identity_and_valid_machine(make_daemon):
    d = make_daemon()
    with pytest.raises(ValueError):
        await d.relay_poll("lap-1", 0)
    with pytest.raises(ValueError):
        await d.relay_poll("../../x", 0, identity=ALICE)


# -- the laptop side -------------------------------------------------------------------------


class FakeClient:
    url = "https://tp.example"

    def __init__(self, jobs):
        self.jobs = jobs
        self.done = []

    async def relay_jobs(self, machine, wait):
        jobs, self.jobs = self.jobs, []
        return jobs

    async def relay_done(self, job_id, ok, report):
        self.done.append((job_id, ok, report))


def _relay(cfg, tmp_path, jobs, shown):
    cfg.relay.allowed_cwd_prefixes = [str(tmp_path)]

    async def desktop(t, b):
        shown.append((t, b))
        return True

    # A harmless stand-in for `claude --print --resume`: same argv shape, runs python.
    cmd = CommandWaker({"claude": f"{sys.executable} -c pass {{session}} {{prompt}}", "grace_seconds": 5})
    return Relay(cfg, client=FakeClient(jobs), desktop=desktop, command=cmd)


async def test_relay_runs_its_own_template_and_checks_everything(cfg, tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    shown: list = []
    good = {"id": "J-1", "kind": "wake", "payload": {"parked_id": "P-0000abcd", "agent": "claude",
                                                       "session_id": "s-1", "cwd": str(proj), "prompt": "hi"}}
    bad_cwd = {"id": "J-2", "kind": "wake", "payload": {**good["payload"], "cwd": "/etc"}}
    bad_agent = {"id": "J-3", "kind": "wake", "payload": {**good["payload"], "agent": "unknown"}}
    bad_session = {"id": "J-4", "kind": "wake", "payload": {**good["payload"], "session_id": "--yolo"}}
    toast = {"id": "J-5", "kind": "notify", "payload": {"title": "T", "body": "B"}}
    weird = {"id": "J-6", "kind": "rm -rf", "payload": {}}
    r = _relay(cfg, tmp_path, [good, bad_cwd, bad_agent, bad_session, toast, weird], shown)
    assert await r.once(0) == 6
    res = {j: (ok, rep) for j, ok, rep in r.client.done}
    assert res["J-1"][0] and res["J-1"][1]["waker"] == "command"
    assert not res["J-2"][0] and "allowed_cwd_prefixes" in res["J-2"][1]["error"]
    assert not res["J-3"][0] and not res["J-4"][0] and not res["J-6"][0]
    assert res["J-5"][0] and shown == [("T", "B")]


async def test_relay_reports_late_exit_without_delaying_other_jobs(cfg, tmp_path):
    gate = tmp_path / "finish"
    started = tmp_path / "started"
    script = ("import sys,time; from pathlib import Path; "
              "gate,started=map(Path,sys.argv[1:]); started.touch()\n"
              "while not gate.exists(): time.sleep(0.01)\n"
              "sys.exit(7)")
    cmd = CommandWaker({"claude": shlex.join([sys.executable, "-c", script, str(gate), str(started)]),
                        "grace_seconds": 0, "timeout_seconds": 5})
    cfg.relay.allowed_cwd_prefixes = [str(tmp_path)]
    job = {"id": "wake", "kind": "wake", "payload": {"parked_id": "P-0000abcd", "agent": "claude",
           "session_id": "s-1", "cwd": str(tmp_path)}}
    client = FakeClient([job])
    r = Relay(cfg, client=client, desktop=lambda *_: asyncio.sleep(0, result=True), command=cmd)
    await r._claim(0)
    wake_tasks = list(r._running)
    try:
        async with asyncio.timeout(3):
            while not started.exists():
                await asyncio.sleep(.01)
        assert client.done == []
        client.jobs = [{"id": "toast", "kind": "notify"}]
        assert await r.once(0) == 1
        assert [j for j, _, _ in client.done] == ["toast"]
    finally:
        gate.touch()
        await asyncio.gather(*wake_tasks)
    assert client.done[-1][:2] == ("wake", False)
    assert "resume command exited 7" in client.done[-1][2]["error"]


def test_cwd_allowed(tmp_path):
    (tmp_path / "a").mkdir()
    assert cwd_allowed(str(tmp_path / "a"), [tmp_path.resolve()])
    assert not cwd_allowed(str(tmp_path / "a" / ".." / ".."), [tmp_path.resolve()])
    assert not cwd_allowed(str(tmp_path / "missing"), [tmp_path.resolve()])


def test_remote_url_must_be_https():
    assert check_url("https://tp.example/") == "https://tp.example"
    assert check_url("http://127.0.0.1:8000") == "http://127.0.0.1:8000"
    with pytest.raises(RemoteError):
        check_url("http://tp.example")


# -- platform targets ---------------------------------------------------------------------------


async def test_chatgpt_target(make_daemon, cfg, clock, handoff, monkeypatch):
    monkeypatch.setenv("GPT_TOKEN", "tok-123")
    cfg.wakers.retry_backoff_s = 0.01
    with Stub([(503, {}), (202, {"conversation_url": "https://chatgpt.com/c/abc"})]) as stub:
        cfg.targets = {"gpt": {"type": "chatgpt", "trigger_id": "agtch_x1", "token": "${GPT_TOKEN}",
                               "api_base": stub.url}}
        d = make_daemon()
        d.wakers.retries, d.wakers.backoff_s = 3, 0.01
        out = await d.park(handoff, {"kind": "timer", "in_seconds": 5}, waker="gpt", identity=ALICE, label="L")
        clock.advance(6)
        await d.tick()
        await d.watcher.drain()
    p = d.store.get(out["parked_id"])
    assert p.status == models.DONE and p.wake_link == "https://chatgpt.com/c/abc"
    assert len(stub.requests) == 2  # one retry after the 503
    req = stub.requests[-1]
    assert req["path"] == "/v1/workspace_agents/agtch_x1/trigger"
    assert req["headers"]["authorization"] == "Bearer tok-123"
    assert req["headers"]["idempotency-key"] == f"taskparking-{p.id}-done"
    assert req["headers"]["idempotency-key"] == stub.requests[0]["headers"]["idempotency-key"]
    assert req["json"]["conversation_key"] == f"taskparking-{p.id}"
    assert f'parked_id="{p.id}"' in req["json"]["input"]


async def test_power_automate_target_and_non_retryable_failure(make_daemon, cfg, clock, handoff):
    with Stub([(200, {"conversationId": "conv-9"}), (409, {"error": {"code": "insufficient_workspace_credits"}})]) as stub:
        cfg.targets = {"copilot": {"type": "power_automate", "url": stub.url + "/flow"},
                       "gpt": {"type": "chatgpt", "trigger_id": "agtch_x1", "token": "t", "api_base": stub.url}}
        d = make_daemon()
        a = await d.park(handoff, {"kind": "timer", "in_seconds": 5}, waker="copilot", identity=ALICE)
        clock.advance(6)
        await d.tick()
        b = await d.park(handoff, {"kind": "timer", "in_seconds": 5}, waker="gpt", identity=ALICE)
        clock.advance(6)
        await d.tick()
        await d.watcher.drain()
    flow = stub.requests[0]["json"]
    assert flow["park_id"] == a["parked_id"] and flow["email"] == "alice@acme.example" and "resume" in flow["message"]
    assert d.store.get(a["parked_id"]).status == models.DONE
    pb = d.store.get(b["parked_id"])
    assert pb.status == models.WAKE_FAILED and "409" in pb.last_error
    assert len(stub.requests) == 2  # 409 is not retried


# -- the hosted HTTP routes, served for real ------------------------------------------------------


def _http(method, url, body=None, token=None, raw=None):
    data = raw if raw is not None else (None if body is None else json.dumps(body).encode())
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read() or b"null")


async def test_hosted_routes_end_to_end(make_daemon, cfg, clock, handoff, tmp_path):
    from taskparking.hosted import HostedServer

    cfg.hosted.enabled = True
    cfg.hosted.port = 0
    cfg.hosted.auth = "tokens"
    d = make_daemon()
    ts = StoredTokens(d.store, clock.now)
    token, _ = ts.create("acme", "alice", email="alice@acme.example")
    bob_token, _ = ts.create("acme", "bob")
    srv = HostedServer(d, cfg, with_mcp=False)
    d.hosted = srv
    await srv.start()
    base = srv.base_url
    try:
        st, body = await asyncio.to_thread(_http, "GET", base + "/healthz")
        assert st == 200 and body["ok"]
        st, body = await asyncio.to_thread(_http, "POST", base + "/api/rpc", {"method": "whoami"})
        assert st == 401
        st, body = await asyncio.to_thread(_http, "POST", base + "/api/rpc", {"method": "whoami"}, "tp_wrong")
        assert st == 401

        # a laptop front parks through /api/rpc (the same client the front uses)
        client = RemoteClient(base, token)
        out = await client.call("park", handoff=handoff, wait_on={"kind": "webhook"}, origin=LAPTOP,
                                waker="command", label="Remote job")
        pid, url = out["parked_id"], out["webhook_url"]
        assert url.startswith(base + "/webhook/")
        with pytest.raises(RemoteError) as e:
            await RemoteClient(base, bob_token).call("resume", parked_id=pid)
        assert e.value.status == 404

        # the upstream service completes the webhook park through the hosted server
        st, body = await asyncio.to_thread(_http, "POST", url, {"status": "done", "result": {"answer": 42},
                                                                "ticket_id": "T-1", "continuation": "c-1"})
        assert st == 200 and body["completed"]
        st, body = await asyncio.to_thread(_http, "POST", url, {"again": True})
        assert st == 409
        await d.watcher.drain()
        assert d.store.get(pid).status == models.WAKING  # waiting for the relay

        # the laptop relay picks the wake up and reports back over HTTP
        jobs = await client.relay_jobs("lap-1", 0)
        assert [j["kind"] for j in jobs] == ["wake"]
        await client.relay_done(jobs[0]["id"], True, {"state": "running"})
        res = await client.call("resume", parked_id=pid)
        assert res["status"] == "done" and res["result"] == {"answer": 42}
        assert [p["parked_id"] for p in await client.call("list")] == [pid]
        assert await RemoteClient(base, bob_token).call("list") == []
        st, _ = await asyncio.to_thread(_http, "GET", base + "/relay/jobs?machine=lap-1&wait=0")
        assert st == 401
        # An oversized body is refused from Content-Length, before it's read. The server may close
        # the connection while the client is still sending, so a reset is as good as the 413.
        try:
            st, _ = await asyncio.to_thread(_http, "POST", base + "/api/rpc",
                                            raw=b"x" * (cfg.hosted.max_body_bytes + 1), token=token)
            assert st == 413
        except (ConnectionResetError, BrokenPipeError, urllib.error.URLError):
            pass
    finally:
        await srv.stop()


async def test_hosted_refuses_unauthenticated_public_bind(make_daemon, cfg):
    from taskparking.hosted import HostedServer

    cfg.hosted.auth = "none"
    cfg.hosted.host = "0.0.0.0"
    with pytest.raises(RuntimeError, match="only allowed with host"):
        await HostedServer(make_daemon(), cfg, with_mcp=False).start()
