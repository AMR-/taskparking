"""The hosted instance's `taskparking.relay_job` event type (MCP Events, SEP-3415).

A laptop relay subscribes with `{"machine": "<its id>"}` over the hosted /mcp
endpoint (signed in with its API token) and gets an event whenever a job is queued
for it. The event only says "there is work": the relay then claims jobs over HTTPS
(GET /relay/jobs?wait=0), where each job is handed out once. So a missed or
repeated event costs nothing; the relay also claims on startup and on a timer.

Served by FastMCP's Events extension (fastmcp-events), poll and push, from a
reader over the store: nothing is kept per subscriber. The cursor is the queue
time and ID of the last job seen.
"""

from __future__ import annotations

import logging
import math
import re
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Callable

from taskparking.identity import Identity

if TYPE_CHECKING:  # pragma: no cover
    from taskparking.daemon import Daemon

log = logging.getLogger("taskparking.relay_events")

RELAY_EVENT = "taskparking.relay_job"
MAX_EVENTS = 10


def read_relay_jobs(daemon: "Daemon", ident: Identity, machine: str, cursor: str | None,
                    max_events: int | None = None) -> tuple[list[dict[str, Any]], str]:
    """One read: ([{"event_id", "data", "timestamp"}], next cursor). Also marks the relay as seen."""
    from taskparking.daemon import clean_origin

    if ident.is_local:
        raise PermissionError("relay events need a signed-in identity")
    machine = clean_origin({"machine": machine}).get("machine") or ""
    if not machine:
        raise ValueError("machine must be a machine id (letters, digits, . _ -)")
    now = daemon.clock.now()
    daemon.store.touch_relay(ident.tenant, ident.user, machine, now, token_id=ident.token_id)
    if cursor is None:
        return [], repr(now)
    timestamp, separator, after_id = cursor.partition(":")
    try:
        after = float(timestamp)
    except ValueError:
        raise ValueError(f"bad cursor {cursor!r}") from None
    if not math.isfinite(after) or (separator and not re.fullmatch(r"J-[0-9a-f]{16}", after_id)):
        raise ValueError(f"bad cursor {cursor!r}")
    # A clock-only cursor starts at the beginning of that timestamp. Old
    # cursors may replay a hint, but they no longer skip tied jobs.
    jobs = daemon.store.relay_jobs_since(ident.tenant, ident.user, machine, after,
                                        max(1, min(MAX_EVENTS, max_events or MAX_EVENTS)),
                                        after_id=after_id if separator else None, now=now)
    if not jobs:
        return [], cursor
    events = [{"event_id": j["id"], "timestamp": j["created_at"],
               "data": {"job_id": j["id"], "kind": j["kind"], "parked_id": j.get("parked_id")}} for j in jobs]
    last = jobs[-1]
    return events, f"{last['created_at']!r}:{last['id']}"


def add_relay_events(mcp: Any, daemon: "Daemon", poll_interval_ms: int,
                     who: Callable[[], Identity]) -> Any:
    """Register the event type on the hosted FastMCP server. Returns the extension, or None when
    fastmcp-events isn't installed (relays then use the long-poll)."""
    try:
        from fastmcp_events import Event, EventBatch, EventPoll, EventsExtension  # noqa: WPS433
        from mcp.shared.exceptions import MCPError  # noqa: WPS433
        from pydantic import BaseModel
    except ImportError as e:
        log.info("fastmcp-events not installed (%s): relays use the HTTPS long-poll", e)
        return None

    ext = EventsExtension(poll_interval_ms=max(1000, int(poll_interval_ms)))
    mcp.add_extension(ext)

    class RelayJob(BaseModel):
        """A job (wake or desktop notification) is waiting for one of your laptops. Claim it with
        GET /relay/jobs; this event only says there is one."""

        job_id: str
        kind: str
        parked_id: str | None = None

        def for_subscription(self, machine: str) -> "RelayJob | None":
            return self  # the reader already returns only this machine's jobs

    ext.event(RELAY_EVENT)(RelayJob)

    @ext.reader(RelayJob)
    async def read(poll: EventPoll) -> EventBatch:
        try:
            ident = who()
        except Exception as e:  # noqa: BLE001 — not signed in, or an identity the server refuses
            raise MCPError(-32024, f"Forbidden: {e}") from None
        try:
            found, cursor = read_relay_jobs(daemon, ident, str(poll.arguments.get("machine", "")), poll.cursor,
                                            poll.max_events)
        except (ValueError, PermissionError) as e:
            raise MCPError(-32602, str(e)) from None
        return EventBatch(
            events=[Event(data=e["data"], event_id=e["event_id"],
                          timestamp=datetime.fromtimestamp(e["timestamp"], tz=timezone.utc)) for e in found],
            cursor=cursor,
        )

    return ext
