"""`call` path: a Tasks-only upstream (fastmcp-tasks), parked by the daemon. Needs fastmcp + fastmcp-tasks.

VERIFY on first run: that FastMCP's in-memory transport negotiates the 2026-07-28 protocol so
Tasks work without a subprocess. If not, point this test at a Streamable HTTP server instead."""

import asyncio

import pytest

pytest.importorskip("fastmcp")
pytest.importorskip("fastmcp_tasks")
from fastmcp import FastMCP  # noqa: E402
from fastmcp_tasks import TasksExtension  # noqa: E402

from taskparking import models  # noqa: E402


def make_exp() -> FastMCP:
    mcp = FastMCP("exp")
    mcp.add_extension(TasksExtension())

    @mcp.tool(task=True)
    async def run_experiment(name: str, seconds: float = 1.0, fail: bool = False) -> dict:
        """Run."""
        await asyncio.sleep(seconds)
        if fail:
            raise RuntimeError("detector saturated")
        return {"experiment": name, "value": 0.42}

    @mcp.tool
    async def quick(x: int) -> int:
        """Not a task."""
        return x * 2

    return mcp


async def test_call_returns_inline_when_fast(make_daemon, origin):
    d = make_daemon(in_memory={"exp": make_exp()})
    r = await d.call("exp", "run_experiment", {"name": "a", "seconds": 0.05}, origin=origin, inline_wait_s=5)
    assert r["parked"] is False and r["result"]["value"] == 0.42


async def test_call_non_task_tool_falls_through(make_daemon, origin):
    d = make_daemon(in_memory={"exp": make_exp()})
    r = await d.call("exp", "quick", {"x": 21}, origin=origin, inline_wait_s=1)
    assert r["parked"] is False and r["result"] == 42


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


async def test_call_requires_handoff_to_park(make_daemon, origin):
    from taskparking.handoff import HandoffError

    d = make_daemon(in_memory={"exp": make_exp()})
    with pytest.raises(HandoffError):
        await d.call("exp", "run_experiment", {"name": "a", "seconds": 1.0}, origin=origin, inline_wait_s=0.1)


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

