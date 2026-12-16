import json
import sqlite3
from contextlib import closing
from pathlib import Path
import pytest
from mcp.types import CallToolResult

from taskparking import models, upstream
from taskparking.config import UpstreamSpec
from taskparking.identity import Identity
from taskparking.store import Store

TICKET = {
    "kind": "ticket",
    "server": "work",
    "tool": "check",
    "args": {"ticket": "same-id"},
}
PROJECT_A = "https://a.example.test/mcp"
PROJECT_B = "https://b.example.test/mcp"


def project(path: Path, url: str, **fields):
    path.mkdir(exist_ok=True)
    (path / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"work": {"url": url, **fields}}})
    )
    return {"cwd": str(path)}


@pytest.fixture
def clients(monkeypatch):
    opened = []
    calls = []

    class Client:
        def __init__(self, spec):
            self.spec = spec

        async def __aenter__(self):
            opened.append(self.spec.url)

        async def __aexit__(self, *exc):
            pass

        async def call_tool_mcp(self, name, args, **kwargs):
            calls.append((self.spec.url, name, args))
            return CallToolResult(content=[], structuredContent={"status": "done", "result": self.spec.url})

    monkeypatch.setattr(upstream, "build_transport", lambda spec: spec)
    monkeypatch.setattr(upstream, "_make_client", Client)
    return opened, calls


async def test_same_name_routes_by_origin_and_survives_restart(
    make_daemon, cfg, clock, handoff, tmp_path, clients
):
    cfg.discovery.project_mcp_json = True
    a = project(tmp_path / "a", PROJECT_A)
    b = project(tmp_path / "b", PROJECT_B)
    db = tmp_path / "parked.sqlite"

    d = make_daemon(store=Store(db))
    # Open a live connection in A before creating B's park.
    pa = (await d.park(handoff, TICKET, origin=a))["parked_id"]
    await d.upstream.client(d.watcher.upstream_for(d.store.get(pa)))
    pb = (await d.park(handoff, TICKET, origin=b))["parked_id"]
    await d.upstream.client(d.watcher.upstream_for(d.store.get(pb)))
    assert clients[0] == [PROJECT_A, PROJECT_B]
    original = {pid: d.store.get(pid).upstream_binding for pid in (pa, pb)}
    assert original[pa] != original[pb]
    assert await d.discover() == []
    assert [entry["name"] for entry in await d.discover(a["cwd"])] == ["work"]
    await d.upstream.close_all()
    d.store.close()

    # No discovery request or caller re-registers their cwd on this daemon.
    restarted = make_daemon(store=Store(db))
    clock.advance(10)
    assert await restarted.tick() == 2
    assert [restarted.store.get(pid).result for pid in (pa, pb)] == [
        PROJECT_A,
        PROJECT_B,
    ]
    assert {
        pid: restarted.store.get(pid).upstream_binding for pid in (pa, pb)
    } == original
    assert sorted(clients[1]) == [
        (url, "check", {"ticket": "same-id"}) for url in (PROJECT_A, PROJECT_B)
    ]
    restarted.store.close()


async def test_changed_definition_blocks_even_with_open_client(
    make_daemon, cfg, clock, handoff, tmp_path, clients
):
    cfg.discovery.project_mcp_json = True
    url = f"{PROJECT_A}/literal-capability"
    a = project(
        tmp_path / "a", url, headers={"Authorization": "literal-initial-secret"}
    )
    d = make_daemon()
    p = d.store.get((await d.park(handoff, TICKET, origin=a))["parked_id"])
    await d.upstream.client(d.watcher.upstream_for(p))
    assert d.store.active_for_upstream_binding(p.upstream_binding) == 1
    assert "literal-" not in repr(p.to_row())
    assert "literal-" not in repr(await d.discover(a["cwd"]))
    assert "upstream_binding" not in p.public()

    project(Path(a["cwd"]), url, headers={"Authorization": "another-secret"})
    clock.advance(10)
    assert await d.tick() == 0
    fresh = d.store.get(p.id)
    assert fresh.status == models.BLOCKED_AUTH and "binding changed" in fresh.last_error
    assert fresh.upstream_binding == p.upstream_binding
    assert clients == ([url], [])


