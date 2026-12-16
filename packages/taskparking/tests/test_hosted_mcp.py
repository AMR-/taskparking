"""The hosted MCP endpoint (FastMCP streamable HTTP + API-token sign-in), end to end.

Exercise the installed FastMCP stack: sign-in, caller identity, per-user
isolation, and our own routes living next to /mcp in one app.
"""

from __future__ import annotations

import runpy
from pathlib import Path

import httpx2
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError

from taskparking.hosted import HostedServer, build_app
from taskparking.identity import StoredTokens


@pytest.fixture
async def hosted(make_daemon, cfg):
    cfg.hosted.enabled = True
    cfg.hosted.port = 0
    cfg.hosted.auth = "tokens"
    d = make_daemon()
    ts = StoredTokens(d.store, d.clock.now)
    alice, _ = ts.create("acme", "alice", email="alice@acme.example")
    bob, _ = ts.create("acme", "bob")
    srv = HostedServer(d, cfg, with_mcp=True)
    d.hosted = srv
    await srv.start()
    try:
        yield d, srv.base_url + cfg.hosted.mcp_path, alice, bob
    finally:
        await srv.stop()


def _data(res):
    return getattr(res, "data", None) if getattr(res, "data", None) is not None else res.structured_content


async def test_hosted_mcp_tools_are_signed_in_and_scoped(hosted, handoff):
    d, url, alice, bob = hosted
    async with Client(url, auth=alice) as c:
        names = {t.name for t in await c.list_tools()}
        assert {"park", "resume", "list_parked", "cancel_parked", "parking_status", "answer"} <= names
        st = _data(await c.call_tool("parking_status", {}))
        assert st["you"]["user"] == "alice" and st["you"]["tenant"] == "acme"
        out = _data(await c.call_tool("park", {"handoff": handoff, "wait_on": {"kind": "webhook"},
                                               "label": "Contract review"}))
        pid = out["parked_id"]
        assert out["webhook_url"].startswith("http://127.0.0.1:")
        listed = _data(await c.call_tool("list_parked", {}))
        listed = listed.get("result", listed) if isinstance(listed, dict) else listed
        assert [p["parked_id"] for p in listed] == [pid]
    assert d.store.get(pid).user_id == "alice"

    async with Client(url, auth=bob) as c:
        for park_id in (pid, "P-00000000"):
            with pytest.raises(ToolError) as error:
                await c.call_tool("resume", {"parked_id": park_id})
            assert f"no park {park_id!r}" in str(error.value)


async def test_hosted_mcp_rejects_missing_or_bad_tokens(hosted):
    _d, url, _alice, _bob = hosted
    async with httpx2.AsyncClient() as client:
        for headers in ({}, {"Authorization": "Bearer tp_not-a-real-token"}):
            res = await client.post(url, headers=headers, json={})
            assert res.status_code == 401


async def test_hosted_check_supports_signed_completion_without_printing_the_capability(hosted, capsys):
    d, url, alice, bob = hosted
    d.cfg.webhook_receiver.require_signature = True
    repo = Path(__file__).resolve().parents[3]
    check = runpy.run_path(str(repo / "examples/hosted/check_hosted.py"))

    await check["main"](url, alice, bob)

    parks = d.store.list()
    assert len(parks) == 1 and parks[0].status == "done"
    output = capsys.readouterr().out
    assert output.endswith("second user can't see it: OK\nOK\n")
    assert parks[0].webhook_token and parks[0].webhook_token not in output
    assert parks[0].webhook_secret and parks[0].webhook_secret not in output


async def test_relay_job_events_are_signed_in_and_scoped(hosted):
    """MCP Events on the hosted connector: a relay polls taskparking.relay_job with its token and
    sees only its own user's jobs. Needs fastmcp-events too."""
    from fastmcp_events import EventsClientExtension, list_events, poll_events_mcp

    d, url, alice, bob = hosted
    async with Client(url, auth=alice, extensions=[EventsClientExtension()]) as c:
        assert "taskparking.relay_job" in {e.name for e in await list_events(c)}
        first = await poll_events_mcp(c, "taskparking.relay_job", {"machine": "laptop-1"})
        assert first.events == [] and first.cursor is not None
        d.clock.advance(1)
        job = d.store.enqueue_relay_job("acme", "alice", "laptop-1", None, "notify", {}, d.clock.now())
        bob_job = d.store.enqueue_relay_job("acme", "bob", "laptop-1", None, "notify", {}, d.clock.now())
        second = await poll_events_mcp(c, "taskparking.relay_job", {"machine": "laptop-1"}, cursor=first.cursor)
        assert [e.event_id for e in second.events] == [job]
    async with Client(url, auth=bob, extensions=[EventsClientExtension()]) as c:
        mine = await poll_events_mcp(c, "taskparking.relay_job", {"machine": "laptop-1"}, cursor=first.cursor)
        assert [e.data["job_id"] for e in mine.events] == [bob_job]


@pytest.mark.parametrize(("mode", "host", "public_url", "error"), [
    (" n o n e ", "127.0.0.1", None, r"\[hosted\].auth must be"),
    ("tokens+tokens", "127.0.0.1", None, r"\[hosted\].auth must be"),
    (" \tNoNe\n", "0.0.0.0", None, "loopback host and no public_url"),
    (" \tNoNe\n", "127.0.0.1", "https://tp.example.com", "loopback host and no public_url"),
    ("none", "127.0.0.1", "http://127.0.0.1:8000", "loopback host and no public_url"),
    ("tokens", "127.0.0.1", "https://tp.example.com/mcp", "must be an HTTPS origin"),
])
async def test_bad_hosted_settings_fail_before_mount_and_listen(make_daemon, cfg, mode, host, public_url, error):
    cfg.hosted.auth, cfg.hosted.host, cfg.hosted.public_url = mode, host, public_url
    d = make_daemon()
    with pytest.raises(RuntimeError, match=error):
        build_app(d, cfg)
    with pytest.raises(RuntimeError, match=error):
        await HostedServer(d, cfg, with_mcp=False).start()


async def test_no_auth_mcp_allows_only_direct_loopback(make_daemon, cfg):
    cfg.hosted.auth = " \tNoNe\n"
    cfg.hosted.port = 0
    srv = HostedServer(make_daemon(), cfg)
    await srv.start()
    try:
        url = srv.base_url + "/mcp"
        async with Client(url) as mcp:
            who = _data(await mcp.call_tool("parking_status", {}))["you"]
            assert (who["user"], who["source"]) == ("anonymous", "anonymous")
        async with httpx2.AsyncClient() as client:
            for headers in ({"Host": "tp.example.com"}, {"Origin": "https://tp.example.com"},
                            {"X-Forwarded-Host": "tp.example.com"}, {"Forwarded": "host=tp.example.com"}):
                reply = await client.post(url, headers=headers, json={})
                assert reply.status_code == 403
                assert reply.json() == {"error": 'auth = "none" requires a direct loopback request'}
            reply = await client.post(srv.base_url + "/api/rpc", json={"method": "whoami"})
            assert reply.status_code == 401  # auth=none only applies to MCP, never RPC or relay.
    finally:
        await srv.stop()
