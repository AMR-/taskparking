"""Authenticated Approval Desk MCP server and local operator commands."""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
from pathlib import Path

from fastmcp import FastMCP
from fastmcp.server.auth import AccessToken, StaticTokenVerifier
from fastmcp_events import EventsExtension, WebhookDelivery
from taskparking_server import NewTicketContext, Parkable
from taskparking_server.store import Ticket

from .store import ApprovalStore

NAME = "approval-desk"
TOKEN_ENV = "APPROVAL_DESK_TOKEN"
DB_ENV = "APPROVAL_DESK_DB"
DENIED = "Approval denied by the desk"
INSTRUCTIONS = """\
Use request_approval(item) for a human decision. It starts an external ticket immediately;
the desk operator resolves it separately, so don't wait in this turn.
With TaskParking, park it with wait_on={"kind":"ticket","server":"approval-desk",
"tool":"check_ticket","args":{"ticket_id":"<id from request_approval>"}}.
Without TaskParking, report that approval is pending and check_ticket later.
build_summary is managed work: call it directly (native MCP Tasks are supported), or use
start_build_summary to get a ticket. Both ticket tools use check_ticket and cancel_ticket.
"""


def _owner(token: AccessToken) -> str | None:
    return f"{NAME}:static:{token.subject}" if token.subject else None


def create_server(
    store: ApprovalStore, *, token: str | None = None, events_webhooks: bool = False,
) -> tuple[FastMCP, Parkable]:
    # token=None is used by local operator commands, which don't serve MCP.
    auth = StaticTokenVerifier({token: {"client_id": NAME, "sub": "requester"}}) if token else None
    mcp = FastMCP(NAME, auth=auth, instructions=INSTRUCTIONS)
    events = EventsExtension(webhooks=WebhookDelivery()) if events_webhooks else True
    parkable = Parkable(
        mcp, store=store, events=events, ticket_principal=_owner,
        rerun_on_restart=True, max_pending_tickets=1000,
    )

    async def cancel_approval(ticket: Ticket) -> bool:
        # A desk item is only a queued record: there's no remote work to stop.
        # The store updates the item when Parkable commits the winning terminal outcome.
        return await store.approval_item(ticket.id) is not None

    @parkable.external(start_name="request_approval", poll_interval_s=2, on_cancel=cancel_approval)
    async def request_approval(item: str, *, ticket: NewTicketContext) -> None:
        """Queue a human decision and return a ticket to park with TaskParking."""
        await ticket.create(store.create_approval)

    @parkable.tool(poll_interval_s=1)
    async def build_summary(items: list[str], delay_s: float = 4) -> dict:
        """Summarize items after a short delay; use start_build_summary to park longer work."""
        if not math.isfinite(delay_s) or not 0 <= delay_s <= 30:
            raise ValueError("delay_s must be from 0 to 30 seconds")
        # Deterministic and side-effect free, so Parkable can safely replay it after restart.
        await asyncio.sleep(delay_s)
        return {"count": len(items), "items": sorted(items)}

    return mcp, parkable


async def resolve_approval(store: ApprovalStore, parkable: Parkable, ticket_id: str, decision: str) -> Ticket:
    item = await store.approval_item(ticket_id)
    if item is None:
        raise ValueError(f"unknown approval: {ticket_id}")
    if decision == "approve":
        await parkable.finish(ticket_id, result={"approved": True, "item": item})
    elif decision == "reject":
        await parkable.fail(ticket_id, error=DENIED)
    else:
        raise ValueError("decision must be approve or reject")
    ticket = await store.get(ticket_id)
    assert ticket is not None  # approval rows reference persistent tickets
    return ticket


async def _run(args: argparse.Namespace) -> int:
    token = os.environ.get(TOKEN_ENV)
    if args.command == "serve" and not token:
        raise ValueError(f"set {TOKEN_ENV} before serving")
    store = ApprovalStore(args.db)
    await store.initialize()
    if args.command == "serve":
        mcp, _ = create_server(store, token=token, events_webhooks=args.events_webhooks)
        await mcp.run_async(transport="http", host="127.0.0.1", port=args.port)
        return 0

    _, parkable = create_server(store)
    if args.command == "deliver":
        await parkable.deliver_pending(limit=args.limit)
    else:
        ticket = await resolve_approval(store, parkable, args.ticket_id, args.decision)
        print(json.dumps(ticket.check_response()))
        # A competing operator or cancel may have won. Report the persisted outcome.
        if args.decision == "approve":
            return 0 if ticket.status == "done" else 1
        return 0 if ticket.status == "failed" and ticket.error == DENIED and not ticket.cancelled else 1
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default=os.environ.get(DB_ENV, Path.home() / ".approval-desk" / "desk.sqlite"))
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve", help="serve authenticated MCP on loopback")
    serve.add_argument("--port", type=int, default=8080)
    serve.add_argument("--events-webhooks", action="store_true", help="enable MCP Events webhook subscriptions")
    resolve = sub.add_parser("resolve", help="record an operator's decision")
    resolve.add_argument("ticket_id")
    resolve.add_argument("decision", choices=("approve", "reject"))
    deliver = sub.add_parser("deliver", help="claim and send one batch of due callbacks")
    deliver.add_argument("--limit", type=int, default=20)
    args = parser.parse_args(argv)
    if args.command == "deliver" and args.limit < 1:
        parser.error("--limit must be positive")
    try:
        return asyncio.run(_run(args))
    except ValueError as error:
        parser.error(str(error))


if __name__ == "__main__":
    raise SystemExit(main())
