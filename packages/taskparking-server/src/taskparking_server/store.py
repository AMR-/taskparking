"""Async storage contract for managed and externally completed tickets."""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass, field, replace
from typing import Any, Literal, Protocol, runtime_checkable

TicketStyle = Literal["managed", "external"]
TerminalStatus = Literal["done", "failed"]
CONTINUATION_MAX = 16 * 1024
_RESERVED = frozenset({"status", "ticket_id", "tool", "result", "error", "continuation"})


def json_snapshot(value: Any) -> Any:
    """Normalize once so every transport observes the same persisted JSON."""
    return json.loads(json.dumps(value, default=str, allow_nan=False))


def check_extra(extra: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(extra, dict) or any(not isinstance(key, str) or key in _RESERVED for key in extra):
        raise ValueError("ticket extras must be an object and cannot overwrite convention fields")
    return json_snapshot(extra)


@dataclass(frozen=True)
class NewTicket:
    tool: str
    args: dict[str, Any] = field(repr=False)
    style: TicketStyle = "external"
    principal: str | None = field(default=None, repr=False)
    continuation: str | None = None
    callback_url: str | None = field(default=None, repr=False)
    callback_secret: str | None = field(default=None, repr=False)
    lease_owner: str | None = None
    replayable: bool = False
    id: str = field(default_factory=lambda: "T-" + secrets.token_hex(16))
    created_at: float = field(default_factory=time.time)

    def __post_init__(self) -> None:
        if self.style not in ("managed", "external") or (self.style == "external" and self.lease_owner is not None):
            raise ValueError("invalid ticket style or lease")
        if self.continuation is not None and len(self.continuation.encode()) > CONTINUATION_MAX:
            raise ValueError(f"continuation is larger than {CONTINUATION_MAX} bytes")

    def pending(self) -> Ticket:
        return Ticket(
            id=self.id, tool=self.tool, args=json_snapshot(self.args), style=self.style, principal=self.principal,
            continuation=self.continuation, callback_url=self.callback_url, callback_secret=self.callback_secret,
            created_at=self.created_at, updated_at=self.created_at, lease_owner=self.lease_owner,
            heartbeat_at=self.created_at if self.lease_owner is not None else None, replayable=self.replayable,
        )


@dataclass(frozen=True)
class Ticket:
    id: str
    tool: str
    args: dict[str, Any] = field(repr=False)
    style: TicketStyle = "external"
    status: Literal["pending", "done", "failed"] = "pending"
    result: Any = None
    error: str | None = None
    created_at: float = 0.0
    updated_at: float = 0.0
    lease_owner: str | None = None
    heartbeat_at: float | None = None
    continuation: str | None = None
    callback_url: str | None = field(default=None, repr=False)
    callback_secret: str | None = field(default=None, repr=False)
    finished_seq: int | None = None
    principal: str | None = field(default=None, repr=False)
    replayable: bool = False
    cancel_requested: bool = False
    cancelled: bool = False
    extra: dict[str, Any] = field(default_factory=dict)

    def check_response(self) -> dict[str, Any]:
        out = {**self.extra, "status": self.status, "ticket_id": self.id, "tool": self.tool}
        if self.status == "done":
            out["result"] = self.result
        if self.error is not None:
            out["error"] = self.error
        if self.continuation is not None:
            out["continuation"] = self.continuation
        return out

    def terminal(self, status: TerminalStatus, now: float, seq: int, *, result: Any = None,
                 error: str | None = None, cancelled: bool = False, extra: dict[str, Any] | None = None) -> Ticket:
        if status not in ("done", "failed") or (cancelled and status != "failed"):
            raise ValueError("finish requires a valid terminal status")
        return replace(
            self, status=status, result=json_snapshot(result) if status == "done" else None,
            error=(error or "ticket failed") if status == "failed" else None, cancelled=cancelled,
            extra=check_extra(extra) if extra is not None else {}, updated_at=now, finished_seq=seq,
        )


@dataclass(frozen=True)
class Delivery:
    """One leased outbox attempt; (ticket.id, attempt) fences settlement."""

    ticket: Ticket
    webhook_id: str
    attempt: int


class TicketStore(Protocol):
    """Atomic ticket and outbox operations, independent of how work is driven.

    ``finish`` raises KeyError for a missing ID. A terminal row or a pending
    row with a different lease is returned unchanged. An expired delivery
    claim is retried using the same webhook ID; attempt numbers fence old
    workers. ``retry_at=None`` settles the delivery and clears its credentials.
    """

    async def create(self, record: NewTicket, *, max_pending: int | None = None) -> Ticket: ...
    async def get(self, ticket_id: str) -> Ticket | None: ...
    async def finish(self, ticket_id: str, status: TerminalStatus, *, result: Any = None, error: str | None = None,
                     lease_owner: str | None = None, cancelled: bool = False,
                     extra: dict[str, Any] | None = None) -> Ticket: ...
    async def request_cancel(self, ticket_id: str) -> Ticket | None: ...
    async def finished_head(self) -> str: ...
    async def finished_after(self, ticket_id: str, cursor: str, limit: int) -> list[Ticket]: ...
    async def claim_deliveries(self, *, now: float, lease_s: float, limit: int) -> list[Delivery]: ...
    async def settle_delivery(self, delivery: Delivery, *, delivered: bool, retry_at: float | None = None) -> bool: ...


@runtime_checkable
class LeasedTicketStore(TicketStore, Protocol):
    """Additional operations required only for managed tools."""

    async def claim(self, observed: Ticket, lease_owner: str, *, stale_before: float) -> bool: ...
    async def heartbeat(self, ticket_ids: list[str], lease_owner: str) -> None: ...
    async def release(self, ticket_id: str, lease_owner: str) -> bool: ...
    async def find_orphaned(self, *, stale_before: float, local_owner: str | None = None) -> list[Ticket]: ...


def event_cursor(cursor: str) -> int:
    try:
        after = int(cursor)
    except (TypeError, ValueError):
        raise ValueError("invalid ticket event cursor") from None
    if not 0 <= after <= (1 << 63) - 1:
        raise ValueError("invalid ticket event cursor")
    return after
