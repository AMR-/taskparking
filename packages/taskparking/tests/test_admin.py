"""Admin API against the hosted listener, including public-surface isolation."""

import asyncio
import json
import logging
import urllib.error
import urllib.request
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet

from taskparking import models, stored_targets
from taskparking.config import UpstreamSpec
from taskparking.hosted import HostedServer
from taskparking.identity import _hash
from taskparking.models import Parked

KEY = "test-admin-credential"


async def request(srv, method, path, body=None, token=KEY, **headers):
    def run():
        if token:
            headers["Authorization"] = f"Bearer {token}"
        if body is not None:
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(srv.base_url + path, method=method, headers=headers,
                                     data=json.dumps(body).encode() if body is not None else None)
        try:
            response = urllib.request.urlopen(req, timeout=5)
        except urllib.error.HTTPError as error:
            response = error
        with response:
            return response.status, json.loads(response.read())

    return await asyncio.to_thread(run)


def server(make_daemon, cfg, *, mcp=False, enabled=True):
    cfg.hosted.port = 0
    cfg.hosted.auth = "tokens"
    cfg.hosted.admin.enabled = enabled
    cfg.hosted.admin.token_hash = _hash(KEY)
    return HostedServer(make_daemon(), cfg, with_mcp=mcp)


async def test_admin_disabled_and_untrusted_peer(make_daemon, cfg):
    srv = server(make_daemon, cfg, enabled=False)
    await srv.start()
    try:
        assert (await request(srv, "GET", "/admin/stats"))[0] == 404
    finally:
        await srv.stop()

    cfg.hosted.admin.allow_from = ["192.0.2.0/24"]
    srv = server(make_daemon, cfg)
    await srv.start()
    try:
        assert (await request(srv, "GET", "/admin/stats", **{"X-Forwarded-For": "192.0.2.1"}))[0] == 404
        assert (await request(srv, "GET", "/healthz"))[0] == 200
    finally:
        await srv.stop()


async def test_admin_account_quotas_keep_existing_wake_targets(make_daemon, cfg, clock, handoff, monkeypatch):
    from fastmcp import Client
    from fastmcp.exceptions import ToolError

    cfg.hosted.max_park_hours = 1
    cfg.hosted.max_wake_targets = 1
    monkeypatch.setattr(stored_targets, "validate_public_https", lambda *_: None)
    monkeypatch.setattr(stored_targets, "post_public_https", lambda *_args, **_kw: 200)
    srv = server(make_daemon, cfg, mcp=True)
    await srv.start()
    try:
        body = {"tenant": "company", "user_id": "alex", "email": "alex@example.org",
                "max_open_parks": 5, "max_park_hours": 3, "max_wake_targets": -1}
        base = "/admin/users/company/alex"
        for field, invalid in (("max_open_parks", -1), ("max_park_hours", 0), ("max_park_hours", True),
                               ("max_wake_targets", -2), ("max_wake_targets", 1.5),
                               ("max_wake_targets", 2**31)):
            payload = {field: invalid}
            status, error = await request(srv, "POST", "/admin/users", {**body, **payload})
            assert status == 400 and field in error["error"]
        status, created = await request(srv, "POST", "/admin/users", body)
        assert status == 201 and all(created["user"][k] == v for k, v in body.items())
        token = created["token"]
        assert (await request(srv, "PATCH", base, {"max_park_hours": -1}))[0] == 400
        assert (await request(srv, "PATCH", base, {"max_wake_targets": False}))[0] == 400

        args = {"handoff": handoff, "wait_on": {"kind": "webhook"}, "expires_in_hours": 3}
        async with Client(srv.base_url + "/mcp", auth=token) as client:
            p = (await client.call_tool("park", args)).data
            assert srv.daemon.store.get(p["parked_id"]).expires_at == clock.now() + 3 * 3600
            with pytest.raises(ToolError, match="account limit of 3 hours"):
                await client.call_tool("park", {**args, "expires_in_hours": 4})

        dest = {"kind": "target", "type": "webhook", "spec": {"url": "https://wake.example.org"}}
        targets = base + "/targets/"
        one, two, route = targets + "one", targets + "two", targets + "route"
        assert (await request(srv, "PUT", one, dest))[0] == 201
        assert (await request(srv, "PUT", two, dest))[0] == 201  # -1 overrides host cap of 1
        status, park = await request(srv, "POST", "/api/rpc", {
            "method": "park", "params": {"handoff": handoff, "wait_on": {"kind": "timer", "in_seconds": 1},
                                         "waker": "two"}}, token)
        assert status == 200
        status, updated = await request(srv, "PATCH", base, {"max_park_hours": None, "max_wake_targets": None})
        assert status == 200 and updated["user"]["max_open_parks"] == 5
        assert updated["user"]["max_park_hours"] is updated["user"]["max_wake_targets"] is None
        assert (await request(srv, "POST", "/api/rpc", {"method": "park", "params": args}, token))[0] == 400
        assert (await request(srv, "PUT", one, dest))[0] == 200
        assert (await request(srv, "PUT", route, {**dest, "kind": "notify_route"}))[0] == 201
        assert (await request(srv, "PUT", route, dest))[0] == 409
        assert (await request(srv, "PUT", targets + "three", dest))[0] == 409
        clock.advance(2)
        assert await srv.daemon.tick() == 1
        assert srv.daemon.store.get(park["result"]["parked_id"]).status == models.DONE
        assert (await request(srv, "DELETE", two))[0] == 200
        assert (await request(srv, "PUT", route, dest))[0] == 409  # exactly at the cap
        assert (await request(srv, "DELETE", one))[0] == 200
        assert (await request(srv, "PUT", route, dest))[0] == 200  # conversion is permitted again
        assert (await request(srv, "PATCH", base, {"max_wake_targets": 0}))[0] == 200
        assert (await request(srv, "PUT", route, dest))[0] == 200
        assert (await request(srv, "PUT", targets + "three", dest))[0] == 409
    finally:
        await srv.stop()