async def test_legacy_rows_use_only_recorded_scope(
    make_daemon, cfg, clock, handoff, tmp_path, clients
):
    cfg.discovery.project_mcp_json = True
    a = project(tmp_path / "a", PROJECT_A)
    b = project(tmp_path / "b", PROJECT_B)
    db = tmp_path / "legacy.sqlite"
    d = make_daemon(store=Store(db))
    for pid, cwd in [("scoped", a["cwd"]), ("unscoped", None)]:
        d.store.insert(
            models.Parked(
                id=pid,
                created_at=clock.now(),
                handoff=handoff,
                wait_kind=models.WAIT_TICKET,
                cwd=cwd,
                upstream_server="work",
                check_tool="check",
            )
        )
    d.store.close()

    # Reopen the prior schema (without the three migrated columns).
    with closing(sqlite3.connect(db)) as conn:
        with conn:
            conn.execute("DROP INDEX parked_upstream_binding_idx")
            for column in ("upstream_scope", "upstream_cwd", "upstream_binding"):
                conn.execute(f"ALTER TABLE parked DROP COLUMN {column}")
    restarted = make_daemon(store=Store(db))
    assert await restarted.discover(b["cwd"]) == [
        {"name": "work", "kind": "http", "source": "project_mcp_json"}
    ]
    assert await restarted.tick() == 1
    scoped = restarted.store.get("scoped")
    assert (scoped.result, scoped.upstream_scope) == (PROJECT_A, "local")
    assert Path(scoped.upstream_cwd) == Path(a["cwd"]).resolve()
    assert scoped.upstream_binding
    unscoped = restarted.store.get("unscoped")
    assert unscoped.status == models.WAITING and not unscoped.upstream_binding
    assert clients[0] == [PROJECT_A]
    restarted.store.close()


async def test_hosted_requires_explicit_config_and_current_allowlist(
    make_daemon, cfg, clock, handoff, monkeypatch, clients
):
    def forbid_discovery(*args):
        pytest.fail("hosted resolution must never read discovery sources")

    monkeypatch.setattr("taskparking.daemon.discover_all", forbid_discovery)
    cfg.hosted.ticket_upstreams = ["work"]
    caller = Identity("team", "person", source="oidc")
    origin = {"cwd": "caller supplied path"}
    d = make_daemon()
    for wait_on in (
        TICKET,
        {"kind": "task", "server": "work", "task_id": "t"},
        {"kind": "event", "server": "work", "name": "finished"},
    ):
        with pytest.raises(ValueError, match=r"explicit \[upstreams\.work\]"):
            await d.park(handoff, wait_on, origin=origin, identity=caller)
    with pytest.raises(ValueError, match="explicit"):
        await d.call("work", "check", origin=origin, identity=caller)
    d.store.insert(
        models.Parked(
            id="legacy-hosted",
            created_at=clock.now(),
            handoff=handoff,
            wait_kind=models.WAIT_TICKET,
            tenant=caller.tenant,
            user_id=caller.user,
            cwd=origin["cwd"],
            upstream_server="work",
            check_tool="check",
        )
    )
    assert await d.tick() == 0
    assert d.store.get("legacy-hosted").status == models.BLOCKED_AUTH

    cfg.upstreams["work"] = UpstreamSpec("work", url=PROJECT_A)
    first = d.store.get(
        (await d.park(handoff, TICKET, origin=origin, identity=caller))["parked_id"]
    )
    second = d.store.get((await d.park(handoff, TICKET, identity=caller))["parked_id"])
    assert first.upstream_cwd is None and first.upstream_scope == "hosted"
    assert first.upstream_binding == second.upstream_binding
    await d.upstream.client(d.watcher.upstream_for(first))
    cfg.hosted.ticket_upstreams = []
    clock.advance(10)
    assert await d.tick() == 0
    assert all(d.store.get(p.id).status == models.BLOCKED_AUTH for p in (first, second))
    assert clients == ([PROJECT_A], [])


async def test_task_attach_and_cached_handle_cannot_switch_project(
    make_daemon, cfg, clock, handoff, tmp_path, monkeypatch
):
    cfg.discovery.project_mcp_json = True
    a = project(tmp_path / "a", PROJECT_A)
    b = project(tmp_path / "b", PROJECT_B)
    d = make_daemon()
    handle_calls = []

    class Handle:
        task_id = "same-id"

        async def wait(self, **kwargs):
            return "working"

        async def cancel(self):
            handle_calls.append("cancel")

        async def status(self):
            handle_calls.append("status")

    async def submit(route, tool, args):
        assert route.spec.url == PROJECT_A
        return upstream.ToolSubmission(task=Handle())

    monkeypatch.setattr(d.upstream, "submit_tool", submit)
    detached = await d.call("work", "start", origin=a, inline_wait_s=0)
    with pytest.raises(ValueError, match="binding changed"):
        await d.park(handoff, detached["wait_on"], origin=b)
    one = await d.call("work", "start", handoff=handoff, origin=a, inline_wait_s=0)
    two = await d.call("work", "start", handoff=handoff, origin=a, inline_wait_s=0)
    three = await d.call("work", "start", handoff=handoff, origin=a, inline_wait_s=0)
    assert all(item["parked_id"] in d.watcher.handles for item in (one, two, three))
    d.store.transition(three["parked_id"], models.WAITING, models.INPUT_REQUIRED)
    project(Path(a["cwd"]), PROJECT_B)
    with pytest.raises(upstream.UpstreamBindingError, match="binding changed"):
        await d.answer(three["parked_id"], {"question": {"answer": "yes"}})
    await d.cancel(one["parked_id"])
    clock.advance(10)
    assert await d.tick() == 0
    assert d.store.get(two["parked_id"]).status == models.BLOCKED_AUTH
    assert handle_calls == []
