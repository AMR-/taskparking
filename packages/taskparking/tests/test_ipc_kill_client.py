"""The whole value proposition: the client (front) dies between park and completion;
the daemon finishes and wakes exactly once. Runs the real IPC server in-process."""

import asyncio
from unittest.mock import Mock

import pytest
from fastmcp import Client

from taskparking import models
from taskparking.daemon import Daemon
from taskparking.front import build_server
from taskparking.ipc import IpcClient, IpcError, IpcServer
from taskparking.store import Store


async def test_front_dies_daemon_still_wakes(cfg, clock, registry, fake_waker, handoff, origin, tmp_path):
    cfg.daemon.tick_seconds = 0.05
    d = Daemon(cfg=cfg, store=Store(tmp_path / "parked.sqlite"), clock=clock, wakers=registry)
    runner = asyncio.create_task(d.run())
    await asyncio.sleep(0.2)  # let it bind

    client = IpcClient(cfg.socket_path, cfg.port_file)
    await client.connect()
    ping = await client.call("ping")
    assert "fake" in ping["wakers"]
    out = await client.call("park", handoff=handoff, wait_on={"kind": "timer", "in_seconds": 30}, origin=origin)
    pid = out["parked_id"]
    await client.close()  # <- the agent session ends here

    clock.advance(60)
    for _ in range(40):
        await asyncio.sleep(0.05)
        if fake_waker.calls:
            break
    assert [c["parked_id"] for c in fake_waker.calls] == [pid]

    # a new "session" resumes it
    client2 = IpcClient(cfg.socket_path, cfg.port_file)
    r = await client2.call("resume", parked_id=pid)
    assert r["status"] == models.DONE and r["handoff"] == handoff
    assert (await client2.call("wait", parked_id=pid, max_seconds=1))["still_waiting"] is False
    await client2.call("shutdown")
    await client2.close()
    await asyncio.wait_for(runner, timeout=5)


async def test_ipc_errors_are_surfaced(cfg, clock, registry, tmp_path):
    cfg.daemon.tick_seconds = 0.05
    d = Daemon(cfg=cfg, store=Store(":memory:"), clock=clock, wakers=registry)
    runner = asyncio.create_task(d.run())
    await asyncio.sleep(0.2)
    client = IpcClient(cfg.socket_path, cfg.port_file)

    with pytest.raises(IpcError, match="no park"):
        await client.call("resume", parked_id="P-nope")
    with pytest.raises(IpcError, match="unknown method"):
        await client.call("rm_rf")
    await client.call("shutdown")
    await client.close()
    await asyncio.wait_for(runner, timeout=5)


async def test_cancelled_ipc_call_discards_connection(cfg):
    received = asyncio.Event()
    release = asyncio.Event()

    async def handle(method, params):
        if method == "slow":
            received.set()
            await release.wait()
        return method

    server = IpcServer(handle, cfg.socket_path, cfg.port_file)
    await server.start()
    client = IpcClient(cfg.socket_path, cfg.port_file)
    pending = asyncio.create_task(client.call("slow"))
    try:
        await asyncio.wait_for(received.wait(), timeout=5)
        pending.cancel()
        with pytest.raises(asyncio.CancelledError):
            await pending
        release.set()
        assert await asyncio.wait_for(client.call("fast"), timeout=5) == "fast"
    finally:
        release.set()
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)
        await client.close()
        await server.stop()


async def test_ipc_rejects_mismatched_response_id(cfg):
    client = IpcClient(cfg.socket_path, cfg.port_file)
    reader = asyncio.StreamReader()
    reader.feed_data(b'{"id": 0, "result": "wrong response"}\n')
    writer = Mock(spec=asyncio.StreamWriter)
    client._reader, client._writer = reader, writer

    with pytest.raises(IpcError, match="mismatched response ID"):
        await client.call("ping")
    writer.close.assert_called_once()


async def test_front_resume_does_not_wait_for_pending_wait(cfg):
    started = asyncio.Event()
    release = asyncio.Event()

    async def handle(method, params):
        if method == "wait":
            started.set()
            await release.wait()
        return {"method": method}

    server = IpcServer(handle, cfg.socket_path, cfg.port_file)
    await server.start()
    try:
        async with Client(build_server(cfg)) as mcp:
            waiting = asyncio.create_task(mcp.call_tool("wait", {"parked_id": "P-test"}))
            try:
                await asyncio.wait_for(started.wait(), timeout=5)
                result = await asyncio.wait_for(
                    mcp.call_tool("resume", {"parked_id": "P-test"}), timeout=5
                )
                assert result.data == {"method": "resume"}
                assert not waiting.done()
            finally:
                release.set()
                await asyncio.gather(waiting, return_exceptions=True)
    finally:
        await server.stop()