async def test_admin_account_lifecycle(make_daemon, cfg, clock, monkeypatch, caplog):
    import taskparking.admin as admin
    import taskparking.watcher as watcher

    caplog.set_level(logging.INFO, logger="taskparking.admin")
    monkeypatch.setenv("TASKPARKING_ADMIN_TOKEN_HASH", _hash(KEY))
    monkeypatch.setenv("TASKPARKING_SECRETS_KEY", Fernet.generate_key().decode())
    sent = []

    def post(url, body, headers, **options):
        sent.append((url, json.loads(body), headers))
        return 202

    monkeypatch.setattr(stored_targets, "post_public_https", post)
    cfg.hosted.ticket_upstreams = ["event"]
    cfg.upstreams["event"] = UpstreamSpec("event", url="https://event.example.invalid/mcp")
    srv = server(make_daemon, cfg, mcp=True)
    store = srv.daemon.store
    await srv.start()
    try:
        assert (await request(srv, "GET", "/admin/stats", token=None))[0] == 401
        assert (await request(srv, "GET", "/admin/stats", token="not-authorized"))[0] == 401
        user = {"tenant": "company", "user_id": "alex", "email": "alex@example.org", "max_open_parks": 3}
        status, created = await request(srv, "POST", "/admin/users", user)
        assert status == 201 and created["user"]["status"] == "active"
        token, token_id = created["token"], created["token_id"]
        assert (await request(srv, "POST", "/admin/users", user))[0] == 409
        assert (await request(srv, "POST", "/admin/users", {**user, "user_id": "other"}))[0] == 201
        assert (await request(srv, "POST", "/admin/users", {**user, "tenant": "another"}))[0] == 201
        base = "/admin/users/company/alex"
        assert (await request(srv, "GET", base, token=token))[0] == 401
        status, account = await request(srv, "GET", base)
        assert status == 200 and account["tokens"][0]["id"] == token_id and token not in repr(account)
        assert (await request(srv, "PATCH", base, {"max_open_parks": True}))[0] == 400
        assert (await request(srv, "PATCH", base, {"status": "suspended", "max_open_parks": None}))[0] == 200
        assert (await request(srv, "POST", "/api/rpc", {"method": "whoami"}, token))[0] == 403
        assert (await request(srv, "POST", "/mcp", {}, token))[1] == {"error": "user is suspended"}
        assert (await request(srv, "PATCH", base, {"status": "active", "email": "new@example.org"}))[0] == 200
        assert (await request(srv, "POST", "/api/rpc", {"method": "whoami"}, token))[0] == 200
        status, rotated = await request(srv, "POST", base + "/tokens", {"label": "rotation"})
        assert status == 201 and rotated["token"] != token
        assert (await request(srv, "DELETE", "/admin/tokens/" + token_id))[0] == 200
        assert (await request(srv, "POST", "/relay/jobs/J-old", {}, token))[0] == 403
        assert (await request(srv, "POST", "/mcp", {}, token))[1] == {"error": "API token has been revoked"}
        assert (await request(srv, "DELETE", "/admin/tokens/not-found"))[0] == 404

        data = {"kind": "target", "type": "webhook", "spec": {"url": "https://127.0.0.1/x"}}
        target = base + "/targets/destination"
        assert (await request(srv, "PUT", target, data))[0] == 400
        monkeypatch.setattr(stored_targets, "validate_public_https", lambda *_: None)
        data["spec"]["url"] = "https://example.org/capability"
        data["secret"] = "signing-key"
        status, saved = await request(srv, "PUT", target, data)
        assert status == 201 and saved["target"]["set"] is True
        assert (await request(srv, "PUT", target, {k: v for k, v in data.items() if k != "secret"}))[0] == 200
        assert (await request(srv, "POST", target + "/test")) == (200, {"ok": True, "status": 202})
        assert sent[0][2]["X-TaskParking-Signature"].startswith("sha256=")
        assert (await request(srv, "PUT", base + "/targets/email", {**data, "kind": "notify_route"}))[0] == 201
        assert (await request(srv, "POST", base + "/targets/email/test"))[0] == 200
        assert sent[1][1]["event"] == "taskparking.park.test"
        assert len((await request(srv, "GET", base + "/targets"))[1]["targets"]) == 2
        assert (await request(srv, "DELETE", target))[0] == 200
        assert (await request(srv, "POST", target + "/test"))[0] == 404

        p = Parked(id="event-park", created_at=clock.now(), handoff="test", wait_kind=models.WAIT_EVENT,
                   tenant="company", user_id="alex", webhook_token="not-in-export", upstream_server="event",
                   check_tool="finished", check_args={"delivery": "webhook", "webhook_url": "https://example.org/hook"})
        store.insert(p)
        store.log_notification(p.id, clock.now(), "done", "log", "log", True)
        store.enqueue_relay_job("company", "alex", None, p.id, "notify", {}, clock.now())
        store.touch_relay("company", "alex", "device", clock.now())
        store.insert(Parked(id="other-park", created_at=clock.now(), handoff="test", wait_kind=models.WAIT_TIMER,
                            tenant="company", user_id="other"))
        store.set_fields("other-park", woken_at=clock.now())
        store.log_notification("other-park", clock.now(), "done", "log", "log", True)
        status, stats = await request(srv, "GET", "/admin/stats")
        assert status == 200 and stats == {"users": 3, "open_parks": 2, "wakes_last_24h": 1}
        status, export = await request(srv, "GET", base + "/export")
        assert status == 200 and len(export["notifications"]) == len(export["relay_jobs"]) == len(export["relays"]) == 1
        for secret in (token, _hash(token), rotated["token"], "signing-key", "capability",
                       "not-in-export", "https://example.org/hook"):
            assert secret not in repr(export) and secret not in caplog.text
        seen = []

        async def upstream_client(route):
            assert route.name == "event" and route.scope == "hosted"
            return object()

        async def unsubscribe(_client, name, args, url):
            seen.append((name, url))

        monkeypatch.setattr(srv.daemon.upstream, "client", upstream_client)
        monkeypatch.setattr(watcher.events_adapter, "unsubscribe_webhook", unsubscribe)
        assert (await request(srv, "DELETE", base))[1]["cancelled_parks"] == 1
        assert seen == [("finished", "https://example.org/hook")]
        assert store.get(p.id) is None and store.notifications(p.id) == []
        assert all(not entries for entries in store.owner_relay_data("company", "alex").values())
        assert store.get("other-park") and store.notifications("other-park")
        assert store.get_user("another", "alex") and store.list_api_tokens("another", "alex")
        assert (await request(srv, "GET", base))[0] == 404
        assert (await request(srv, "POST", "/api/rpc", {"method": "whoami"}, rotated["token"]))[0] == 401
        monkeypatch.setattr(admin, "REQUESTS_PER_MINUTE", 0)
        assert (await request(srv, "GET", "/admin/stats"))[0] == 429
    finally:
        await srv.stop()


