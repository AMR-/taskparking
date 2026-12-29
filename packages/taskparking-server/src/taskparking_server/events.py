"""The `ticket.finished` event type (MCP Events extension, SEP-3415) over any ticket storage.

A client subscribes with `{"ticket_id": "..."}` and gets one event when that ticket
finishes. Its `data` is what `check_ticket` returns. FastMCP's Events extension
(fastmcp-events) serves it by poll, push, and (with `WebhookDelivery` and sign-in)
webhook; this module only reads.

Storage is yours: implement `FinishedTickets` over your own database and pass it to
`add_ticket_events`. Every Parkable `TicketStore` implements it.

Cursors are positions in the order tickets finish. Like every Events subscription, a
new one starts "from now": subscribe first, then call `check_ticket` once, in case the
ticket finished before you subscribed.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Protocol

from taskparking_server.callbacks import TICKET_FINISHED

if TYPE_CHECKING:
    from taskparking_server.store import Ticket

MAX_EVENTS = 10


@dataclass
class FinishedTicket:
    seq: str                     # its position in the finish order (the cursor after it)
    check_response: dict[str, Any]
    finished_at: float           # epoch seconds


class _StoredFinish(Protocol):
    @property
    def finished_seq(self) -> int | None: ...

    @property
    def updated_at(self) -> float: ...

    def check_response(self) -> dict[str, Any]: ...


class FinishedTickets(Protocol):
    async def finished_head(self) -> str:
        """The current position (the cursor for "from now")."""

    async def finished_after(self, ticket_id: str, cursor: str, limit: int) -> Sequence[FinishedTicket | _StoredFinish]:
        """The ticket's finish, if it happened after `cursor`. Items are FinishedTicket, or
        objects with finished_seq, updated_at and check_response() (TicketStore's Ticket)."""


def _item(x: FinishedTicket | _StoredFinish) -> FinishedTicket:
    if isinstance(x, FinishedTicket):
        return x
    return FinishedTicket(seq=str(x.finished_seq), check_response=x.check_response(), finished_at=x.updated_at)


async def read_ticket_finished(source: FinishedTickets, ticket_id: str, cursor: str | None,
                               max_events: int | None = None) -> tuple[list[dict[str, Any]], str]:
    """One poll: ([{"event_id", "data", "timestamp"}], next cursor). No FastMCP needed."""
    if cursor is None:
        return [], await source.finished_head()
    items = [_item(x) for x in await source.finished_after(ticket_id, cursor, max_events or MAX_EVENTS)]
    if not items:
        return [], cursor
    events = [{"event_id": it.check_response.get("ticket_id", ticket_id), "data": it.check_response,
               "timestamp": it.finished_at} for it in items]
    return events, items[-1].seq


def add_ticket_events(events_ext: Any, source: FinishedTickets, name: str = TICKET_FINISHED, *,
                      lookup: Callable[[str], Awaitable[Ticket | None]] | None = None,
                      scoped: bool = False) -> Any:
    """Register the event type on a fastmcp_events.EventsExtension. Returns the payload model."""
    if scoped and lookup is None:
        raise ValueError("scoped ticket Events require an owner visibility lookup")
    from datetime import datetime, timezone

    from fastmcp.exceptions import AuthorizationError
    from fastmcp_events import Event, EventBatch, EventPoll
    from mcp.shared.exceptions import MCPError
    from mcp_types import INVALID_PARAMS
    from pydantic import BaseModel, ConfigDict, model_serializer

    class TicketFinished(BaseModel):
        """A ticket finished (done or failed). `data` is what check_ticket returns for it."""

        model_config = ConfigDict(extra="allow")

        status: str
        ticket_id: str
        tool: str | None = None
        result: Any = None
        error: str | None = None
        continuation: str | None = None

        def for_subscription(self, ticket_id: str) -> "TicketFinished | None":
            return self if self.ticket_id == ticket_id else None

        @model_serializer(mode="wrap")
        def _serialize(self, handler):
            return {key: value for key, value in handler(self).items() if key in self.model_fields_set}

    events_ext.event(name)(TicketFinished)

    @events_ext.reader(TicketFinished)
    async def read(poll: EventPoll) -> EventBatch:
        ticket_id = str(poll.arguments["ticket_id"])
        if lookup is not None:
            try:
                ticket = await lookup(ticket_id)
            except AuthorizationError:
                # Events NotFound: terminates push/webhook subscriptions as well as polling.
                raise MCPError(-32023, "Unknown ticket") from None
            if ticket is None:
                if scoped:
                    raise MCPError(-32023, "Unknown ticket")
                return EventBatch(cursor=poll.cursor or await source.finished_head())
            if scoped:
                # There is at most one occurrence. Avoid exposing a store-wide
                # finish counter to authenticated principals.
                finished = ticket.finished_seq is not None
                if poll.cursor is None:
                    return EventBatch(cursor="1" if finished else "0")
                if poll.cursor not in {"0", "1"}:
                    raise MCPError(INVALID_PARAMS, "Invalid ticket event cursor")
                if not finished or poll.cursor == "1":
                    return EventBatch(cursor=poll.cursor)
                return EventBatch(events=[Event(
                    data=ticket.check_response(), event_id=ticket.id,
                    timestamp=datetime.fromtimestamp(ticket.updated_at, tz=timezone.utc),
                )], cursor="1")
        try:
            found, cursor = await read_ticket_finished(source, ticket_id, poll.cursor, poll.max_events)
        except ValueError:
            raise MCPError(INVALID_PARAMS, "Invalid ticket event cursor") from None
        return EventBatch(
            events=[Event(data=e["data"], event_id=e["event_id"],
                          timestamp=datetime.fromtimestamp(e["timestamp"], tz=timezone.utc)) for e in found],
            cursor=cursor,
        )

    return TicketFinished
