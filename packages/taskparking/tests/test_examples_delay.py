"""delay-server against the daemon (ticket path + callback push). Needs fastmcp (the server imports it)."""

import asyncio
import importlib.util
from pathlib import Path

import pytest

fastmcp = pytest.importorskip("fastmcp")

from taskparking import models  # noqa: E402
from taskparking.config import WebhookReceiverConfig  # noqa: E402

ROOT = Path(__file__).resolve().parents[3]
CHECK = ROOT / "examples" / "agent_guide" / "check.py"


def load_delay_server(tmp_path, monkeypatch):
    monkeypatch.setenv("DELAY_DB", str(tmp_path / "delay.sqlite"))
    monkeypatch.setenv("MAX_DELAY_S", "100")
    monkeypatch.setenv("DELAY_CALLBACKS", "local")  # the test receiver is http://127.0.0.1
    spec = importlib.util.spec_from_file_location("delay_server", ROOT / "examples" / "delay_server" / "server.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


async def test_delay_ticket_park_round_trip(make_daemon, fake_waker, handoff, origin, tmp_path, monkeypatch):
    ds = load_delay_server(tmp_path, monkeypatch)
    d = make_daemon(in_memory={"delay-server": ds.mcp})
    t = await d.upstream.call_tool("delay-server", "start_delay", {"seconds": 0.3, "payload": {"order": 1}})
    out = await d.park(handoff, {"kind": "ticket", "server": "delay-server", "tool": "check_ticket",
                                 "args": {"ticket_id": t["ticket_id"]}, "poll_interval_s": 0.01}, origin=origin)
    d.clock.advance(1)
    assert await d.tick() == 0
    await asyncio.sleep(0.4)
    d.clock.advance(1)
    assert await d.tick() == 1
    p = d.store.get(out["parked_id"])
    assert p.status == models.DONE and p.result["payload"] == {"order": 1} and p.result["late_by_s"] < 1


async def test_delay_limits_and_now(make_daemon, tmp_path, monkeypatch):
    ds = load_delay_server(tmp_path, monkeypatch)
    d = make_daemon(in_memory={"delay-server": ds.mcp})
    n = await d.upstream.call_tool("delay-server", "now", {})
    assert n["max_delay_s"] == 100
    ticket = await d.upstream.call_tool("delay-server", "start_delay", {"seconds": 1000})
    assert ticket["status"] == "pending"
    async with asyncio.timeout(2):
        while True:
            status = await d.upstream.call_tool("delay-server", "check_ticket",
                                                {"ticket_id": ticket["ticket_id"]})
            if status["status"] != "pending":
                break
            await asyncio.sleep(0.01)
    assert status["status"] == "failed"
    assert "MAX_DELAY_S" in status["error"]


async def test_delay_callback_completes_webhook_park(cfg, make_daemon, fake_waker, handoff, origin, tmp_path, monkeypatch):
    ds = load_delay_server(tmp_path, monkeypatch)
    cfg.webhook_receiver = WebhookReceiverConfig(enabled=True, host="127.0.0.1", port=0)
    d = make_daemon(in_memory={"delay-server": ds.mcp})
    await d.webhooks.start()
    try:
        out = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        # the park's `callback` values: a signed ticket.finished event (convention level 3, v1.2)
        ticket = await d.upstream.call_tool("delay-server", "start_delay",
                                            {"seconds": 0.2, "payload": {"build": 88}, **out["callback"]})
        for _ in range(30):
            await asyncio.sleep(0.1)
            if d.store.get(out["parked_id"]).status == models.DONE:
                break
        p = d.store.get(out["parked_id"])
        assert p.status == models.DONE
        terminal = await d.upstream.call_tool("delay-server", "check_ticket", {"ticket_id": ticket["ticket_id"]})
        assert terminal["status"] == "done"
        assert p.result == terminal["result"]
        assert p.result["payload"] == {"build": 88}
        assert [c["parked_id"] for c in fake_waker.calls] == [p.id]
    finally:
        await d.webhooks.stop()


async def test_delay_server_conforms_to_level_2(tmp_path, monkeypatch):
    """The reference server must pass the checker that third-party servers are told to run."""
    from fastmcp import Client

    from taskparking.conformance import FastMCPCaller, run_checks

    ds = load_delay_server(tmp_path, monkeypatch)
    async with Client(ds.mcp) as c:
        r = await run_checks(FastMCPCaller(c), "delay-server", "start_delay", {"seconds": 0.3, "payload": {"x": 1}},
                             timeout_s=10)
    assert r.passed, r.text()
    assert r.level >= 2


async def test_delay_server_continuation_in_check_and_callback(cfg, make_daemon, handoff, origin, tmp_path, monkeypatch):
    """Convention v1.1: start_delay accepts `continuation`; check_ticket and the callback return it."""
    from fastmcp import Client

    from taskparking.conformance import FastMCPCaller, run_checks

    ds = load_delay_server(tmp_path, monkeypatch)
    async with Client(ds.mcp) as c:
        r = await run_checks(FastMCPCaller(c), "delay-server", "start_delay", {"seconds": 0.2}, timeout_s=10,
                             check_continuation=True)
    assert r.passed and r.level >= 2, r.text()

    cfg.webhook_receiver = WebhookReceiverConfig(enabled=True, host="127.0.0.1", port=0)
    d = make_daemon(in_memory={"delay-server": ds.mcp})
    await d.webhooks.start()
    try:
        out = await d.park(handoff, {"kind": "webhook"}, origin=origin)
        await d.upstream.call_tool("delay-server", "start_delay",
                                   {"seconds": 0.1, "payload": {"k": 1}, "callback_url": out["webhook_url"],
                                    "continuation": "step-3"})
        for _ in range(30):
            await asyncio.sleep(0.1)
            if d.store.get(out["parked_id"]).status == models.DONE:
                break
        # The event's data carried ticket_id + continuation; the receiver unwrapped it to the bare result.
        assert d.store.get(out["parked_id"]).result["payload"] == {"k": 1}
    finally:
        await d.webhooks.stop()
