"""External and managed Parkable tools through the real MCP client."""

import asyncio
from contextlib import aclosing

import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp_events import (
    EventsClientExtension,
    EventsExtension,
    WebhookDelivery,
    list_events,
    new_webhook_secret,
    poll_events_mcp,
    subscribe_events,
    subscribe_webhook,
    verify_webhook,
)
from fastmcp_tasks import call_tool_task
from starlette.responses import JSONResponse
from test_ticket_access import _certificates, _http, _owner, _verifier

from examples.approval_desk.store import ApprovalStore
from taskparking_server import CallbackTarget, LOCAL_DEV, NewTicketContext, Parkable, current_ticket
from taskparking_server.store import CONTINUATION_MAX, NewTicket, Ticket
from taskparking_server.tickets import MemoryTicketStore


async def test_external_only_store_does_not_need_leases():
    memory = MemoryTicketStore()

    class CoreStore:
        create = staticmethod(memory.create)
        get = staticmethod(memory.get)
        finish = staticmethod(memory.finish)
        request_cancel = staticmethod(memory.request_cancel)
        finished_head = staticmethod(memory.finished_head)
        finished_after = staticmethod(memory.finished_after)
        claim_deliveries = staticmethod(memory.claim_deliveries)
        settle_delivery = staticmethod(memory.settle_delivery)

    mcp = FastMCP("external-only")
    pk = Parkable(mcp, store=CoreStore(), tasks=False, events=False, callbacks=None)
    with pytest.raises(TypeError, match="managed tools require a ticket store with lease support"):
        pk.tool()

    @pk.external()
    async def export(*, ticket: NewTicketContext) -> None:
        pass

    async with Client(mcp) as client:
        start = (await client.call_tool("start_export", {})).data
        args = {"ticket_id": start["ticket_id"]}
        assert (await client.call_tool("cancel_ticket", args)).data == {**args, "cancelled": True}
        assert (await client.call_tool("check_ticket", args)).data["error"] == "cancelled"


async def test_external_creates_before_dispatch_and_exposes_only_its_start_tool():
    store = MemoryTicketStore()
    mcp = FastMCP("external")
    pk = Parkable(mcp, store=store, check_name="status_job", cancel_name="abort_job", auto_deliver=False)
    continuation = "opaque continuation: ☃\n"
    dispatched = []

    @pk.external(start_name="request_export", poll_interval_s=2)
    async def export(dataset: str, *, ticket: NewTicketContext) -> None:
        committed = await ticket.create()
        assert await store.get(committed.id) == committed
        dispatched.append((dataset, committed.id))

    async with Client(mcp) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        assert set(tools) == {"request_export", "status_job", "abort_job"}
        assert set(tools["request_export"].input_schema["properties"]) == {
            "dataset", "continuation", "callback_url", "callback_secret",
        }
        assert tools["request_export"].output_schema["type"] == "object"
        started = (await client.call_tool(
            "request_export", {"dataset": "sales", "continuation": continuation},
        )).data
        ticket_id = started["ticket_id"]
        args = {"ticket_id": ticket_id}
        assert started == {
            **args, "status": "pending", "check_tool": "status_job", "poll_interval_s": 2,
            "continuation": continuation,
        }
        assert dispatched == [("sales", ticket_id)]
        record = await store.get(ticket_id)
        assert record.style == "external" and record.lease_owner is record.heartbeat_at is None
        assert record.args == {"dataset": "sales"}
        assert not await store.find_orphaned(stale_before=record.created_at + 100)
        pending = {**args, "status": "pending", "tool": "export", "continuation": continuation}
        assert (await client.call_tool("status_job", args)).data == pending
        await pk.finish(ticket_id, result={"rows": 12})
        await pk.fail(ticket_id, error="late report must not overwrite success")
        assert (await client.call_tool("status_job", args)).data == {
            **pending, "status": "done", "result": {"rows": 12},
        }
        assert (await client.call_tool("abort_job", args)).data == {**args, "cancelled": False}


