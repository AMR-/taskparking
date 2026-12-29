"""Durable callback delivery, including the HTTP acknowledgement crash window."""

import asyncio
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest
from fastmcp import Client, FastMCP
from fastmcp_events import new_webhook_secret, verify_webhook

import taskparking_server
from taskparking_server import CallbackPolicy, NewTicketContext, Parkable
from taskparking_server.callbacks import send_ticket_callback
from taskparking_server.store import NewTicket
from taskparking_server.tickets import SQLiteTicketStore


@pytest.fixture
async def receiver():
    received = []
    statuses = {}

    class Receiver(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            body = self.rfile.read(int(self.headers["Content-Length"]))
            received.append((self.path, {key.lower(): val for key, val in self.headers.items()}, body))
            self.send_response(statuses.get(self.path, 200))
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Receiver) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        worker.start()
        try:
            yield SimpleNamespace(
                base_url=f"http://127.0.0.1:{server.server_port}", received=received, statuses=statuses,
            )
        finally:
            await asyncio.to_thread(server.shutdown)
            worker.join()


@pytest.fixture
def worker_clock(monkeypatch):
    class Clock:
        now = time.time() + 1

        def advance(self, seconds):
            self.now += seconds

    clock = Clock()
    # Control outbox leases and retry scheduling independently of HTTP/signature time.
    monkeypatch.setattr(taskparking_server, "time", SimpleNamespace(time=lambda: clock.now))
    return clock


def _parkable(store, *, delays=(0, 10)):
    mcp = FastMCP("delivery")
    policy = CallbackPolicy(allow_http=True, allow_private=True, timeout_s=2, retry_delays=delays)
    return mcp, Parkable(mcp, store=store, tasks=False, events=False, callbacks=policy, auto_deliver=False)


@pytest.mark.parametrize("after_ack", [False, True], ids=["before-send", "after-http-ack"])
async def test_callback_recovers_across_reopen_with_the_same_delivery_id(tmp_path, receiver, worker_clock, after_ack):
    db = tmp_path / "outbox.sqlite"
    secret = new_webhook_secret()
    store = SQLiteTicketStore(db)
    try:
        _, pk = _parkable(store)
        ticket = await store.create(NewTicket(
            "export", {}, continuation="cursor for caller", callback_url=receiver.base_url + "/export",
            callback_secret=secret,
        ))
        assert secret not in repr(ticket) and receiver.base_url not in repr(ticket)
        await pk.finish(ticket.id, result={"rows": 3})
        terminal = await store.get(ticket.id)
        assert terminal.status == "done"
        worker_clock.now = terminal.updated_at + 1
        lease, = await store.claim_deliveries(now=worker_clock.now, lease_s=5, limit=1)

        if after_ack:
            report = await send_ticket_callback(
                lease.ticket.callback_url, lease.ticket.callback_secret, lease.ticket.check_response(),
                lease.ticket.updated_at, pk.callbacks, webhook_id=lease.webhook_id,
            )
            assert report["delivered"] and report["status"] == 200 and report["attempts"] == 1
            (_, headers, body), = receiver.received
            assert headers["webhook-id"] == lease.webhook_id
            assert verify_webhook(secret, headers, body)["data"] == terminal.check_response()
        else:
            assert receiver.received == []
        # Simulate the worker dying before settling its lease in either case.
        assert lease.attempt == 1
        assert await store.get(ticket.id) == terminal
    finally:
        await store.close()

    reopened = SQLiteTicketStore(db)
    try:
        _, worker = _parkable(reopened)
        assert await worker.deliver_pending(limit=1) == 0  # old lease still active
        worker_clock.advance(60)
        assert await worker.deliver_pending(limit=1) == 1
        assert len(receiver.received) == (2 if after_ack else 1)
        for path, headers, body in receiver.received:
            event = verify_webhook(secret, headers, body)
            assert path == "/export" and headers["webhook-id"] == lease.webhook_id
            assert headers["x-mcp-subscription-id"] == f"ticket:{ticket.id}"
            assert event["name"] == "ticket.finished" and event["eventId"] == ticket.id
            assert event["data"] == terminal.check_response()
        assert len({body for _, _, body in receiver.received}) == 1
        assert not await reopened.settle_delivery(lease, delivered=True)
        persisted = await reopened.get(ticket.id)
        assert persisted.callback_url is persisted.callback_secret is None
        assert persisted.finished_seq == terminal.finished_seq
        assert persisted.check_response() == terminal.check_response()
        assert await worker.deliver_pending(limit=1) == 0
    finally:
        await reopened.close()


async def test_deliver_pending_sends_one_batch_and_retries_only_when_due(tmp_path, receiver, worker_clock):
    receiver.statuses["/retry"] = 503
    receiver.statuses["/permanent"] = 410
    store = SQLiteTicketStore(tmp_path / "delivery.sqlite")
    try:
        mcp, pk = _parkable(store)
        secret = new_webhook_secret()
        extras = {"detail": {"source": "initial"}}

        @pk.external(extra=lambda _ticket: extras)
        async def export(*, ticket: NewTicketContext) -> None:
            await ticket.create()

        async with Client(mcp) as client:
            tickets = {}
            for path in ("/retry", "/permanent"):
                opened = (await client.call_tool(
                    "start_export", {"callback_url": receiver.base_url + path, "callback_secret": secret},
                )).data
                tickets[path] = opened["ticket_id"]
                failed = await pk.fail(opened["ticket_id"], error="export rejected")
                worker_clock.now = max(worker_clock.now, failed.updated_at + 1)
            extras["detail"]["source"] = "changed after finish"
            assert receiver.received == []
            assert await pk.deliver_pending(limit=1) == 1
            assert len(receiver.received) == 1
            assert await pk.deliver_pending(limit=1) == 1
            assert sorted(path for path, *_ in receiver.received) == ["/permanent", "/retry"]
            assert await pk.deliver_pending(limit=1) == 0
            assert (await store.get(tickets["/retry"])).callback_secret == secret
            assert (await store.get(tickets["/permanent"])).callback_secret is None

            worker_clock.advance(9)
            assert await pk.deliver_pending(limit=1) == 0
            worker_clock.advance(1)
            receiver.statuses["/retry"] = 200
            assert await pk.deliver_pending(limit=1) == 1
            assert await pk.deliver_pending(limit=1) == 0
            assert (await store.get(tickets["/retry"])).callback_secret is None

            retry_ids = []
            for path, headers, body in receiver.received:
                ticket_id = tickets[path]
                event = verify_webhook(secret, headers, body)
                checked = (await client.call_tool("check_ticket", {"ticket_id": ticket_id})).data
                assert event["data"] == checked == {
                    "ticket_id": ticket_id, "tool": "export", "status": "failed", "error": "export rejected",
                    "detail": {"source": "initial"},
                }
                if path == "/retry":
                    retry_ids.append(headers["webhook-id"])
            assert len(retry_ids) == 2 and retry_ids[0] == retry_ids[1]
    finally:
        await store.close()
