import asyncio
import ipaddress
import socket
import ssl
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone

import pytest
import uvicorn
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.auth import StaticTokenVerifier
from fastmcp_events import (
    EventsClientExtension,
    EventsExtension,
    WebhookDelivery,
    new_webhook_secret,
    poll_events_mcp,
    subscribe_webhook,
    verify_webhook,
)
from mcp.shared.exceptions import MCPError
from starlette.responses import JSONResponse

from taskparking_server import Parkable
from taskparking_server.store import NewTicket
from taskparking_server.tickets import SQLiteTicketStore


@asynccontextmanager
async def _http(mcp, **tls):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(mcp.http_app(stateless_http=True), log_level="error", **tls))
        serving = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if serving.done():
                        await serving
                        raise RuntimeError("test MCP server exited during startup")
                    await asyncio.sleep(0.01)
            scheme = "https" if tls else "http"
            yield f"{scheme}://127.0.0.1:{sock.getsockname()[1]}/mcp"
        finally:
            server.should_exit = True
            await asyncio.wait_for(serving, timeout=5)


def _verifier():
    return StaticTokenVerifier({
        "test-alice": {"client_id": "shared-client", "sub": "alice", "scopes": ["work"]},
        "test-bob": {"client_id": "shared-client", "sub": "bob"},
        "test-no-subject": {"client_id": "shared-client"},
    })


def _owner(token):
    return f"test-provider:{token.subject}" if token.subject else None


def _certificates(tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test callback")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=1))
            .not_valid_after(now + timedelta(minutes=10))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .sign(key, hashes.SHA256()))
    pem, private = tmp_path / "test.pem", tmp_path / "test-key.pem"
    pem.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                         serialization.NoEncryption()))
    return ssl.create_default_context(cafile=str(pem)), {"ssl_certfile": str(pem), "ssl_keyfile": str(private)}


async def test_direct_and_start_require_original_tool_policy(tmp_path):
    mcp = FastMCP("policy", auth=_verifier())
    store = SQLiteTicketStore(tmp_path / "policy.sqlite")
    parkable = Parkable(mcp, store=store, ticket_principal=_owner)
    calls = []

    def policy(ctx):
        return ctx.component.name != "work" or (ctx.token is not None and "work" in ctx.token.scopes)

    @parkable.tool(auth=policy)
    async def work(n: int) -> dict:
        calls.append(n)
        return {"n": n}

    @parkable.tool(enabled=False)
    async def disabled() -> dict:
        raise AssertionError("disabled tool ran")

    @parkable.tool()
    async def paused() -> dict:
        raise AssertionError("paused tool ran")

    mcp.disable(names={"paused"}, components={"tool"})

    async with _http(mcp) as url, Client(url, auth="test-bob") as bob, Client(url, auth="test-alice") as alice:
        assert {t.name for t in await bob.list_tools()} == {"check_ticket", "cancel_ticket"}
        for name, args in (
            ("work", {"n": 0}), ("start_work", {"n": 0}),
            ("disabled", {}), ("start_disabled", {}), ("paused", {}), ("start_paused", {}),
        ):
            result = await bob.call_tool(name, args, raise_on_error=False)
            assert result.is_error and "tool" in result.content[0].text.lower()
        assert not calls and not await store.pending()
        assert {t.name for t in await alice.list_tools()} == {"work", "start_work", "check_ticket", "cancel_ticket"}
        assert (await alice.call_tool("work", {"n": 1})).data == {"n": 1}
        start = (await alice.call_tool("start_work", {"n": 2})).data
        async with asyncio.timeout(2):
            while (await store.get(start["ticket_id"])).status == "pending":
                await asyncio.sleep(0.01)
        assert calls == [1, 2]