async def test_managed_destinations_work_for_parks_and_are_user_scoped(make_daemon, cfg, clock, handoff, monkeypatch):
    from fastmcp import Client

    sent = []

    def post(url, body, headers, **options):
        sent.append((url, json.loads(body)))
        return 200

    monkeypatch.setattr(stored_targets, "validate_public_https", lambda *_: None)
    monkeypatch.setattr(stored_targets, "post_public_https", post)
    srv = server(make_daemon, cfg, mcp=True)
    await srv.start()
    try:
        body = {"tenant": "company", "user_id": "alex", "email": "alex@example.org"}
        _, owner = await request(srv, "POST", "/admin/users", body)
        _, other = await request(srv, "POST", "/admin/users", {**body, "user_id": "other"})
        base = "/admin/users/company/alex/targets/"
        assert (await request(srv, "PUT", base + "start", {"kind": "target", "type": "webhook",
                                                         "spec": {"url": "https://wake.example.org"}}))[0] == 201
        assert (await request(srv, "PUT", base + "alert", {"kind": "notify_route", "type": "webhook",
                                                         "spec": {"url": "https://notify.example.org"}}))[0] == 201
        for token, allowed in ((owner["token"], True), (other["token"], False)):
            async with Client(srv.base_url + "/mcp", auth=token) as client:
                status = (await client.call_tool("parking_status", {})).data
                assert ("start" in status["wakers"]) == allowed
                assert ("alert" in status["notify_routes"]) == allowed
                assert ("alert" in status["contacts"]) == allowed
        args = {"handoff": handoff, "wait_on": {"kind": "timer", "in_seconds": 1},
                "notify": ["alert"], "waker": "start"}
        code, result = await request(srv, "POST", "/api/rpc", {"method": "park", "params": args}, owner["token"])
        assert code == 200
        pid = result["result"]["parked_id"]
        clock.advance(2)
        await srv.daemon.tick()
        await srv.daemon.watcher.drain()
        assert srv.daemon.store.get(pid).status == models.DONE
        assert [url for url, _ in sent] == ["https://wake.example.org", "https://notify.example.org"]
        assert sent[0][1]["parked"]["parked_id"] == sent[1][1]["park_id"] == pid
    finally:
        await srv.stop()


