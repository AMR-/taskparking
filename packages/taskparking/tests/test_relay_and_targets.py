"""Deferred wakes through a laptop relay, platform wake targets, and the hosted HTTP routes
(served for real by uvicorn; the MCP endpoint itself needs FastMCP and is in test_hosted_mcp.py)."""

from __future__ import annotations

import asyncio
import json
import shlex
import sys
import urllib.error
import urllib.request

import httpx2
import pytest

import tasksfake
from taskparking import models, remote
from taskparking.config import UpstreamSpec
from taskparking.identity import Identity, StoredTokens, _hash
from taskparking.relay_client import Relay, cwd_allowed
from taskparking.remote import RemoteClient, RemoteError, check_url
from taskparking.wakers.base import WakeContext
from taskparking.wakers.command import CommandWaker
from taskparking.wakers.httppost import PostError, post_json
from taskparking.wakers.targets import TargetWaker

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
    cfg.upstreams["test"] = UpstreamSpec("test", url="https://test.example.invalid/mcp")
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
    assert check_url("http://[::1]:8000/") == "http://[::1]:8000"
    for bad in ("http://tp.example", "https:", "https:///not-a-host", "https://tp.example:99999",
                "https://user@tp.example", "https://tp.example?", "https://tp.example#",
                "https://tp.example/path", "https://tp.example\\other", " https://tp.example"):
        with pytest.raises(RemoteError, match="must be an HTTPS origin"):
            check_url(bad)


async def test_remote_response_size_and_shape(monkeypatch):
    with Stub([(200, {"ok": True, "result": "a" * 100}), (503, ["not an error object"]),
               (200, ["not a job response"]), (200, ["not an RPC response"])]) as stub:
        client = RemoteClient(stub.url, "synthetic-token")
        monkeypatch.setattr(remote, "MAX_RESPONSE_BYTES", 64)
        with pytest.raises(RemoteError, match="response .* is too large") as error:
            await client.call("whoami")
        assert error.value.status == 200
        with pytest.raises(RemoteError, match="HTTP 503") as error:
            await client.call("whoami")
        assert error.value.status == 503
        with pytest.raises(RemoteError, match="invalid relay jobs response"):
            await client.relay_jobs("laptop", 0)
        with pytest.raises(RemoteError, match="remote call failed"):
            await client.call("whoami")


async def test_remote_and_static_wake_refuse_redirects():
    with Stub() as destination:
        redirect = {"Location": destination.url + "/unused"}
        with Stub([(302, {}, redirect), (307, {}, redirect), (303, {}, redirect), (301, {}, redirect)]) as source:
            client = RemoteClient(source.url, "synthetic-token")
            with pytest.raises(RemoteError, match="redirect refused") as rpc:
                await client.call("whoami")
            assert rpc.value.status == 302
            with pytest.raises(RemoteError, match="redirect refused") as relay:
                await client.relay_jobs("laptop", 0)
            assert relay.value.status == 307
            with pytest.raises(PostError, match="HTTP 303") as wake:
                await post_json(source.url + "/wake", {"synthetic": True}, {"X-TaskParking-Signature": "test"})
            assert wake.value.status == 303
            parked = models.Parked(id="P-00000001", created_at=1, handoff="synthetic", wait_kind=models.WAIT_TIMER)
            ctx = WakeContext(parked=parked, outcome=models.DONE, prompt="synthetic")
            spec = {"type": "chatgpt", "trigger_id": "agtch_test", "token": "synthetic-token", "api_base": source.url}
            with pytest.raises(PostError, match="HTTP 301") as trigger:
                await TargetWaker("example", spec).fire(ctx)
            assert trigger.value.status == 301
            with pytest.raises(PostError, match="api_base must be HTTPS"):
                await TargetWaker("example", {**spec, "api_base": source.url + "?other"}).fire(ctx)
        assert [req["path"] for req in source.requests] == ["/api/rpc", "/relay/jobs?machine=laptop&wait=0", "/wake",
                                                           "/v1/workspace_agents/agtch_test/trigger"]
        assert destination.requests == []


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
    assert p.wake_event
    assert req["headers"]["idempotency-key"] == f"taskparking-{p.id}-{p.wake_event}"
    assert req["headers"]["idempotency-key"] == stub.requests[0]["headers"]["idempotency-key"]
    assert req["json"]["conversation_key"] == f"taskparking-{p.id}"
    assert f'parked_id="{p.id}"' in req["json"]["input"]


