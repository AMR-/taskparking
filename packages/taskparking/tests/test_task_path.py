"""`call` path: a Tasks-only upstream (fastmcp-tasks), parked by the daemon. Needs fastmcp + fastmcp-tasks.

Relies on FastMCP's in-memory transport negotiating the 2026-07-28 protocol, so Tasks work
without a subprocess."""

import asyncio

import pytest

pytest.importorskip("fastmcp")
pytest.importorskip("fastmcp_tasks")
from fastmcp import FastMCP  # noqa: E402
from fastmcp_tasks import TasksExtension  # noqa: E402

from taskparking import models  # noqa: E402
from taskparking.handoff import HandoffError  # noqa: E402
from taskparking.identity import Identity  # noqa: E402
from taskparking.upstream import UpstreamToolError  # noqa: E402


def make_exp(calls: list[str] | None = None) -> FastMCP:
    mcp = FastMCP("exp")
    mcp.add_extension(TasksExtension())

    @mcp.tool(task=True)
    async def run_experiment(name: str, seconds: float = 1.0, fail: bool = False) -> dict:
        """Run."""
        if calls is not None:
            calls.append(name)
        await asyncio.sleep(seconds)
        if fail:
            raise RuntimeError("detector saturated")
        return {"experiment": name, "value": 0.42}

    @mcp.tool
    async def quick(x: int) -> int:
        """Not a task."""
        if calls is not None:
            calls.append("quick")
        if x < 0:
            raise ValueError("task not supported for negative values")
        return x * 2

    return mcp


async def test_call_returns_inline_when_fast(make_daemon, origin):
    d = make_daemon(in_memory={"exp": make_exp()})
    r = await d.call("exp", "run_experiment", {"name": "a", "seconds": 0.05}, origin=origin, inline_wait_s=5)
    assert r["parked"] is False and r["result"]["value"] == 0.42


@pytest.mark.parametrize("as_object", [False, True], ids=["scalar", "result-object"])
async def test_call_inline_tool_is_submitted_once(make_daemon, origin, as_object):
    calls: list[str] = []
    server = make_exp(calls)

    @server.tool
    async def result_object() -> dict:
        calls.append("result_object")
        return {"result": 42}

    tool, args, expected = ("result_object", {}, {"result": 42}) if as_object else ("quick", {"x": 21}, 42)
    d = make_daemon(in_memory={"exp": server})
    try:
        r = await d.call("exp", tool, args, origin=origin, inline_wait_s=1)
        assert r == {"parked": False, "result": expected}
        assert calls == [tool]
    finally:
        await d.upstream.close_all()


async def test_call_inline_error_does_not_resubmit(make_daemon):
    calls: list[str] = []
    d = make_daemon(in_memory={"exp": make_exp(calls)})
    with pytest.raises(UpstreamToolError, match="task not supported"):
        await d.call("exp", "quick", {"x": -1})
    assert calls == ["quick"]


async def test_call_parks_then_completes(make_daemon, fake_waker, handoff, origin):
    d = make_daemon(in_memory={"exp": make_exp()})
    r = await d.call("exp", "run_experiment", {"name": "a", "seconds": 1.0}, handoff=handoff, origin=origin, inline_wait_s=0.1)
    assert r["parked"] is True
    pid = r["parked_id"]
    assert pid in d.watcher.handles
    d.clock.advance(10)
    assert await d.tick() == 0
    await asyncio.sleep(1.2)
    d.clock.advance(10)
    assert await d.tick() == 1
    p = d.store.get(pid)
    assert p.status == models.DONE and p.result["value"] == 0.42
    assert fake_waker.calls[0]["parked_id"] == pid


@pytest.mark.parametrize("insert_fails", [False, True])
async def test_call_can_attach_existing_task_without_resubmitting(make_daemon, handoff, origin, monkeypatch, insert_fails):
    mcp = FastMCP("exp")
    mcp.add_extension(TasksExtension())
    release = asyncio.Event()
    started = asyncio.Event()
    calls = 0

    @mcp.tool(task=True)
    async def run() -> str:
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return "finished"

    def fail_insert(park):
        raise OSError("store unavailable")

    d = make_daemon(in_memory={"exp": mcp})
    try:
        with monkeypatch.context() as patch:
            if insert_fails:
                patch.setattr(d.store, "insert", fail_insert)
            response = await d.call("exp", "run", handoff=handoff if insert_fails else None,
                                    origin=origin, inline_wait_s=0)
        await asyncio.wait_for(started.wait(), timeout=5)
        assert response["parked"] is False and await d.list() == []
        assert response["wait_on"]["kind"] == "task" and response["wait_on"]["server"] == "exp"
        assert ("error" in response) is insert_fails
        assert "do not call the upstream tool again" in response["next"]
        parked = await d.park(handoff, response["wait_on"], origin=origin)
        assert d.store.get(parked["parked_id"]).upstream_task_id == response["wait_on"]["task_id"]
        release.set()
        async with asyncio.timeout(5):
            while (await d.resume(parked["parked_id"]))["status"] == models.WAITING:
                d.clock.advance(10)
                await d.tick()
                await asyncio.sleep(0.01)
        assert (await d.resume(parked["parked_id"]))["result"] == "finished"
        assert calls == 1
    finally:
        release.set()
        await d.upstream.close_all()


