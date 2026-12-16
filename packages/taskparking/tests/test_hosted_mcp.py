"""The hosted MCP endpoint (FastMCP streamable HTTP + API-token sign-in), end to end.

Needs FastMCP installed (skipped otherwise). This is the test that proves the
FastMCP glue in hosted.py / hosted_auth.py against the version you installed:
sign-in, reading the caller's identity inside tools, per-user isolation, and
our own routes living next to /mcp in one app.
"""

from __future__ import annotations

import runpy
from pathlib import Path

import pytest

fastmcp = pytest.importorskip("fastmcp")

from fastmcp import Client  # noqa: E402

from taskparking.hosted import HostedServer  # noqa: E402
from taskparking.identity import StoredTokens  # noqa: E402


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
        res = await c.call_tool("resume", {"parked_id": pid}, raise_on_error=False)
        assert res.is_error  # not bob's park: looks exactly like a missing one


async def test_hosted_mcp_rejects_missing_or_bad_tokens(hosted):
    _d, url, _alice, _bob = hosted
    for auth in (None, "tp_not-a-real-token"):
        with pytest.raises(Exception):  # 401 during the MCP handshake
            async with Client(url, auth=auth) as c:
                await c.list_tools()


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
    pytest.importorskip("fastmcp_events")
    from fastmcp_events import EventsClientExtension, list_events, poll_events_mcp

    d, url, alice, bob = hosted
    async with Client(url, auth=alice, extensions=[EventsClientExtension()]) as c:
        assert "taskparking.relay_job" in {e.name for e in await list_events(c)}
        first = await poll_events_mcp(c, "taskparking.relay_job", {"machine": "laptop-1"})
        assert first.events == [] and first.cursor is not None
        d.clock.advance(1)
        job = d.store.enqueue_relay_job("acme", "alice", "laptop-1", None, "notify", {}, d.clock.now())
        d.store.enqueue_relay_job("acme", "bob", None, None, "notify", {}, d.clock.now())
        second = await poll_events_mcp(c, "taskparking.relay_job", {"machine": "laptop-1"}, cursor=first.cursor)
        assert [e.event_id for e in second.events] == [job]
    async with Client(url, auth=bob, extensions=[EventsClientExtension()]) as c:
        mine = await poll_events_mcp(c, "taskparking.relay_job", {"machine": "laptop-9"}, cursor=first.cursor)
        assert [e.data["job_id"] for e in mine.events] != [job]