async def test_shared_ticket_tools_and_events_scope_authenticated_owner(tmp_path):
    mcp = FastMCP("shared", auth=_verifier())
    path = tmp_path / "shared.sqlite"
    legacy = await SQLiteTicketStore(path).create(NewTicket("work", {}, style="managed"))
    parkable = Parkable(mcp, store_path=path, ticket_principal=_owner)
    release = asyncio.Event()

    @parkable.tool()
    async def work() -> dict:
        await release.wait()
        return {"answer": "example"}

    async with (
        _http(mcp) as url,
        Client(url, auth="test-alice", extensions=[EventsClientExtension()]) as alice,
        Client(url, auth="test-bob", extensions=[EventsClientExtension()]) as bob,
        Client(url, auth="test-no-subject", extensions=[EventsClientExtension()]) as unscoped,
    ):
        start = (await alice.call_tool("start_work", {"continuation": "note"})).data
        assert start["continuation"] == "note"
        args = {"ticket_id": start["ticket_id"]}
        first = await poll_events_mcp(alice, "ticket.finished", args)
        assert first.events == [] and first.cursor == "0"
        unknown = {"status": "failed", "error": "unknown ticket"}
        for client, req in ((bob, args), (unscoped, args), (alice, {"ticket_id": legacy.id})):
            assert (await client.call_tool("check_ticket", req)).data == unknown
            assert (await client.call_tool("cancel_ticket", req)).data == {**req, "cancelled": False}
            with pytest.raises(MCPError, match="Unknown ticket") as err:
                await poll_events_mcp(client, "ticket.finished", req)
            assert err.value.error.code == -32023
        no_subject = await unscoped.call_tool("start_work", {}, raise_on_error=False)
        assert no_subject.is_error
        assert (await alice.call_tool("check_ticket", args)).data["status"] == "pending"
        release.set()
        async with asyncio.timeout(2):
            while True:
                finished = (await alice.call_tool("check_ticket", args)).data
                if finished["status"] != "pending":
                    break
                await asyncio.sleep(0.01)
        assert finished["result"] == {"answer": "example"} and finished["continuation"] == "note"
        second = await poll_events_mcp(alice, "ticket.finished", args, cursor=first.cursor)
        assert second.cursor == "1"
        assert [event.data for event in second.events] == [finished]
        assert (await bob.call_tool("check_ticket", args)).data == unknown
        with pytest.raises(MCPError, match="Unknown ticket"):
            await poll_events_mcp(bob, "ticket.finished", args, cursor=first.cursor)


async def test_authenticated_server_without_resolver_does_not_use_local_namespace(tmp_path):
    mcp = FastMCP("unconfigured", auth=_verifier())
    parkable = Parkable(mcp, store_path=tmp_path / "unconfigured.sqlite")
    legacy = await parkable.store.create(NewTicket("work", {}, style="managed"))

    @parkable.tool()
    async def work() -> dict:
        raise AssertionError("unscoped start ran")

    async with _http(mcp) as url, Client(url, auth="test-alice") as alice:
        result = await alice.call_tool("start_work", {}, raise_on_error=False)
        assert result.is_error and "owner resolver" in result.content[0].text
        check = (await alice.call_tool("check_ticket", {"ticket_id": legacy.id})).data
        assert check == {"status": "failed", "error": "unknown ticket"}


async def test_events_webhook_reads_as_verified_subscriber(tmp_path):
    mcp = FastMCP("webhook", auth=_verifier())
    trust, tls = _certificates(tmp_path)
    extension = EventsExtension(webhooks=WebhookDelivery(
        sender=False, allow_private_addresses=True, ssl_context=trust,
    ))
    parkable = Parkable(mcp, store_path=tmp_path / "events.sqlite", events=extension, ticket_principal=_owner)
    release = asyncio.Event()
    secret = new_webhook_secret()
    received = []

    @mcp.custom_route("/receipt", methods=["POST"])
    async def receipt(request):
        body = verify_webhook(secret, request.headers, await request.body())
        received.append(body)
        if body.get("type") == "verification":
            return JSONResponse({"challenge": body["challenge"]})
        return JSONResponse({})

    @parkable.tool()
    async def work() -> dict:
        await release.wait()
        return {"answer": 42}

    async with (
        _http(mcp, **tls) as url,
        Client(StreamableHttpTransport(url, auth="test-alice", verify=trust), extensions=[EventsClientExtension()]) as alice,
        Client(StreamableHttpTransport(url, auth="test-bob", verify=trust), extensions=[EventsClientExtension()]) as bob,
    ):
        args = {"ticket_id": (await alice.call_tool("start_work", {})).data["ticket_id"]}
        endpoint = url.removesuffix("/mcp") + "/receipt"
        with pytest.raises(MCPError, match="Unknown ticket") as err:
            await subscribe_webhook(bob, "ticket.finished", args, url=endpoint, secret=secret)
        assert err.value.error.code == -32023 and received == []
        sub = await subscribe_webhook(alice, "ticket.finished", args, url=endpoint, secret=secret)
        assert sub.cursor == "0" and [body.get("type") for body in received] == ["verification"]
        release.set()
        async with asyncio.timeout(2):
            while (await parkable.store.get(args["ticket_id"])).status == "pending":
                await asyncio.sleep(0.01)
        await extension.deliver_webhooks()
        assert len(received) == 2
        assert received[1]["eventId"] == args["ticket_id"] and received[1]["data"]["result"] == {"answer": 42}