async def test_call_validates_park_inputs_before_submission(make_daemon, handoff):
    calls: list[str] = []
    d = make_daemon(in_memory={"exp": make_exp(calls)})
    with pytest.raises(HandoffError, match="empty"):
        await d.call("exp", "quick", {"x": 1}, handoff=" ")
    with pytest.raises(KeyError, match="unknown waker"):
        await d.call("exp", "quick", {"x": 1}, handoff=handoff, waker="not-configured")
    assert calls == []


async def test_call_checks_hosted_quota_before_submission(make_daemon, handoff):
    calls: list[str] = []
    d = make_daemon(in_memory={"exp": make_exp(calls)})
    d.cfg.hosted.ticket_upstreams = ["exp"]
    d.cfg.hosted.max_open_parks_per_user = 1
    caller = Identity("acme", "alice", source="oidc")
    await d.park(handoff, {"kind": "timer", "in_seconds": 60}, identity=caller)
    with pytest.raises(ValueError, match="limit of 1 unfinished parks"):
        await d.call("exp", "quick", {"x": 1}, handoff=handoff, identity=caller)
    assert calls == []


async def test_failed_task_wakes_with_failed(make_daemon, fake_waker, handoff, origin):
    d = make_daemon(in_memory={"exp": make_exp()})
    r = await d.call("exp", "run_experiment", {"name": "a", "seconds": 0.5, "fail": True}, handoff=handoff, origin=origin, inline_wait_s=0.1)
    assert r["parked"] is True
    await asyncio.sleep(0.8)
    d.clock.advance(10)
    assert await d.tick() == 1
    assert d.store.get(r["parked_id"]).status == models.FAILED
    assert fake_waker.calls[0]["outcome"] == models.FAILED


async def test_input_required_against_real_task(make_daemon, fake_waker, handoff, origin):
    """answer() sends tasks/update the way fastmcp_tasks/client.py `_send_update` does."""
    from mcp.types import ElicitRequest, ElicitRequestFormParams, ElicitResult, InputRequiredResult
    from fastmcp import Context

    mcp = FastMCP("ask")
    mcp.add_extension(TasksExtension())

    @mcp.tool(task=True)
    async def with_question(ctx: Context) -> dict | InputRequiredResult:  # type: ignore[valid-type]
        """Asks once, then finishes."""
        if ctx.input_responses is None:
            await asyncio.sleep(0.3)
            return InputRequiredResult(
                result_type="input_required",
                input_requests={"ok": ElicitRequest(params=ElicitRequestFormParams(
                    message="proceed?", requested_schema={"type": "object", "properties": {"proceed": {"type": "boolean"}}}))},
            )
        ans = ctx.input_responses["ok"]
        assert isinstance(ans, ElicitResult)
        return {"proceeded": bool((ans.content or {}).get("proceed"))}

    d = make_daemon(in_memory={"ask": mcp})
    r = await d.call("ask", "with_question", {}, handoff=handoff, origin=origin, inline_wait_s=0.05)
    assert r["parked"] is True
    pid = r["parked_id"]
    for _ in range(20):
        await asyncio.sleep(0.1)
        d.clock.advance(10)
        await d.tick()
        if d.store.get(pid).status == models.INPUT_REQUIRED:
            break
    assert d.store.get(pid).status == models.INPUT_REQUIRED
    # The upstream publishes an opaque request key, not the tool's internal "ok" key.
    pending = (await d.resume(pid))["result"]["input_requests"]
    request_key, = pending
    await d.answer(pid, {request_key: {"proceed": True}})
    for _ in range(20):
        await asyncio.sleep(0.1)
        d.clock.advance(10)
        await d.tick()
        if d.store.get(pid).status == models.DONE:
            break
    assert d.store.get(pid).status == models.DONE
    assert d.store.get(pid).result == {"proceeded": True}