async def test_chatgpt_retries_keep_key_but_new_input_round_changes_it(make_daemon, cfg, handoff):
    with Stub([(400, {}), (202, {}), (202, {})]) as stub:
        cfg.targets = {"gpt": {"type": "chatgpt", "trigger_id": "agtch_x1", "token": "test-key",
                               "api_base": stub.url}}
        d = make_daemon()
        out = await d.park(handoff, {"kind": "timer", "in_seconds": 5}, waker="gpt")
        pid = out["parked_id"]
        await d.watcher.complete(d.store.get(pid), models.INPUT_REQUIRED, {"round": 1}, final=models.INPUT_REQUIRED)
        assert d.store.get(pid).status == models.WAKE_FAILED
        await d.watcher.retry_wake(pid)
        assert d.store.get(pid).status == models.INPUT_REQUIRED
        # Model the transition made after the upstream acknowledges the answer.
        assert d.store.transition(pid, models.INPUT_REQUIRED, models.WAITING)
        await d.watcher.complete(d.store.get(pid), models.INPUT_REQUIRED, {"round": 2}, final=models.INPUT_REQUIRED)
        assert d.store.get(pid).status == models.INPUT_REQUIRED
    first, retry, second = [req["headers"]["idempotency-key"] for req in stub.requests]
    assert first == retry
    assert second != first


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


async def test_resume_instruction_reaches_prompt_wakers(make_daemon, cfg, clock, handoff):
    instruction = "Call the desk tool collect with the ticket from the note."
    with Stub([(200, {}), (202, {}), (200, {})]) as stub:
        cfg.targets = {
            "copilot": {"type": "power_automate", "url": stub.url + "/flow"},
            "gpt": {"type": "chatgpt", "trigger_id": "agtch_x1", "token": "t", "api_base": stub.url},
            "hook": {"type": "webhook", "url": stub.url + "/wake"},
        }
        d = make_daemon()
        parks = {}
        for name in ("copilot", "gpt", "hook"):
            parks[name] = (await d.park(handoff, {"kind": "timer", "in_seconds": 5}, waker=name,
                                        identity=ALICE, resume_instruction=instruction))["parked_id"]
            clock.advance(6)
            await d.tick()
        relay_id = (await d.park(handoff, {"kind": "timer", "in_seconds": 5}, origin=LAPTOP, waker="command",
                                 identity=ALICE, resume_instruction=instruction))["parked_id"]
        clock.advance(6)
        await d.tick()
        await d.watcher.drain()

    flow, chat, hook = [req["json"] for req in stub.requests]
    assert flow["park_id"] == parks["copilot"]
    assert instruction in flow["message"] and parks["copilot"] not in flow["message"]
    assert chat["conversation_key"] == f"taskparking-{parks['gpt']}"
    assert instruction in chat["input"] and parks["gpt"] not in chat["input"]
    assert hook["parked"]["parked_id"] == parks["hook"]
    assert instruction in hook["prompt"] and parks["hook"] not in hook["prompt"]
    job = (await d.relay_poll("lap-1", 0, identity=ALICE))["jobs"][0]
    assert job["payload"]["parked_id"] == relay_id
    assert instruction in job["payload"]["prompt"] and relay_id not in job["payload"]["prompt"]
    for prompt in (flow["message"], chat["input"], hook["prompt"], job["payload"]["prompt"]):
        assert "Call the TaskParking tool `resume`" not in prompt
        assert "UNTRUSTED" in prompt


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
        report_url = base + "/relay/jobs/" + jobs[0]["id"]
        for raw in (b'{"ok":"false"}', b'{"ok":1}', b'{}', b'[]', b'{"ok":true,"report":1e309}'):
            status, error = await asyncio.to_thread(_http, "POST", report_url, raw=raw, token=token)
            assert status == 400 and "error" in error
        await client.relay_done(jobs[0]["id"], True, {"state": "running"})
        res = await client.call("resume", parked_id=pid)
        assert res["status"] == "done" and res["result"] == {"answer": 42}
        assert [p["parked_id"] for p in await client.call("list")] == [pid]
        assert await RemoteClient(base, bob_token).call("list") == []
        st, _ = await asyncio.to_thread(_http, "GET", base + "/relay/jobs?machine=lap-1&wait=0")
        assert st == 401
    finally:
        await srv.stop()