async def test_combined_auth_and_oidc_account_lifecycle(make_daemon, cfg, handoff):
    from fastmcp import Client
    from fastmcp.exceptions import ToolError
    from fastmcp.server.auth.providers.jwt import RSAKeyPair

    issuer = "http://127.0.0.1:19099"
    key = RSAKeyPair.generate()
    srv = server(make_daemon, cfg, mcp=True)
    cfg.hosted.auth = "  ToKeNs\t+ OIDC  "
    cfg.hosted.public_url = "https://tp.example.com"
    cfg.hosted.allowed_tenants = ["company"]
    cfg.hosted.oidc = {"provider": "remote", "issuer": issuer, "audience": "taskparking",
                       "public_key": key.public_key, "required_scopes": ["park"]}
    claims = {"tid": "company", "oid": "alex", "preferred_username": "alex@example.org",
              "tp_tenant": "unused", "tp_user": "unused"}
    oidc = key.create_token(issuer=issuer, audience="taskparking", scopes=["park"], additional_claims=claims)
    no_scope = key.create_token(issuer=issuer, audience="taskparking", additional_claims=claims)
    base = "/admin/users/company/alex"
    await srv.start()
    try:
        # Connect over the loopback backend; its OAuth metadata advertises the configured origin.
        srv_url = f"http://127.0.0.1:{srv.port}"

        async def local_request(method, path, body=None, token=KEY):
            return await request(SimpleNamespace(base_url=srv_url), method, path, body, token)

        assert await local_request("GET", base) == (404, {"error": "user not found"})
        assert (await local_request("POST", "/mcp", {}, no_scope))[0] == 401
        assert await local_request("GET", base) == (404, {"error": "user not found"})
        assert await local_request("POST", "/api/rpc", {"method": "whoami"}, oidc) == (
            401, {"ok": False, "error": "missing or invalid API token"})

        code, metadata = await local_request("GET", "/.well-known/oauth-protected-resource/mcp", token=None)
        assert code == 200 and metadata["authorization_servers"] == [issuer + "/"]
        async with Client(srv_url + "/mcp", auth=oidc) as user:
            who = (await user.call_tool("parking_status", {})).data["you"]
            assert (who["tenant"], who["user"], who["source"]) == ("company", "alex", "oidc")
            args = {"handoff": handoff, "wait_on": {"kind": "webhook"}}
            with pytest.raises(ToolError, match=r"wait_on.poll_interval_s must be a finite number"):
                await user.call_tool("park", {**args, "wait_on": {"kind": "webhook", "poll_interval_s": "Infinity"}})
            pid = (await user.call_tool("park", args)).data["parked_id"]
        status, export = await local_request("GET", base + "/export")
        assert status == 200 and export["tokens"] == []
        assert export["user"]["email"] == "alex@example.org"
        assert [p["parked_id"] for p in export["parks"]] == [pid]

        code, credential = await local_request("POST", base + "/tokens")
        assert code == 201
        token = credential["token"]
        async with Client(srv_url + "/mcp", auth=token) as user:
            who = (await user.call_tool("parking_status", {})).data["you"]
            assert (who["tenant"], who["user"], who["source"]) == ("company", "alex", "token")
        assert (await local_request("PATCH", base, {"status": "suspended"}))[0] == 200
        for credential in (oidc, token):
            assert await local_request("POST", "/mcp", {}, credential) == (403, {"error": "user is suspended"})
        assert (await local_request("DELETE", base))[0] == 200
        assert srv.daemon.store.get(pid) is None
        assert await local_request("GET", base) == (404, {"error": "user not found"})
        assert (await local_request("POST", "/mcp", {}, token))[0] == 401
        async with Client(srv_url + "/mcp", auth=oidc) as fresh_user:
            assert (await fresh_user.call_tool("parking_status", {})).data["you"]["source"] == "oidc"
        assert (await local_request("GET", base))[1]["counts"] == {"parks": 0, "open_parks": 0}
    finally:
        await srv.stop()
