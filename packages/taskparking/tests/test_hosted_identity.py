"""Hosted profile: API tokens, claims -> identity, per-user scoping, the /api/rpc dispatcher."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from taskparking import models
from taskparking.config import HostedConfig
from taskparking.hosted import rpc_dispatch
from taskparking.identity import AccessDenied, Identity, IdentityError, StoredTokens, bearer, identity_from_claims
from taskparking.store import Store

ALICE = Identity("acme", "alice", email="alice@acme.example", source="token")
BOB = Identity("acme", "bob", source="token")
EVE = Identity("evilcorp", "alice", source="token")  # same user id, other company


def test_tokens_hashed_at_rest_and_revocable(tmp_path):
    store = Store(tmp_path / "store.sqlite")
    ts = StoredTokens(store)
    token, rec = ts.create("acme", "alice", email="alice@acme.example", label="laptop")
    assert token.startswith("tp_") and len(token) > 40
    raw = store._one("SELECT token_hash FROM api_tokens")["token_hash"]
    assert token != raw and rec.hash == raw
    who = ts.verify(token)
    assert (who.tenant, who.user, who.email, who.source) == ("acme", "alice", "alice@acme.example", "token")
    assert ts.verify(token + "x") is None and ts.verify("") is None and ts.verify("Bearer " + token) is None
    assert "hash" not in ts.list()[0]
    assert ts.revoke(rec.id) and ts.revoke(rec.id)  # idempotent
    with pytest.raises(AccessDenied, match="revoked"):
        ts.verify(token)
    store.close()


def test_token_tenant_rules():
    store = Store()
    ts = StoredTokens(store)
    for bad in ("local", "../x", "", "a b"):
        with pytest.raises(IdentityError):
            ts.create(bad, "u")
    store.close()


def test_bearer_parsing():
    assert bearer("Bearer abc") == "abc" and bearer("bearer  abc ") == "abc"
    assert bearer("Basic abc") is None and bearer(None) is None and bearer("Bearer ") is None


def test_identity_from_claims():
    h = HostedConfig()
    i = identity_from_claims({"tid": "t-1", "oid": "o-1", "preferred_username": "a@x", "name": "A"}, h)
    assert (i.tenant, i.user, i.email, i.name, i.source) == ("t-1", "o-1", "a@x", "A", "oidc")
    i = identity_from_claims({"sub": "s-1"}, h)
    assert (i.tenant, i.user) == ("default", "s-1")
    i = identity_from_claims({"tp_tenant": "ignored", "tp_user": "ignored", "tid": "acme", "oid": "alice"}, h)
    assert (i.tenant, i.user, i.source) == ("acme", "alice", "oidc")
    with pytest.raises(IdentityError):
        identity_from_claims({"tid": "t-1"}, h)  # no user
    with pytest.raises(IdentityError):
        identity_from_claims({"tid": ["t-1"], "oid": "alice"}, h)
    with pytest.raises(IdentityError):
        identity_from_claims({"tid": "t-1", "oid": ["alice"], "sub": "s-1"}, h)
    with pytest.raises(IdentityError):
        identity_from_claims({"tid": "local", "oid": "x"}, h)  # reserved tenant
    h.allowed_tenants = ["t-1"]
    with pytest.raises(IdentityError, match="not allowed"):
        identity_from_claims({"tid": "t-2", "oid": "x"}, h)


async def test_parks_are_scoped_to_their_owner(make_daemon, handoff):
    d = make_daemon()
    a = await d.park(handoff, {"kind": "webhook"}, origin={"agent": "unknown"}, identity=ALICE, label="A's")
    b = await d.park(handoff, {"kind": "timer", "in_seconds": 60}, origin={"agent": "unknown"}, identity=BOB)
    pa = d.store.get(a["parked_id"])
    assert (pa.tenant, pa.user_id, pa.user_email, pa.platform) == ("acme", "alice", "alice@acme.example", "unknown")
    for other in (BOB, EVE):
        for call in ("resume", "cancel", "notifications", "retry_wake"):
            with pytest.raises(KeyError):
                await getattr(d, call)(a["parked_id"], identity=other)
        with pytest.raises(KeyError):
            await d.park_note(a["parked_id"], handoff, identity=other)
        with pytest.raises(KeyError):
            await d.answer(a["parked_id"], {}, identity=other)
    assert [p["parked_id"] for p in await d.list(identity=ALICE)] == [a["parked_id"]]
    assert [p["parked_id"] for p in await d.list(identity=BOB)] == [b["parked_id"]]
    assert await d.list(identity=EVE) == []
    assert len(await d.list()) == 2  # the local socket owner (admin) sees everything
    assert len(await d.list(tenant="acme", user="bob")) == 1
    assert (await d.resume(a["parked_id"], identity=ALICE))["label"] == "A's"


async def test_hosted_callers_cannot_use_daemon_credentials_or_local_commands(make_daemon, handoff):
    d = make_daemon()
    with pytest.raises(ValueError, match="ticket_upstreams"):
        await d.park(handoff, {"kind": "ticket", "server": "admin-db", "tool": "drop"}, identity=ALICE)
    with pytest.raises(ValueError, match="ticket_upstreams"):
        await d.call("admin-db", "drop", {}, identity=ALICE)
    with pytest.raises(ValueError, match="command waker runs on your own computer"):
        await d.park(handoff, {"kind": "webhook"}, waker="command", identity=ALICE)
    with pytest.raises(ValueError, match="only for agents parking from a laptop"):
        await d.park(handoff, {"kind": "webhook"}, waker="relay", identity=ALICE)
    with pytest.raises(ValueError, match="only for hosted parks"):
        await d.park(handoff, {"kind": "webhook"}, waker="relay")
    out = await d.park(handoff, {"kind": "webhook"}, waker="command", identity=ALICE,
                       origin={"agent": "claude", "session_id": "s1", "cwd": "/home/a/p", "machine": "lap-1"})
    p = d.store.get(out["parked_id"])
    assert (p.waker, p.origin_machine, p.platform) == ("relay", "lap-1", "local")
    with pytest.raises(ValueError, match="machine"):
        await d.park(handoff, {"kind": "webhook"}, identity=ALICE, origin={"machine": "--evil"})


async def test_named_targets_are_validated_at_park_time(make_daemon, cfg, handoff):
    cfg.targets = {"gpt": {"type": "chatgpt", "trigger_id": "agtch_1", "token": "${T}"},
                   "broken": {"type": "chatgpt"}}
    d = make_daemon()
    out = await d.park(handoff, {"kind": "webhook"}, waker="gpt", identity=ALICE)
    assert d.store.get(out["parked_id"]).platform == "chatgpt"
    with pytest.raises(ValueError, match="needs"):
        await d.park(handoff, {"kind": "webhook"}, waker="broken", identity=ALICE)
    with pytest.raises(KeyError, match="available"):
        await d.park(handoff, {"kind": "webhook"}, waker="nope", identity=ALICE)


async def test_rpc_dispatch_takes_identity_from_the_token_only(make_daemon, handoff):
    d = make_daemon()
    code, out = await rpc_dispatch(d, ALICE, {"method": "park", "params": {
        "handoff": handoff, "wait_on": {"kind": "webhook"}, "identity": {"tenant": "x"}, "tenant": "x", "user": "y"}})
    assert code == 200 and out["ok"], out
    pid = out["result"]["parked_id"]
    assert d.store.get(pid).user_id == "alice"
    code, out = await rpc_dispatch(d, BOB, {"method": "resume", "params": {"parked_id": pid}})
    assert code == 404 and not out["ok"]
    code, out = await rpc_dispatch(d, ALICE, {"method": "list", "params": {"tenant": "acme", "user": "bob"}})
    assert code == 200 and [p["parked_id"] for p in out["result"]] == [pid]
    for bad in ({"method": "shutdown"}, {"method": "notify_test"}, {"method": "deliver_webhook"}, {"x": 1}, [],
                {"method": "park", "params": []}):
        code, out = await rpc_dispatch(d, ALICE, bad)
        assert code == 400 and not out["ok"]
    code, out = await rpc_dispatch(d, ALICE, {"method": "park", "params": {"handoff": handoff, "wait_on": {"kind": "x"}}})
    assert code == 400 and "wait_on.kind" in out["error"]
    code, out = await rpc_dispatch(d, ALICE, {"method": "whoami"})
    assert out["result"]["user"] == "alice"


async def test_ipc_cannot_pass_an_identity(make_daemon, handoff):
    d = make_daemon()
    out = await d.handle("park", {"handoff": handoff, "wait_on": {"kind": "webhook"},
                                  "identity": SimpleNamespace(tenant="acme", user="alice", is_local=False)})
    p = d.store.get(out["parked_id"])
    assert (p.tenant, p.user_id) == (models.LOCAL_TENANT, models.LOCAL_USER)


async def test_open_park_cap_per_user(make_daemon, cfg, handoff):
    cfg.hosted.max_open_parks_per_user = 2
    d = make_daemon()
    for _ in range(2):
        await d.park(handoff, {"kind": "webhook"}, identity=ALICE)
    with pytest.raises(ValueError, match="unfinished parks"):
        await d.park(handoff, {"kind": "webhook"}, identity=ALICE)
    await d.park(handoff, {"kind": "webhook"}, identity=BOB)  # per user
    await d.park(handoff, {"kind": "webhook"})  # the local owner has no cap
    first = (await d.list(identity=ALICE))[0]["parked_id"]
    await d.cancel(first, identity=ALICE)
    await d.park(handoff, {"kind": "webhook"}, identity=ALICE)