async def test_start_reply_includes_result_or_error_when_already_terminal():
    store = MemoryTicketStore()
    mcp = FastMCP("instant")
    pk = Parkable(mcp, store=store, tasks=False, events=False, auto_deliver=False)

    @pk.external(start_name="finish_now")
    async def finish_now(*, ticket: NewTicketContext) -> None:
        created = await ticket.create()
        await pk.finish(created.id, result={"ready": True})

    @pk.external(start_name="fail_now")
    async def fail_now(*, ticket: NewTicketContext) -> None:
        created = await ticket.create()
        await pk.fail(created.id, error="rejected immediately")

    async with Client(mcp) as client:
        done = (await client.call_tool("finish_now", {})).data
        failed = (await client.call_tool("fail_now", {})).data
        assert done["status"] == "done" and done["result"] == {"ready": True}
        assert failed["status"] == "failed" and failed["error"] == "rejected immediately"


async def test_default_create_waits_for_successful_handler_and_validates_conventions_first():
    store = MemoryTicketStore()
    mcp = FastMCP("external-validation")
    pk = Parkable(mcp, store=store, tasks=False, events=False, auto_deliver=False)
    entered = []

    @pk.external(start_name="submit")
    async def export(dataset: str, *, ticket: NewTicketContext) -> None:
        entered.append(ticket.id)
        assert await store.get(ticket.id) is None
        if dataset == "reject":
            raise ValueError("dataset rejected")

    async with Client(mcp) as client:
        for invalid in (
            {"callback_url": "http://example.test/receipt"},
            {"callback_url": "https://example.test/receipt", "callback_secret": "invalid"},
            {"callback_secret": "whsec_dGVzdA=="},
            {"continuation": "é" * (CONTINUATION_MAX // 2 + 1)},
        ):
            error = await client.call_tool("submit", {"dataset": "ok", **invalid}, raise_on_error=False)
            assert error.is_error
        assert entered == []
        with pytest.raises(ToolError, match="dataset rejected"):
            await client.call_tool("submit", {"dataset": "reject"})
        rejected, = entered
        assert await store.get(rejected) is None

        boundary = "é" * (CONTINUATION_MAX // 2)
        started = (await client.call_tool("submit", {"dataset": "ok", "continuation": boundary})).data
        assert entered == [rejected, started["ticket_id"]]
        assert started["continuation"] == boundary
        assert (await store.get(started["ticket_id"])).continuation == boundary
        await pk.fail(started["ticket_id"], error="export rejected by worker")
        check = (await client.call_tool("check_ticket", {"ticket_id": started["ticket_id"]})).data
        assert check == {
            "ticket_id": started["ticket_id"], "tool": "export", "status": "failed",
            "error": "export rejected by worker", "continuation": boundary,
        }


async def test_external_custom_creator_commits_approval_and_gets_admission_limit(tmp_path):
    store = ApprovalStore(tmp_path / "approval.sqlite")
    await store.initialize()
    mcp = FastMCP("external-custom")
    pk = Parkable(mcp, store=store, tasks=False, callbacks=None, max_pending_tickets=1)
    calls = []

    async def create_approval(record: NewTicket, *, max_pending: int | None) -> Ticket:
        calls.append((record, max_pending))
        return await store.create_approval(record, max_pending=max_pending)

    @pk.external(start_name="request")
    async def approval(item: str, *, ticket: NewTicketContext) -> None:
        created = await ticket.create(create_approval)
        assert await store.pending_approval(item) == created

    async with Client(mcp) as client:
        started = (await client.call_tool("request", {"item": "Fence permit", "continuation": "job-1"})).data
        with pytest.raises(ToolError, match="at most 1 pending tickets"):
            await client.call_tool("request", {"item": "Building permit"})
        (accepted, first_limit), (rejected, second_limit) = calls
        assert first_limit == second_limit == 1
        assert accepted.id == started["ticket_id"]
        assert accepted.style == "external" and accepted.continuation == "job-1"
        assert await store.get(rejected.id) is None
        assert await store.approval_item(rejected.id) is None
        await pk.finish(accepted.id, result={"approved": True})
        assert await store.pending_approval("Fence permit") is None
        assert (await client.call_tool("check_ticket", {"ticket_id": accepted.id})).data["result"] == {"approved": True}


async def test_external_handler_sees_caller_callback_and_can_override_it():
    store = MemoryTicketStore()
    mcp = FastMCP("external-callback")
    pk = Parkable(mcp, store=store, tasks=False, events=False, auto_deliver=False, callbacks=LOCAL_DEV)
    seen = []
    caller = "https://hooks.example.com/caller"
    caller_secret = new_webhook_secret()
    override = CallbackTarget("http://127.0.0.1:8787/override", new_webhook_secret())

    @pk.external(start_name="submit")
    async def submit(*, ticket: NewTicketContext) -> None:
        seen.append(ticket.callback)
        await ticket.create(callback=override)

    async with Client(mcp) as client:
        none = (await client.call_tool("submit", {})).data
        supplied = (await client.call_tool(
            "submit", {"callback_url": caller, "callback_secret": caller_secret},
        )).data
        assert seen == [None, CallbackTarget(caller, caller_secret)]
        stored_none = await store.get(none["ticket_id"])
        stored_supplied = await store.get(supplied["ticket_id"])
        assert (stored_none.callback_url, stored_none.callback_secret) == (override.url, override.secret)
        assert (stored_supplied.callback_url, stored_supplied.callback_secret) == (override.url, override.secret)


async def test_external_override_callback_is_rejected_by_policy():
    store = MemoryTicketStore()
    mcp = FastMCP("external-callback-policy")
    pk = Parkable(mcp, store=store, tasks=False, events=False, auto_deliver=False)
    created = []

    @pk.external(start_name="submit")
    async def submit(*, ticket: NewTicketContext) -> None:
        created.append(ticket.id)
        await ticket.create(callback=CallbackTarget("http://example.test/receipt"))

    async with Client(mcp) as client:
        error = await client.call_tool("submit", {}, raise_on_error=False)
        assert error.is_error
        ticket_id, = created
        assert await store.get(ticket_id) is None


async def test_external_create_finished_settles_before_the_start_reply():
    store = MemoryTicketStore()
    mcp = FastMCP("external-finished")
    pk = Parkable(mcp, store=store, tasks=False, events=False, auto_deliver=False)
    prepared = []

    async def persist(record: NewTicket, *, max_pending: int | None) -> Ticket:
        prepared.append(record)
        return await store.create(record, max_pending=max_pending)

    @pk.external(start_name="finish_now")
    async def finish_now(*, ticket: NewTicketContext) -> None:
        created = await ticket.create(persist, finished={"result": {"ready": True}})
        assert created.status == "done" and created.result == {"ready": True}

    @pk.external(start_name="fail_now")
    async def fail_now(*, ticket: NewTicketContext) -> None:
        created = await ticket.create(finished={"error": "rejected immediately"})
        assert created.status == "failed" and created.error == "rejected immediately"

    async with Client(mcp) as client:
        done = (await client.call_tool("finish_now", {})).data
        failed = (await client.call_tool("fail_now", {})).data
        assert done["status"] == "done" and done["result"] == {"ready": True}
        assert failed["status"] == "failed" and failed["error"] == "rejected immediately"
        pending, = prepared
        assert pending.style == "external"
        stored = await store.get(done["ticket_id"])
        assert stored.status == "done" and stored.result == {"ready": True}


async def test_external_cancel_hook_controls_finality():
    store = MemoryTicketStore()
    mcp = FastMCP("external-cancel")
    pk = Parkable(mcp, store=store, tasks=False, events=False, callbacks=None)
    requested = set()

    async def cancel(ticket: Ticket) -> bool | None:
        requested.add(ticket.id)  # same effect if a cancellation request is repeated
        return False if ticket.args["running"] else None

    @pk.external(on_cancel=cancel)
    async def export(running: bool, *, ticket: NewTicketContext) -> None:
        pass

    async with Client(mcp) as client:
        for running in (True, False):
            started = (await client.call_tool("start_export", {"running": running})).data
            args = {"ticket_id": started["ticket_id"]}
            outcome = (await client.call_tool("cancel_ticket", args)).data
            assert outcome["ticket_id"] == started["ticket_id"] and outcome["cancelled"] is not running
            assert started["ticket_id"] in requested
            check = (await client.call_tool("check_ticket", args)).data
            if running:
                assert check["status"] == "pending"
                assert (await store.get(started["ticket_id"])).cancel_requested
                await pk.finish(started["ticket_id"], result={"finished_anyway": True})
                assert (await client.call_tool("check_ticket", args)).data["status"] == "done"
            else:
                assert (check["status"], check["error"]) == ("failed", "cancelled")
                await pk.finish(started["ticket_id"], result={"cannot_reopen": True})
                assert (await client.call_tool("check_ticket", args)).data == check


async def test_finish_can_win_while_external_cancel_hook_is_waiting():
    store = MemoryTicketStore()
    mcp = FastMCP("external-race")
    pk = Parkable(mcp, store=store, tasks=False, events=False, callbacks=None)
    entered, release = asyncio.Event(), asyncio.Event()

    async def cancel(_ticket: Ticket) -> None:
        entered.set()
        await release.wait()

    @pk.external(on_cancel=cancel)
    async def export(*, ticket: NewTicketContext) -> None:
        pass

    async with Client(mcp) as client, asyncio.timeout(5):
        started = (await client.call_tool("start_export", {})).data
        args = {"ticket_id": started["ticket_id"]}
        async with asyncio.TaskGroup() as group:
            cancelling = group.create_task(client.call_tool("cancel_ticket", args))
            try:
                await entered.wait()
                await pk.finish(started["ticket_id"], result={"won": True})
            finally:
                release.set()
        assert cancelling.result().data == {**args, "cancelled": False}
        assert (await client.call_tool("check_ticket", args)).data == {
            **args, "status": "done", "tool": "export", "result": {"won": True},
        }


async def test_reserved_extras_cannot_modify_check_or_create_a_finished_event():
    store = MemoryTicketStore()
    mcp = FastMCP("reserved-extras")
    pk = Parkable(mcp, store=store, tasks=False, events=False, callbacks=None)
    extra = {}

    @pk.external(extra=lambda _ticket: extra)
    async def export(*, ticket: NewTicketContext) -> None:
        pass

    ticket = await store.create(NewTicket("export", {}))
    for field in ("status", "ticket_id", "tool", "result", "error", "continuation"):
        extra.clear()
        extra[field] = "spoofed"
        with pytest.raises(ValueError, match="convention fields"):
            await pk.finish(ticket.id, result=1)
        with pytest.raises(ValueError, match="convention fields"):
            await store.finish(ticket.id, "done", result=1, extra=extra)
        assert await store.get(ticket.id) == ticket
        assert await store.finished_head() == "0"
    extra.clear()
    assert (await pk.finish(ticket.id, result=1)).check_response() == {
        "ticket_id": ticket.id, "tool": "export", "status": "done", "result": 1,
    }


async def test_mixed_ticket_styles_share_events_and_terminal_extras_snapshot():
    mcp = FastMCP("mixed")
    pk = Parkable(mcp, store=MemoryTicketStore(), tasks=False, callbacks=None, check_name="job_status")
    release = asyncio.Event()
    extras = {"progress": {"tags": ["from backend"]}}

    @pk.external(extra=lambda _ticket: extras)
    async def export(*, ticket: NewTicketContext) -> None:
        pass

    @pk.tool()
    async def summarize() -> dict:
        await release.wait()
        return {"summary": "managed result"}

    name = "ticket.finished"
    async with Client(mcp, extensions=[EventsClientExtension()]) as client, asyncio.timeout(5):
        event, = await list_events(client)
        assert event.name == name and {"poll", "push"} <= set(event.delivery)
        external = (await client.call_tool("start_export", {"continuation": "external-context"})).data
        managed = (await client.call_tool("start_summarize", {})).data
        assert external["check_tool"] == managed["check_tool"] == "job_status"
        tickets = [{"ticket_id": t["ticket_id"]} for t in (external, managed)]
        initial = [await poll_events_mcp(client, name, args) for args in tickets]
        assert all(not batch.events and batch.cursor is not None for batch in initial)
        assert (await client.call_tool("job_status", tickets[0])).data["status"] == "pending"

        try:
            await pk.finish(external["ticket_id"], result={"rows": 5})
            extras["progress"]["tags"].append("after finish")
        finally:
            release.set()
        events = []
        for args, batch in zip(tickets, initial, strict=True):
            subscription = subscribe_events(client, name, args, cursor=batch.cursor, delivery="push")
            async with aclosing(aiter(subscription)) as stream:
                pushed = await anext(stream)
            polled = await poll_events_mcp(client, name, args, cursor=batch.cursor)
            occurrence, = polled.events
            assert occurrence == pushed
            assert isinstance(polled.cursor, str) and int(polled.cursor) > int(batch.cursor)
            assert occurrence.event_id == args["ticket_id"]
            assert occurrence.data == (await client.call_tool("job_status", args)).data
            assert not (await poll_events_mcp(client, name, args, cursor=polled.cursor)).events
            events.append(occurrence.data)
        assert events == [
            {**tickets[0], "status": "done", "tool": "export", "result": {"rows": 5},
             "continuation": "external-context", "progress": {"tags": ["from backend"]}},
            {**tickets[1], "status": "done", "tool": "summarize", "result": {"summary": "managed result"}},
        ]


async def test_mixed_ticket_styles_share_signed_events_webhooks(tmp_path):
    mcp = FastMCP("mixed-webhooks", auth=_verifier())
    trust, tls = _certificates(tmp_path)
    extension = EventsExtension(webhooks=WebhookDelivery(
        sender=False, allow_private_addresses=True, ssl_context=trust,
    ))
    store = MemoryTicketStore()
    pk = Parkable(mcp, store=store, tasks=False, events=extension, callbacks=None, ticket_principal=_owner)
    release = asyncio.Event()
    secret = new_webhook_secret()
    received = []

    @mcp.custom_route("/receipt", methods=["POST"])
    async def receipt(request):
        body = verify_webhook(secret, request.headers, await request.body())
        if body.get("type") == "verification":
            return JSONResponse({"challenge": body["challenge"]})
        received.append(body)
        return JSONResponse({})

    @pk.external(extra=lambda t: {"source": t.style})
    async def export(*, ticket: NewTicketContext) -> None:
        pass

    @pk.tool(extra=lambda t: {"source": t.style})
    async def summarize() -> dict:
        await release.wait()
        return {"summary": "managed"}

    async with _http(mcp, **tls) as url, Client(
        StreamableHttpTransport(url, auth="test-alice", verify=trust), extensions=[EventsClientExtension()],
    ) as client, asyncio.timeout(5):
        webhook = url.removesuffix("/mcp") + "/receipt"
        requests = []
        try:
            for name in ("start_export", "start_summarize"):
                opened = (await client.call_tool(name, {"continuation": name})).data
                args = {"ticket_id": opened["ticket_id"]}
                sub = await subscribe_webhook(client, "ticket.finished", args, url=webhook, secret=secret)
                assert sub.cursor == "0"
                requests.append(args)
            assert received == []
            await pk.fail(requests[0]["ticket_id"], error="export rejected")
        finally:
            release.set()
        while (await store.get(requests[1]["ticket_id"])).status == "pending":
            await asyncio.sleep(0.01)
        await extension.deliver_webhooks()
        await extension.deliver_webhooks()
        assert len(received) == 2
        by_ticket = {body["eventId"]: body["data"] for body in received}
        for args, style, status in zip(requests, ("external", "managed"), ("failed", "done"), strict=True):
            check = (await client.call_tool("check_ticket", args)).data
            assert by_ticket[args["ticket_id"]] == check
            assert (check["source"], check["status"]) == (style, status)


async def test_native_managed_task_is_independent_and_external_start_never_returns_task():
    created = []

    class ObservedStore(MemoryTicketStore):
        async def create(self, record, *, max_pending=None):
            created.append(record)
            return await super().create(record, max_pending=max_pending)

    store = ObservedStore()
    mcp = FastMCP("native-task")
    pk = Parkable(mcp, store=store, events=False, callbacks=None)
    waiting = asyncio.Event()

    @pk.tool(poll_interval_s=0.01)
    async def managed(n: int) -> dict:
        assert current_ticket() is None
        if n < 0:
            waiting.set()
            await asyncio.Event().wait()
        return {"doubled": n * 2}

    @pk.external()
    async def export(*, ticket: NewTicketContext) -> None:
        pass

    async with Client(mcp) as client, asyncio.timeout(5):
        task = await call_tool_task(client, "managed", {"n": 21})
        assert (await task.result()).data == {"doubled": 42}
        cancelled = await call_tool_task(client, "managed", {"n": -1})
        await waiting.wait()
        await cancelled.cancel()
        assert (await cancelled.wait(timeout=2)).status == "cancelled"
        assert created == [] and await store.finished_head() == "0"
        assert await store.get(task.task_id) is None
        check = (await client.call_tool("check_ticket", {"ticket_id": task.task_id})).data
        assert check == {"status": "failed", "error": "unknown ticket"}
        # FastMCP's task helper can execute an inline tool but cannot produce a task handle for it.
        with pytest.raises(ToolError, match="did not run as a task"):
            await call_tool_task(client, "start_export", {})
