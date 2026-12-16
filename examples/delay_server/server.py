"""delay-server: a hostable MCP server whose only job is to take a specified amount of time.

Use it to exercise agents that use TaskParking: the agent asks for a delay,
should park instead of blocking, and is resumed when the delay ends. No
tokens are spent on this side, results are deterministic, and anyone can
run it locally or adapt it for authenticated hosting.

Tools (MCP direct calls, Tasks and tickets):
  delay(seconds, payload?)                       -> payload, after `seconds`
  delay_until(at, payload?)                      -> payload, at ISO time `at`
  start_delay / start_delay_until                -> ticket, immediately
  check_ticket(ticket_id) / cancel_ticket(ticket_id)
  now()                                          -> server time (so agents can compute "at")

`payload` (any JSON) is returned unchanged, with timing info, so a test can
prove the resumed agent got exactly what it asked for.

Ticket starts accept `callback_url` / `callback_secret`. After committing a
terminal outcome, the server attempts a `ticket.finished` POST, signed with
the secret if supplied. Pass a TaskParking webhook park's `callback` values
to enable push instead of polling.
DELAY_CALLBACKS=strict (the default) allows only HTTPS callbacks to public addresses.
For local development, set DELAY_CALLBACKS=local to allow a loopback receiver.

Hosting limits (env): MAX_DELAY_S (default 86400), MAX_PENDING (tickets only; default 1000),
DELAY_DB (sqlite path, default ./delay-tickets.sqlite), PORT (default 8080),
HOST (default 127.0.0.1), DELAY_CALLBACKS (strict | local; default strict).

Run locally:  uv run python examples/delay_server/server.py            (HTTP :8080)
              uv run python examples/delay_server/server.py --stdio
Hosted demo:  see README.md in this directory.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import ipaddress
import logging
import math
import os
import sys
import time
from typing import Any

from fastmcp import FastMCP
from taskparking_server import LOCAL_DEV, STRICT, Parkable, Ticket, current_ticket

MAX_DELAY_S = float(os.environ.get("MAX_DELAY_S", "86400"))
MAX_PENDING = int(os.environ.get("MAX_PENDING", "1000"))
if not math.isfinite(MAX_DELAY_S) or MAX_DELAY_S < 0:
    raise ValueError("MAX_DELAY_S must be finite and nonnegative")
if MAX_PENDING < 1:
    raise ValueError("MAX_PENDING must be positive")

_CALLBACK_POLICIES = {"strict": STRICT, "local": LOCAL_DEV}
try:
    CALLBACKS = _CALLBACK_POLICIES[os.environ.get("DELAY_CALLBACKS", "strict")]
except KeyError:
    raise ValueError("DELAY_CALLBACKS must be 'strict' or 'local'") from None


async def _finish(started_at: float, due_at: float, payload: Any) -> dict[str, Any]:
    await asyncio.sleep(max(0.0, due_at - time.time()))
    completed_at = time.time()
    return {
        "payload": payload,
        "requested_at": started_at,
        "due_at": due_at,
        "completed_at": completed_at,
        "late_by_s": round(max(0.0, completed_at - due_at), 3),
    }


def _check_limits(seconds: float) -> None:
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError("delay must be finite and >= 0")
    if seconds > MAX_DELAY_S:
        raise ValueError(f"delay {seconds:.0f}s exceeds this server's MAX_DELAY_S={MAX_DELAY_S:.0f}")


def _parse_at(at: str) -> float:
    t = dt.datetime.fromisoformat(at.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=dt.timezone.utc)  # naive times are UTC on a hosted server
    return t.timestamp()


async def _wait_delay(started_at: float, seconds: float, payload: Any) -> dict[str, Any]:
    _check_limits(seconds)
    return await _finish(started_at, started_at + seconds, payload)


async def _wait_until(started_at: float, at: str, payload: Any) -> dict[str, Any]:
    due = _parse_at(at)
    _check_limits(due - started_at)
    return await _finish(started_at, due, payload)


def _started_at() -> float:
    ticket = current_ticket()
    return ticket.created_at if ticket is not None else time.time()

async def recover(ticket: Ticket, pk: Parkable) -> None:
    args = ticket.args
    if ticket.tool == "delay":
        pk.run_in_background(ticket, _wait_delay(ticket.created_at, args["seconds"], args.get("payload")))
    elif ticket.tool == "delay_until":
        pk.run_in_background(ticket, _wait_until(ticket.created_at, args["at"], args.get("payload")))
    else:
        raise ValueError(f"cannot recover {ticket.tool}")


async def delay(seconds: float, payload: Any = None) -> dict:
    """Wait `seconds`, then return `payload` with timing info. For long delays use start_delay + TaskParking."""
    return await _wait_delay(_started_at(), seconds, payload)


async def delay_until(at: str, payload: Any = None) -> dict:
    """Wait until ISO-8601 time `at` (UTC if no offset), then return `payload`. See `now` for server time."""
    return await _wait_until(_started_at(), at, payload)


def now() -> dict:
    """Server time, so you can compute an `at` for delay_until."""
    t = time.time()
    return {"epoch": t, "iso": dt.datetime.fromtimestamp(t, tz=dt.timezone.utc).isoformat(),
            "max_delay_s": MAX_DELAY_S}


def create_server(*, auth=None, ticket_principal=None):
    """Build the demo. Shared deployments supply both a FastMCP verifier and an owner resolver."""
    server = FastMCP(
        "delay-server",
        auth=auth,
        instructions=(
            "Returns a payload after a requested delay. For a long delay, call `start_delay` "
            "(or `start_delay_until`) to get a ticket and park it with TaskParking. "
            "`now` returns server time."
        ),
    )
    tickets = Parkable(
        server,
        store_path=os.environ.get("DELAY_DB", "./delay-tickets.sqlite"),
        recover=recover,
        heartbeat_s=5.0,
        stale_after_s=30.0,
        callbacks=CALLBACKS,
        ticket_principal=ticket_principal,
        max_pending_tickets=MAX_PENDING,
    )
    tickets.store.migrate_callback_arguments("delay", "delay_until")
    tickets.tool(poll_interval_s=5)(delay)
    tickets.tool(poll_interval_s=5)(delay_until)
    server.tool(now)

    @server.custom_route("/healthz", methods=["GET"])
    async def healthz(_request):
        from starlette.responses import JSONResponse

        return JSONResponse({"ok": True})

    return server, tickets


def _http_host(server, tickets) -> str:
    host = os.environ.get("HOST", "127.0.0.1")
    try:
        loopback = ipaddress.ip_address(host).is_loopback
    except ValueError:
        loopback = host == "localhost"
    if not loopback:
        if os.environ.get("DELAY_PUBLIC") != "1":
            raise ValueError("Non-loopback HTTP requires explicit DELAY_PUBLIC=1")
        if CALLBACKS is not STRICT or server.auth is None or tickets.ticket_principal is None:
            raise ValueError("Non-loopback HTTP requires strict callbacks, authentication and ticket ownership")
    return host


def run_http(server, tickets) -> None:
    server.run(transport="http", host=_http_host(server, tickets), port=int(os.environ.get("PORT", "8080")))


mcp, parkable = create_server()


if __name__ == "__main__":
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
    if "--stdio" in sys.argv:
        mcp.run(transport="stdio")
    else:
        run_http(mcp, parkable)
