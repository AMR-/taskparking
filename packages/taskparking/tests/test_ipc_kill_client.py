"""The whole value proposition: the client (front) dies between park and completion;
the daemon finishes and wakes exactly once. Runs the real IPC server in-process."""

import asyncio

from taskparking import models
from taskparking.daemon import Daemon
from taskparking.ipc import IpcClient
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
    from taskparking.ipc import IpcError
    import pytest

    with pytest.raises(IpcError, match="no park"):
        await client.call("resume", parked_id="P-nope")
    with pytest.raises(IpcError, match="unknown method"):
        await client.call("rm_rf")
    await client.call("shutdown")
    await client.close()
    await asyncio.wait_for(runner, timeout=5)