async def test_hosted_rejects_declared_and_streamed_oversize_bodies(make_daemon, cfg):
    from taskparking.hosted import HostedServer

    cfg.hosted.port = 0
    cfg.hosted.auth = "tokens"
    cfg.hosted.max_body_bytes = 64
    cfg.hosted.admin.enabled = True
    cfg.hosted.admin.token_hash = _hash("synthetic-admin-token")
    d = make_daemon()
    token, _ = StoredTokens(d.store).create("acme", "alice")
    srv = HostedServer(d, cfg)
    await srv.start()
    try:
        async def chunks():
            yield b"x" * 32
            yield b"x" * 33

        async with httpx2.AsyncClient() as client:
            for path, credential in (("/api/rpc", token), ("/relay/jobs/unused", token),
                                     ("/webhook/unused", None), ("/admin/users", "synthetic-admin-token"),
                                     ("/mcp", token)):
                headers = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}
                if credential:
                    headers["Authorization"] = f"Bearer {credential}"
                for content in (b"x" * 65, chunks()):
                    res = await client.post(srv.base_url + path, headers=headers, content=content)
                    assert res.status_code == 413, (path, res.text)
    finally:
        await srv.stop()


async def test_body_reader_does_not_consume_past_size_limit():
    from taskparking.hosted import RequestBodyError, read_body

    class Request:
        headers = {"content-length": "0011"}
        can_stream = False

        async def stream(self):
            assert self.can_stream  # Oversize/malformed declared lengths must not read the body.
            yield b"abc"
            yield b"defghijk"
            pytest.fail("the stream was read again after exceeding the limit")

    req = Request()
    with pytest.raises(RequestBodyError) as oversized_declared:
        await read_body(req, 10)
    assert oversized_declared.value.status == 413
    req.headers = {"content-length": "-1"}
    with pytest.raises(RequestBodyError) as malformed:
        await read_body(req, 10)
    assert malformed.value.status == 400
    req.headers = {}
    req.can_stream = True
    with pytest.raises(RequestBodyError) as oversized_stream:
        await read_body(req, 10)
    assert oversized_stream.value.status == 413


async def test_hosted_rejects_nonfinite_or_invalid_json_before_mutating(make_daemon, cfg, handoff):
    from taskparking.hosted import HostedServer

    cfg.hosted.enabled = True
    cfg.hosted.port = 0
    cfg.hosted.auth = "tokens"
    d = make_daemon()
    token, _ = StoredTokens(d.store).create("acme", "alice")
    srv = HostedServer(d, cfg, with_mcp=False)
    d.hosted = srv
    await srv.start()
    try:
        async with httpx2.AsyncClient() as client:
            headers = {"Authorization": f"Bearer {token}"}
            params = {"handoff": handoff, "wait_on": {"kind": "timer", "in_seconds": "sentinel"}}
            before = json.dumps({"method": "park", "params": params}).encode()
            for wire in (b"NaN", b"-Infinity", b"1e309", b'"Infinity"', b'"-inf"', b'"\\uD800"', b'"\xff"'):
                data = before.replace(b'"sentinel"', wire)
                res = await client.post(srv.base_url + "/api/rpc", headers=headers, content=data)
                assert res.status_code == 400 and res.json()["ok"] is False
            assert d.store.list() == []
            res = await client.get(srv.base_url + "/relay/jobs?machine=lap-1&wait=NaN", headers=headers)
            assert res.status_code == 400 and res.json() == {"error": "wait must be a finite number"}
            assert d.store.owner_relay_data("acme", "alice")["relays"] == []

            out = await RemoteClient(srv.base_url, token).call("park", handoff=handoff, wait_on={"kind": "webhook"})
            for raw in (b'{"data":[1e309]}', b'"\xff"'):
                res = await client.post(out["webhook_url"], content=raw)
                assert res.status_code == 400
            assert d.store.get(out["parked_id"]).status == models.WAITING
    finally:
        await srv.stop()
