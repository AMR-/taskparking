"""The `ticket.finished` event type (MCP Events extension, SEP-3415) over any ticket storage.

A client subscribes with `{"ticket_id": "..."}` and gets one event when that ticket
finishes. Its `data` is what `check_ticket` returns. FastMCP's Events extension
(fastmcp-events) serves it by poll, push, and (with `WebhookDelivery` and sign-in)
webhook; this module only reads.

Storage is yours: implement `FinishedTickets` over your own database and pass it to
`add_ticket_events`. `TicketStore` (Parkable's SQLite store) implements it.

Cursors are positions in the order tickets finish. Like every Events subscription, a
new one starts "from now": subscribe first, then call `check_ticket` once, in case the
ticket finished before you subscribed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from taskparking_server.callbacks import TICKET_FINISHED

MAX_EVENTS = 10


@dataclass
class FinishedTicket:
    seq: str                     # its position in the finish order (the cursor after it)
    check_response: dict[str, Any]
    finished_at: float           # epoch seconds


class FinishedTickets(Protocol):
    def finished_head(self) -> str:
        """The current position (the cursor for "from now")."""

    def finished_after(self, ticket_id: str, cursor: str, limit: int) -> list[Any]:
        """The ticket's finish, if it happened after `cursor`. Items are FinishedTicket, or
        objects with finished_seq, updated_at and check_response() (TicketStore's Ticket)."""


def _item(x: Any) -> FinishedTicket:
    if isinstance(x, FinishedTicket):
        return x
    return FinishedTicket(seq=str(x.finished_seq), check_response=x.check_response(), finished_at=x.updated_at)


def read_ticket_finished(source: FinishedTickets, ticket_id: str, cursor: str | None,
                         max_events: int | None = None) -> tuple[list[dict[str, Any]], str]:
    """One poll: ([{"event_id", "data", "timestamp"}], next cursor). No FastMCP needed."""
    if cursor is None:
        return [], source.finished_head()
    items = [_item(x) for x in source.finished_after(ticket_id, cursor, max_events or MAX_EVENTS)]
    if not items:
        return [], cursor
    events = [{"event_id": it.check_response.get("ticket_id", ticket_id), "data": it.check_response,
               "timestamp": it.finished_at} for it in items]
    return events, items[-1].seq


def add_ticket_events(events_ext: Any, source: FinishedTickets, name: str = TICKET_FINISHED) -> Any:
    """Register the event type on a fastmcp_events.EventsExtension. Returns the payload model."""
    from datetime import datetime, timezone

    from fastmcp_events import Event, EventBatch, EventPoll  # noqa: WPS433
    from pydantic import BaseModel, ConfigDict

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

    events_ext.event(name)(TicketFinished)

    @events_ext.reader(TicketFinished)
    async def read(poll: EventPoll) -> EventBatch:
        found, cursor = read_ticket_finished(source, str(poll.arguments["ticket_id"]), poll.cursor, poll.max_events)
        return EventBatch(
            events=[Event(data=e["data"], event_id=e["event_id"],
                          timestamp=datetime.fromtimestamp(e["timestamp"], tz=timezone.utc)) for e in found],
            cursor=cursor,
        )

    return TicketFinished
